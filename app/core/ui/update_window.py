"""起動時の更新(core/16_updater.md §2・§5)。本体のウィンドウを作る前に、小さい窓だけで進める。

取得はワーカースレッドで行い、その間はこの窓のイベントだけを回す。
"""

from __future__ import annotations

import threading
import time
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime

from PySide6.QtCore import QEventLoop, QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QDialog, QHBoxLayout, QProgressBar, QVBoxLayout

from .. import APP_NAME, DEV
from ..localization import Msg
from ..update_rules import CorePlan, Expiry, Feed, FeedError, blocked_reason
from ..updater import DOWNLOAD_PAGE, FEED_TIMEOUT_SEC, Cancelled, UpdateError, vrchat_running
from .widgets import button, label

RETRY = 2                           # BlockedWindow で「もう一度確かめる」を押した(QDialog の 0・1 と重ならない値)
STARTUP_LIMIT_SEC = 30              # 起動時の取得を打ち切るまで(本体とツールの合計)


@dataclass
class Startup:
    """起動時に分かったこと。本体の画面へ引き継ぐ。"""
    exit: bool = False              # 入れ替え役を起動した、または使えない版なので、このまま終了する
    feed: Feed | None = None
    fetched: bool = False
    found: dict = field(default_factory=dict)
    warning: Msg | None = None
    unsupported: bool = False
    vrchat: bool = False
    deadline: float = 0.0


class _Job(QObject):
    """関数を1つワーカーで動かし、終わるまで画面のイベントを回して待つ。"""
    progress = Signal(int, int)
    finished = Signal()

    def run(self, fn, timeout: float | None = None):
        """fn(progress) の結果を返す。例外はそのまま投げ直し、時間切れは TimeoutError。"""
        box: dict = {}

        def work():
            try:
                box["value"] = fn(self.progress.emit)
            except BaseException as e:  # noqa: BLE001 呼んだ側のスレッドで投げ直す
                box["error"] = e
            try:
                self.finished.emit()
            except RuntimeError:        # 時間切れのあとで、受け手がもう無い
                pass
        loop = QEventLoop()
        self.finished.connect(loop.quit, Qt.QueuedConnection)
        thread = threading.Thread(target=work, name="update-startup", daemon=True)
        thread.start()
        if timeout is not None:
            QTimer.singleShot(int(timeout * 1000), loop.quit)
        loop.exec()
        if not box:
            raise TimeoutError
        if "error" in box:
            raise box["error"]
        return box["value"]


