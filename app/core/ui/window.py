"""メインウィンドウ(core/10_ui_layout.md)。"""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QObject, QRect, Qt
from PySide6.QtGui import QPainter, QPen
from PySide6.QtWidgets import QApplication, QHBoxLayout, QMainWindow, QMessageBox, QVBoxLayout, QWidget

from .. import APP_NAME
from ..localization import Msg
from .model import AppModel
from .right_pane import IDLE_MAIN_SEC, IDLE_POPOUT_SEC, PopoutWindow, RightPane, WebviewCache
from .titlebar import FramelessHelper, TitleBar
from .update_prompt import ask_update
from .widgets import LeftPane, StatusSummary

DEFAULT_HEIGHT_RATIO = 0.8          # 起動時と「位置を初期化」の高さ(作業領域の高さに対する割合)
FRAMELESS = Qt.Window | Qt.FramelessWindowHint | Qt.WindowSystemMenuHint | Qt.WindowMinimizeButtonHint


class FrameOverlay(QWidget):
    """枠なしウィンドウの外周に1pxの線を描く(デスクトップの色と地色が近くても境目が分かるように)。
    クリックは下の部品へ通し、ウィンドウの幅には含めない。"""

    def __init__(self, parent: QWidget, model: AppModel) -> None:
        super().__init__(parent)
        self.model = model
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        parent.installEventFilter(self)

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if e.type() == QEvent.Resize:
            self.setGeometry(obj.rect())
            self.raise_()
        return False

    def paintEvent(self, _e) -> None:  # noqa: N802
        if self.window().property("maximized"):
            return
        t = self.model.tokens
        p = QPainter(self)
        w = t.d("border_width")
        p.setPen(QPen(t.qcolor("border"), w))
        p.drawRect(QRect(0, 0, self.width() - w, self.height() - w))


class IdleWatcher(QObject):
    """そのウィンドウへ最後に操作があった時刻を覚える(12_ui_right_pane/webview_memory.md §2)。

    webview の中を操作したときも拾う必要があるため、アプリケーション全体のイベントを見て、
    そのウィンドウに属する部品への操作だけを数える(枠のリサイズ判定と同じ作り)。
    """

    KINDS = (QEvent.MouseButtonPress, QEvent.MouseMove, QEvent.Wheel, QEvent.KeyPress,
             QEvent.TouchBegin, QEvent.TouchUpdate)

    def __init__(self, window) -> None:
        super().__init__(window)
        self.window_ = window
        self.last = time.monotonic()
        QApplication.instance().installEventFilter(self)

    def reset(self) -> None:
        self.last = time.monotonic()

    def idle(self) -> float:
        return time.monotonic() - self.last

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if e.type() in self.KINDS and isinstance(obj, QWidget) and obj.window() is self.window_:
            self.last = time.monotonic()
        return False


