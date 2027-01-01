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
from ..update_rules import CorePlan, Expiry, Feed, FeedError, Handover, blocked_reason, latest
from ..updater import DOWNLOAD_PAGE, FEED_TIMEOUT_SEC, Cancelled, UpdateError
from .widgets import button, label

RETRY = 2                           # BlockedWindow で「もう一度確かめる」を押した(QDialog の 0・1 と重ならない値)
LATEST = 3                          # ConsentWindow で「最新に戻して起動」を押した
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
    deadline: float = 0.0
    handed: list = field(default_factory=list)      # この起動で引き継いだもの(Handover)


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


class _TextWindow(QDialog):
    """折り返した文がすべて見える高さにする窓(任せると、折り返す前の高さで切れる)。"""

    def _start(self, tokens, title: str, text: str) -> QVBoxLayout:
        self.setWindowTitle(APP_NAME)
        v = QVBoxLayout(self)
        v.setContentsMargins(*[tokens.px(24)] * 4)
        v.setSpacing(tokens.d("pad"))
        v.addWidget(label(title, "rowTitle", wrap=True))
        if text:
            v.addWidget(label(text, None, wrap=True))
        self.note = label("", "small", "error", wrap=True)
        self.note.hide()
        v.addWidget(self.note)
        return v

    def _fit(self) -> None:
        self.ensurePolished()
        self.layout().activate()
        self.setFixedHeight(self.layout().totalHeightForWidth(self.width()))

    def show_error(self, text: str) -> None:
        self.note.setText(text)
        self.note.show()
        self._fit()