class UpdateWindow(QDialog):
    """版と進み具合だけを出す。操作は無い。"""

    def __init__(self, i18n, tokens, title: str) -> None:
        super().__init__(None, Qt.Window | Qt.CustomizeWindowHint | Qt.WindowTitleHint)
        self.i18n = i18n
        self.setWindowTitle(APP_NAME)
        v = QVBoxLayout(self)
        v.setContentsMargins(*[tokens.px(24)] * 4)
        v.setSpacing(tokens.d("gap"))
        v.addWidget(label(title, "head"))
        self.text = label("", "small")
        v.addWidget(self.text)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 0)
        v.addWidget(self.bar)
        self.setFixedWidth(tokens.px(420))

    def set_text(self, msg_id: str, **kw) -> None:
        self.text.setText(self.i18n.tr(msg_id, **kw))

    def on_progress(self, done: int, total: int) -> None:
        self.bar.setRange(0, total)
        self.bar.setValue(done)
        self.set_text("update.downloading", percent=done * 100 // max(1, total))

    def installing(self) -> None:
        self.bar.setRange(0, 0)
        self.set_text("update.installing")

    def reject(self) -> None:           # Esc では閉じない(途中で消えると、止まったのか分からない)
        pass


class BlockedWindow(QDialog):
    """使用停止の版(§5)と、期限切れ(§5.1)。本体は起動せず、更新するか入れ直してもらう。"""

    def __init__(self, i18n, tokens, title: str, reason: str, can_update: bool, retry: bool = False) -> None:
        super().__init__(None, Qt.Window | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.setWindowTitle(APP_NAME)
        v = QVBoxLayout(self)
        v.setContentsMargins(*[tokens.px(24)] * 4)
        v.setSpacing(tokens.d("pad"))
        v.addWidget(label(title, "rowTitle", wrap=True))
        if reason:
            v.addWidget(label(reason, None, wrap=True))
        self.note = label("", "small", "error", wrap=True)
        self.note.hide()
        v.addWidget(self.note)
        h = QHBoxLayout()
        h.addStretch(1)
        h.addWidget(button(i18n.tr("ui.window_close"), None, self.reject))
        if not DEV:                     # ダウンロードページにあるのは通常版だけ
            h.addWidget(button(i18n.tr("ui.update_open_page"), None, lambda: webbrowser.open(DOWNLOAD_PAGE)))
        self.again = button(i18n.tr("ui.update_retry"), None, lambda: self.done(RETRY))
        self.again.setVisible(retry)
        h.addWidget(self.again)
        self.go = button(i18n.tr("ui.update_go"), "primary", self.accept)
        self.go.setVisible(can_update)
        h.addWidget(self.go)
        v.addLayout(h)
        self.setFixedWidth(tokens.px(720))           # ボタン4つが、英語でも切れずに並ぶ幅
        self._fit()

    def _fit(self) -> None:
        """折り返した文がすべて見える高さにする(任せると、折り返す前の高さで切れる)。"""
        self.ensurePolished()
        self.layout().activate()
        self.setFixedHeight(self.layout().totalHeightForWidth(self.width()))

    def show_error(self, text: str) -> None:
        self.note.setText(text)
        self.note.show()
        self._fit()


def reason_text(i18n, reason: dict | None) -> str:
    return i18n.pick(reason["en-GB"], reason) if reason else ""


def _apply(updater, i18n, tokens, plan: CorePlan, deadline: float | None) -> None:
    """取得して入れ替え役を起動する。失敗は UpdateError / Cancelled。"""
    win = UpdateWindow(i18n, tokens, i18n.tr("ui.update_window_title", version=plan.release.version))
    job = _Job()
    job.progress.connect(win.on_progress)
    win.set_text("update.checking")
    win.show()
    try:
        job.run(lambda progress: updater.fetch_core(plan, progress, None, deadline))
        win.installing()
        _Job().run(lambda _p: updater.finish_core(plan))
    finally:
        win.hide()
        win.deleteLater()


def expiry_texts(i18n, ex: Expiry, plan: CorePlan) -> tuple[str, str]:
    """期限切れの窓の (見出し, 説明)。"""
    if ex.reason == "behind":
        key = "update.handover" if plan.kind == "manual" else "update.behind_help"
        return (i18n.tr("update.behind_stopped", days=ex.days), i18n.tr(key, version=plan.release.version))
    date = datetime.fromtimestamp(ex.since).strftime("%Y-%m-%d")
    parts = [i18n.tr("update.expired_help", date=date, days=ex.days)]
    if DEV:
        parts.append(i18n.tr("update.expired_dev"))
    return i18n.tr("update.expired"), "\n\n".join(parts)


def _fetch(updater, out: Startup, log) -> None:
    out.fetched = out.unsupported = False
    try:
        out.feed = _Job().run(lambda _p: updater.fetch_feed(), FEED_TIMEOUT_SEC)
        out.fetched = True
    except FeedError as e:
        out.unsupported = e.unsupported
        log.core("WARN", "update", f"feed rejected: {e}")
    except (OSError, ImportError) as e:                 # つながらない・時間切れ(TimeoutError を含む)
        log.core("INFO", "update", f"could not check for updates: {e!r}")
    out.deadline = time.monotonic() + STARTUP_LIMIT_SEC
    if not out.fetched:
        out.feed = updater.cached_feed()


def _ask(updater, i18n, tokens, log, plan: CorePlan, win: BlockedWindow) -> bool:
    """止まった画面を出す。「もう一度確かめる」なら True、閉じたか更新を始めたなら False。"""
    while (answer := win.exec()) == QDialog.Accepted:
        try:
            _apply(updater, i18n, tokens, plan, None)
            break
        except (UpdateError, Cancelled) as e:
            log.core("ERROR", "update", f"update failed: {e}")
            win.show_error(i18n.tr(getattr(e, "msg_id", "update.download_failed")))
    return answer == RETRY


def core_stage(updater, i18n, tokens, log) -> Startup:
    """フィードを取り、使用停止・本体の更新・期限を片付ける。標準プラグインの配置より前に呼ぶ。"""
    out = Startup(found=updater.note_start())
    if "notice" in out.found:
        out.warning = Msg.of(out.found["notice"])
    retried = False
    while True:
        _fetch(updater, out, log)
        plan = updater.plan_core(out.feed)
        reason = blocked_reason(out.feed, "core", updater.version)
        if reason is not None:
            log.core("ERROR", "update", f"version {updater.version} is blocked", "update.core_blocked")
            win = BlockedWindow(i18n, tokens, i18n.tr("update.core_blocked"), reason_text(i18n, reason), plan.appliable)
        else:
            _update(updater, i18n, tokens, log, plan, out)
            ex = Expiry() if out.exit else updater.expiry(out.feed)      # まず更新を試し、それでも過ぎていれば止める
            if ex.state != "stop":
                return out
            log.core("ERROR", "update", f"stopped: {ex.reason} for {ex.days} days")
            win = BlockedWindow(i18n, tokens, *expiry_texts(i18n, ex, plan), plan.appliable, retry=True)
            if retried and not out.fetched:
                win.show_error(i18n.tr("update.check_failed"))
        if not _ask(updater, i18n, tokens, log, plan, win):
            out.exit = True
            return out
        retried = True


def _update(updater, i18n, tokens, log, plan: CorePlan, out: Startup) -> None:
    """本体の自動更新。入れ替え役を起動したら out.exit を立てる。"""
    out.vrchat = plan.kind != "none" and vrchat_running()
    if not out.fetched or not plan.automatic or out.vrchat:
        return
    if plan.kind == "large" and not updater.is_ready(plan):
        return                                          # 使っている間に裏で取る(§2.1)
    try:
        _apply(updater, i18n, tokens, plan, out.deadline)
        out.exit = True
    except Cancelled:
        log.core("INFO", "update", "the update did not finish in time; will retry on the next start")
    except UpdateError as e:
        log.core("ERROR", "update", f"update failed: {e}", e.msg_id)
        out.warning = Msg.of(e.msg_id)


def tool_stage(updater, i18n, tokens, log, startup: Startup) -> None:
    """入れてあるツールを更新する。標準プラグインを配置したあと、どのツールも動いていないうちに呼ぶ。"""
    if not startup.fetched:
        return
    tools = updater.plan_tools(startup.feed)
    if not tools or vrchat_running():
        return
    win = UpdateWindow(i18n, tokens, i18n.tr("ui.update_window_tools"))
    win.set_text("update.checking")
    win.show()
    try:
        for tool in tools:
            job = _Job()
            job.progress.connect(win.on_progress)

            def work(progress, tool=tool):
                updater.install_tool(tool, updater.fetch_tool(tool, progress, None, startup.deadline))
            try:
                job.run(work)
            except Cancelled:
                log.core("INFO", "update", "tool updates did not finish in time; will retry on the next start")
                return
            except UpdateError as e:
                log.core("ERROR", "update", f"could not update '{tool.id}': {e}", e.msg_id)
                startup.warning = Msg.of(e.msg_id)
    finally:
        win.hide()
        win.deleteLater()