class MainWindow(QMainWindow):
    def __init__(self, model: AppModel) -> None:
        super().__init__(None, FRAMELESS)
        self.model = model
        self.setWindowTitle(APP_NAME)
        self.cache = WebviewCache(model)
        self.popouts: dict[str, PopoutWindow] = {}

        root = QWidget()
        root.setObjectName("Root")
        v = QVBoxLayout(root)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.title_bar = TitleBar(model, self, APP_NAME, [
            ("news", "", lambda: model.select("core", "news")),
            ("update", "", lambda: ask_update(model, self)),
            ("reset", model.tr("ui.window_reset"), self.reset_geometry),
            ("minimize", model.tr("ui.window_minimize"), self.showMinimized),
            ("close", model.tr("ui.window_close"), self.close),
        ], left=StatusSummary(model))
        v.addWidget(self.title_bar)
        panes = QHBoxLayout()
        panes.setSpacing(0)
        panes.addWidget(LeftPane(model))
        panes.addWidget(RightPane(model, self.cache))
        v.addLayout(panes, 1)
        self.setCentralWidget(root)
        FrameOverlay(root, model)
        FramelessHelper(self, Qt.TopEdge | Qt.BottomEdge, model.tokens.d("resize_grip"))

        self.idle = IdleWatcher(self)
        # 出していない画面・止めた画面を破棄するため、定期的に見直す(12_ui_right_pane/webview_memory.md §1)
        model.tick.connect(self.cache.prune)
        model.tick.connect(self.check_idle)
        model.style_changed.connect(self.apply_tokens)
        model.changed.connect(self.refresh_title_bar)
        model.changed.connect(self.sync_popouts)   # RightPane より後に接続する(webview の付け替え順序)
        model.question.connect(self.ask)
        self.apply_tokens()
        self.refresh_title_bar()
        self.reset_geometry()

    def apply_tokens(self) -> None:
        t = self.model.tokens
        QApplication.instance().setStyleSheet(t.qss())
        # 幅はプリセットでのみ変わる。幅方向のリサイズを無効化し、高さは自由にする(§2)
        self.setFixedWidth(t.d("window_width"))
        self.setMinimumHeight(t.px(420))
        self.setMaximumHeight(16777215)
        self.title_bar.setFixedHeight(t.d("title_bar"))

    def refresh_title_bar(self) -> None:
        m = self.model
        self.title_bar.set_left(StatusSummary(m))
        bell, badge = self.title_bar.buttons["news"], m.news_badge()
        bell.setVisible(badge is not None)
        if badge:
            bell.setToolTip(badge["label"])
            bell.setAccessibleName(badge["label"])
        mark = self.title_bar.buttons["update"]
        offered = m.updates is not None and m.updates.has_offer
        mark.setVisible(offered)
        if offered:
            mark.setToolTip(m.tr(m.updates.offer_text()))
            mark.setAccessibleName(mark.toolTip())
        for kind, key in (("reset", "ui.window_reset"), ("minimize", "ui.window_minimize"),
                          ("close", "ui.window_close")):
            self.title_bar.buttons[kind].setToolTip(m.tr(key))
            self.title_bar.buttons[kind].setAccessibleName(m.tr(key))

    def reset_geometry(self) -> None:
        """いまいる画面の作業領域の中央へ移し、高さを既定(作業領域の8割)に戻す(§7.2)。"""
        screen = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        w = self.model.tokens.d("window_width")
        h = min(screen.height(), max(self.minimumHeight(), round(screen.height() * DEFAULT_HEIGHT_RATIO)))
        self.setGeometry(screen.x() + (screen.width() - w) // 2, screen.y() + (screen.height() - h) // 2, w, h)

    def check_idle(self) -> None:
        """操作が無いまま出し続けている画面を止める(12_ui_right_pane/webview_memory.md §2)。

        本体の右ペインとポップアウトで待つ時間が違う。ポップアウトは出しっぱなしにして
        眺める使い方があるため、本体より長く待つ。
        """
        m = self.model
        shown = set()
        if m.selected != "core" and m.selected not in m.popped:
            shown.add((m.selected, self.idle, IDLE_MAIN_SEC))
        shown |= {(pid, win.idle, IDLE_POPOUT_SEC) for pid, win in self.popouts.items()}
        for pid, watcher, limit in shown:
            p = m.plugin(pid)
            if p is not None and m.webview_visible(p) and watcher.idle() >= limit:
                m.set_paused(pid, True)

    def resume(self, pid: str) -> None:
        """止めていた画面を再開する。数えていた時間も入れ直す(すぐ止まらないように)。"""
        self.idle.reset()
        win = self.popouts.get(pid)
        if win is not None:
            win.idle.reset()
        self.model.set_paused(pid, False)

    def sync_popouts(self) -> None:
        m = self.model
        for pid, win in list(self.popouts.items()):
            if pid not in m.popped or m.plugin(pid) is None:
                win.closing_by_model = True
                win.close()
                win.deleteLater()
                del self.popouts[pid]
            else:
                win.refresh()
        for pid in m.popped:
            if pid not in self.popouts and m.plugin(pid) is not None:
                win = PopoutWindow(m, self.cache, pid)
                self.popouts[pid] = win
                win.show()

    def ask(self, q: dict) -> None:
        m = self.model
        if q.get("kind") == "custom":
            self._ask_custom(q)
            return
        if q.get("kind") == "kept_tools":
            self._ask_kept(q["tools"])
            return
        if q.get("kind") != "download":
            return
        text = m.tr(Msg.of("deps.download_confirm", plugin=m.name(q["plugin"]), id=q["program"], url=q["url"]))
        reason = m.i18n.pick(q.get("reason", ""), q.get("reason_i18n"))
        if reason:
            text += "\n\n" + m.tr("ui.reason", reason=reason)
        box = QMessageBox(QMessageBox.Question, m.tr("ui.download_title"), text, parent=self)
        yes = box.addButton(m.tr("ui.allow"), QMessageBox.AcceptRole)
        no = box.addButton(m.tr("ui.deny"), QMessageBox.RejectRole)
        box.setDefaultButton(no)
        box.exec()
        m.pm.answer(q["id"], box.clickedButton() is yes)

    def _ask_kept(self, tools: list[str]) -> None:
        """系統を変えて、配っていないツールになったもの。残せば、元の系統の更新を受け取り続ける(16_updater.md §7.1)。"""
        m = self.model
        rows = "\n".join("• " + m.name(pid) for pid in tools)
        box = QMessageBox(QMessageBox.Question, m.tr("ui.kept_title"), m.tr("ui.kept_text") + "\n\n" + rows, parent=self)
        box.setTextFormat(Qt.PlainText)
        keep = box.addButton(m.tr("ui.kept_keep"), QMessageBox.AcceptRole)
        remove = box.addButton(m.tr("ui.kept_delete"), QMessageBox.DestructiveRole)
        box.setDefaultButton(keep)
        box.setEscapeButton(keep)
        box.exec()
        if box.clickedButton() is remove:
            for pid in tools:
                m.pm.delete_plugin(pid, False)

    def show_important_news(self) -> None:
        """重要なお知らせに未読があれば知らせる。起動したときに1回だけ呼ぶ(13_ui_core_panel/other_tabs.md §5.2)。"""
        m = self.model
        items = m.updates.unread_news(important=True) if m.updates is not None else []
        if not items:
            return
        text = "\n".join("• " + m.updates.text(n["title"]) for n in items)
        box = QMessageBox(QMessageBox.Information, m.tr("ui.news_important_title"),
                          m.tr("ui.news_important_title") + "\n\n" + text, parent=self)
        box.setTextFormat(Qt.PlainText)
        view = box.addButton(m.tr("ui.news_view"), QMessageBox.AcceptRole)
        box.setDefaultButton(view)
        box.setEscapeButton(view)                        # 窓を閉じても、お知らせは見せる
        box.exec()
        m.select("core", "news")

    def _ask_custom(self, q: dict) -> None:
        """カスタムツールを初めて起動するときと、中身が変わったときの同意(17_tool_guard.md §3)。"""
        m = self.model
        text = m.tr("custom.consent_changed" if q["changed"] else "custom.consent", name=m.name(q["plugin"]),
                    author=q["author"] or m.tr("custom.author_unknown"), dir=q["dir"])
        box = QMessageBox(QMessageBox.Warning, m.tr("custom.consent_title"), text, parent=self)
        box.setTextFormat(Qt.PlainText)                  # 名前と作者はツールが決める。書式として読まない
        yes = box.addButton(m.tr("custom.consent_ok"), QMessageBox.AcceptRole)
        no = box.addButton(m.tr("ui.cancel"), QMessageBox.RejectRole)
        box.setDefaultButton(no)
        box.exec()
        m.answer_custom(q, box.clickedButton() is yes)

    def closeEvent(self, e) -> None:  # noqa: N802
        for win in self.popouts.values():
            win.closing_by_model = True   # 本体終了ではポップアウト状態を残す(次回起動時に復元)
            win.close()
        super().closeEvent(e)