class ConsentWindow(_TextWindow):
    """古い版に固定している間、起動のたびに出す同意の窓(§6.1)。"""

    def __init__(self, i18n, tokens, text: str) -> None:
        super().__init__(None, Qt.Window | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        v = self._start(tokens, i18n.tr("update.old_title"), text)
        h = QHBoxLayout()
        h.addStretch(1)
        h.addWidget(button(i18n.tr("ui.window_close"), None, self.reject))
        h.addWidget(button(i18n.tr("ui.old_agree"), None, self.accept))
        self.newest = button(i18n.tr("ui.old_latest"), "primary", lambda: self.done(LATEST))
        h.addWidget(self.newest)
        v.addLayout(h)
        self.setFixedWidth(tokens.px(720))
        self._fit()


class BlockedWindow(_TextWindow):
    """使用停止の版(§5)と、期限切れ(§5.1)。本体は起動せず、更新するか入れ直してもらう。"""

    def __init__(self, i18n, tokens, title: str, reason: str, can_update: bool, retry: bool = False) -> None:
        super().__init__(None, Qt.Window | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        v = self._start(tokens, title, reason)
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
    retried, over = False, set()
    while True:
        _fetch(updater, out, log)
        over |= set(updater.check_pins(out.feed))       # 期限の切れた固定を外し、このまま最新に上げる
        plan = updater.plan_core(out.feed)
        reason = blocked_reason(out.feed, "core", updater.version)
        if reason is not None:
            log.core("ERROR", "update", f"version {updater.version} is blocked", "update.core_blocked")
            win = BlockedWindow(i18n, tokens, i18n.tr("update.core_blocked"), reason_text(i18n, reason), plan.appliable)
        else:
            _update(updater, i18n, tokens, log, plan, out)
            ex = Expiry() if out.exit else updater.expiry(out.feed)      # まず更新を試し、それでも過ぎていれば止める
            if ex.state != "stop":
                if out.exit and "core" in over:
                    updater.save_status(notice="update.pin_ended")       # 新しい版で起動してから知らせる
                out.found["pins_ended"] = over - {"core"}
                if not out.exit:
                    _consent(updater, i18n, tokens, log, out)
                return out
            log.core("ERROR", "update", f"stopped: {ex.reason} for {ex.days} days")
            win = BlockedWindow(i18n, tokens, *expiry_texts(i18n, ex, plan), plan.appliable, retry=True)
            if retried and not out.fetched:
                win.show_error(i18n.tr("update.check_failed"))
        if not _ask(updater, i18n, tokens, log, plan, win):
            out.exit = True
            return out
        retried = True


def trial_stage(updater, log) -> Startup:
    """開発環境で試すとき。更新情報を取り、固定の期限だけを見る。"""
    out = Startup(found=updater.note_start())
    _fetch(updater, out, log)
    out.found["pins_ended"] = set(updater.check_pins(out.feed))
    return out


def tool_name(i18n, feed: Feed | None, pid: str) -> str:
    """ツールを読み込む前なので、更新情報の名前を使う。"""
    if pid == "core":
        return i18n.tr("ui.core_app")
    tool = (feed.tools.get(pid) or next(iter(feed.past.get(pid, ())), None)) if feed is not None else None
    return reason_text(i18n, tool.name if tool else None) or pid


def handover_names(i18n, feed: Feed | None, ids) -> str:
    return i18n.tr("ui.list_separator").join(tool_name(i18n, feed, p) for p in ids)


def old_text(i18n, feed: Feed | None, items: list) -> str:
    """同意の窓の説明。古い版の一覧と期限。"""
    rows = []
    for target, version, ex in items:
        h = next((h for h in feed.handovers if target in h.gone), None) if feed is not None else None
        if h is not None and ex.since:
            rows.append(i18n.tr("update.old_row_handed", name=tool_name(i18n, feed, target), version=version,
                                to=handover_names(i18n, feed, h.to), left=ex.left))
            continue
        now = latest(feed, target) if feed is not None else None
        rows.append(i18n.tr("update.old_row", name=tool_name(i18n, feed, target), version=version, latest=now, left=ex.left)
                    if now and ex.since else
                    i18n.tr("update.old_row_unknown", name=tool_name(i18n, feed, target), version=version))
    return "\n\n".join([i18n.tr("update.old_help"), "\n".join(rows)])


def _consent(updater, i18n, tokens, log, out: Startup) -> None:
    """古い版に固定していれば同意を求める。閉じたか、最新の本体へ替えるなら out.exit を立てる(§6.1)。"""
    items = updater.old_pins(out.feed)
    if not items:
        return
    log.core("INFO", "update", "old versions in use: " + ", ".join(f"{t} {v}" for t, v, _ in items))
    win = ConsentWindow(i18n, tokens, old_text(i18n, out.feed, items))
    while (answer := win.exec()) == LATEST:
        if not out.fetched:
            _fetch(updater, out, log)
        plan = updater.plan_core(out.feed)
        if not out.fetched:
            win.show_error(i18n.tr("update.check_failed"))
        elif "core" in updater.pins and plan.kind == "manual":
            win.show_error(i18n.tr("update.handover", version=plan.release.version))
        elif "core" in updater.pins and plan.appliable:
            try:
                _apply(updater, i18n, tokens, plan, None)
            except (UpdateError, Cancelled) as e:
                log.core("ERROR", "update", f"update failed: {e}")
                win.show_error(i18n.tr(getattr(e, "msg_id", "update.download_failed")))
                continue
            updater.save_status(pins=None)              # ツールは、新しい本体で起動したときに上がる
            out.exit = True
            return
        else:
            updater.save_status(pins=None)              # ツールは、このあとの tool_stage で上がる
            return
    out.exit = answer != QDialog.Accepted


def _update(updater, i18n, tokens, log, plan: CorePlan, out: Startup) -> None:
    """本体の自動更新。入れ替え役を起動したら out.exit を立てる。"""
    if not out.fetched or not plan.automatic:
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


def tool_stage(updater, i18n, tokens, log, startup: Startup, state) -> None:
    """ツールの引き継ぎと更新。標準プラグインを配置したあと、どのツールも動いていないうちに呼ぶ。"""
    updater.prune_tool_backups(startup.feed)
    updater.prune_handed(startup.feed)
    win = UpdateWindow(i18n, tokens, i18n.tr("ui.update_window_tools"))
    win.set_text("update.checking")
    try:
        _hand_back(updater, log, startup, win)
        if not startup.fetched:
            return
        _hand_over(updater, log, startup, state, win)
        tools = updater.plan_tools(startup.feed)
        if tools:
            win.show()
        for tool in tools:
            job = _Job()
            job.progress.connect(win.on_progress)

            def work(progress, tool=tool):
                updater.install_tool(tool, updater.fetch_tool(tool, progress, None, startup.deadline))
            try:
                job.run(work)
                if tool.id in startup.found.get("pins_ended", ()):
                    startup.warning = Msg.of("update.pin_ended")
            except Cancelled:
                log.core("INFO", "update", "tool updates did not finish in time; will retry on the next start")
                return
            except UpdateError as e:
                log.core("ERROR", "update", f"could not update '{tool.id}': {e}", e.msg_id)
                startup.warning = Msg.of(e.msg_id)
    finally:
        win.hide()
        win.deleteLater()


def _stage_tools(updater, tools: list, win: UpdateWindow, deadline: float | None) -> dict:
    """まとめて入れるツールを、すべて取得して確かめる。1つでも駄目なら UpdateError / Cancelled。"""
    out = {}
    for tool in tools:
        job = _Job()
        job.progress.connect(win.on_progress)
        out[tool.id] = job.run(lambda progress, t=tool: updater.fetch_tool(t, progress, None, deadline))
    return out


def _hand_over(updater, log, startup: Startup, state, win: UpdateWindow) -> None:
    """引き継ぎ(§4.5)。続けて引き継がれていれば、1つずつ進める。失敗したら元のツールのまま、次の起動でまた試す。"""
    feed, failed = startup.feed, set()
    while True:
        found = next(((h, tools) for h in feed.handovers if h.key not in failed
                      and (tools := updater.plan_handover(feed, h)) is not None), None)
        if found is None:
            return
        h, tools = found
        win.show()
        undo = None
        try:
            staged = _stage_tools(updater, tools, win, startup.deadline)
            win.installing()
            have = updater.installed_tools(feed)
            undo = state.take_over(h.waiting(have), list(h.to), set(have))
            _Job().run(lambda _p, h=h, s=staged: updater.hand_over(feed, h, s))
        except (UpdateError, Cancelled) as e:
            failed.add(h.key)
            if undo is not None:
                state.undo_take_over(undo)
            if isinstance(e, Cancelled):
                log.core("INFO", "update", "the handover did not finish in time; will retry on the next start")
            else:
                log.core("ERROR", "update", f"handover {h.key} failed: {e}", e.msg_id)
                startup.warning = Msg.of(e.msg_id)
            continue
        if h.news:
            state.mark_news_unread(h.news)               # 前に読んでいても、入れ替えたときにもう一度知らせる
        startup.handed.append(h)


def _hand_back(updater, log, startup: Startup, win: UpdateWindow) -> None:
    """「引き継ぐ前のツールに戻す」を押して起動し直したとき。失敗したら今のまま起動し、繰り返さない。"""
    key, feed = updater.status.get("hand_back"), startup.feed
    if key is None:
        return
    try:
        updater.save_status(hand_back=None)
        h: Handover | None = next((h for h in feed.handovers if h.key == key), None) if feed is not None else None
        plan = updater.plan_back(feed, h) if h is not None else None
        if plan is None:
            raise UpdateError("handover.back_failed", str(key))
        win.show()
        staged = _stage_tools(updater, [t for t in plan.values() if t is not None], win, None)
        win.installing()
        _Job().run(lambda _p: updater.hand_back(feed, h, staged))
    except (UpdateError, Cancelled, OSError) as e:
        log.core("ERROR", "update", f"could not go back: {e}", "handover.back_failed")
        startup.warning = Msg.of("handover.back_failed")
