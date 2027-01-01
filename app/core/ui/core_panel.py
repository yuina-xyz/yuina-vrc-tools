"""右ペイン: 本体機能パネル(core/13_ui_core_panel/)。

タブ: 新着情報 / プラグイン / 統計・ログ / 設定 / 使い方・情報
"""

from __future__ import annotations

import webbrowser
from datetime import datetime

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QFrame, QGridLayout, QHBoxLayout,
                               QHeaderView, QLayout, QScrollArea, QTableWidgetItem, QVBoxLayout, QWidget)

from .. import APP_NAME, DEV, changes, linkmap, paths, topics
from ..localization import Msg
from ..manifest import SUPPORTED_API, is_custom
from ..process import FLOOD_RATE, FLOOD_SEC, _load_known_domains
from ..state import ACTIVITY_BLINK_CHOICES, NOTICE_ROTATE_CHOICES
from ..update_rules import OLD_DAYS
from ..updater import DOWNLOAD_PAGE, version_info
from .model import (BYTE_UNITS, COUNT_UNITS, STATS_VIEWS, TABS, AppModel, fmt_bytes, fmt_num,
                    fmt_pct, open_folder)
from .resources import ResourceSampler
from .tokens import preset_width
from .update_prompt import ask_update
from .version_dialog import choose_version
from .widgets import (ActivityMark, BadgeMark, ComboBox, DataTable, Indicator, NoticeLabel, button, clear_layout,
                      confirm, label, opbar, restore_scroll, segmented, set_min_text_width, setup_scroll)

CORE_OSS = [("Python", "PSF-2.0"), ("PySide6 / Qt", "LGPL-3.0"), ("Chromium (Qt WebEngine)", "BSD-3-Clause"),
            ("shiboken6", "LGPL-3.0"), ("psutil", "BSD-3-Clause"),
            ("pywin32", "PSF-2.0"), ("cryptography", "Apache-2.0 OR BSD-3-Clause")]
RESOURCE_TICKS = 4                  # CPU・メモリは 250ms の4回に1回(1秒ごと)測る


class FlowLayout(QLayout):
    """折り返す横並び(チップ・操作ボタン用)。横スクロールを発生させないため。"""

    def __init__(self, spacing: int) -> None:
        super().__init__()
        self.items, self._sp = [], spacing

    def addItem(self, item):  # noqa: N802
        self.items.append(item)

    def count(self):
        return len(self.items)

    def itemAt(self, i):  # noqa: N802
        return self.items[i] if 0 <= i < len(self.items) else None

    def takeAt(self, i):  # noqa: N802
        return self.items.pop(i) if 0 <= i < len(self.items) else None

    def hasHeightForWidth(self):  # noqa: N802
        return True

    def heightForWidth(self, w):  # noqa: N802
        return self._layout(QRect(0, 0, w, 0), dry=True)

    def setGeometry(self, rect):  # noqa: N802
        super().setGeometry(rect)
        self._layout(rect, dry=False)

    def sizeHint(self):  # noqa: N802
        return self.minimumSize()

    def minimumSize(self):  # noqa: N802
        s = QSize()
        for it in self.items:
            s = s.expandedTo(it.minimumSize())
        return s

    def _layout(self, rect, dry):
        x, y, line_h = rect.x(), rect.y(), 0
        for it in self.items:
            hint = it.sizeHint()
            if x + hint.width() > rect.right() and line_h:
                x, y, line_h = rect.x(), y + line_h + self._sp, 0
            if not dry:
                it.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + self._sp
            line_h = max(line_h, hint.height())
        return y + line_h - rect.y()


def card() -> QFrame:
    f = QFrame()
    f.setProperty("role", "card")
    return f


class CorePanel(QWidget):
    STATS_COLS = [("name", "ui.col_plugin"), ("sent_rate", "ui.col_sent_rate"), ("sent", "ui.col_sent_total"),
                  ("recv_rate", "ui.col_recv_rate"), ("recv", "ui.col_recv_total"),
                  ("dropped", "ui.col_dropped"), ("oversize", "ui.col_oversize"),
                  ("cpu", "ui.col_cpu"), ("mem", "ui.col_mem")]
    FLOW_KEYS = ("sent_rate", "sent", "recv_rate", "recv", "dropped", "oversize")

    def __init__(self, model: AppModel, cache, parent=None) -> None:
        super().__init__(parent)
        self.model = model
        # ツールの画面(webview)を持つ入れ物。統計で描画プロセスをツールごとに数えるために使う(§4)
        self.cache = cache
        self.setObjectName("CorePanel")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.stats_sort = {"key": None, "desc": True}
        self.stats_table: DataTable | None = None
        self._stats_cells: dict = {}
        self.log_table: DataTable | None = None
        self._log_seq = -1
        self.sampler: ResourceSampler | None = None
        self._res_tick = 0
        self.known_domains = _load_known_domains()
        self.changes_all = False                 # 更新履歴の「すべて表示」を押したか
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.head = QVBoxLayout()
        self.head.setContentsMargins(0, 0, 0, 0)
        self.head.setSpacing(0)
        outer.addLayout(self.head)
        self.area = QScrollArea()
        setup_scroll(self.area)
        outer.addWidget(self.area, 1)
        model.tick.connect(self._on_tick)
        self.rebuild()

    # ------------------------------------------------------------------
    def rebuild(self) -> None:
        m, t = self.model, self.model.tokens
        scroll = self.area.verticalScrollBar().value()
        clear_layout(self.head)
        # タイトル行: ツール行の操作エリアと同じ位置・同じ高さ(同じ角丸のカード)
        wrap, bh = opbar(t)
        bh.addWidget(label(m.tr("ui.core_row"), "head"), 1)
        self.head.addWidget(wrap)
        tabs = QWidget()
        th = QHBoxLayout(tabs)
        th.setContentsMargins(t.d("side"), t.d("pad"), t.d("side"), t.d("gap"))
        th.addWidget(segmented(m, [(k, m.tr(f"ui.tab_{k}")) for k in TABS], m.core_tab,
                               lambda k: m.select("core", k), stretch=True))
        self.head.addWidget(tabs)

        inner = QWidget()
        self.body = QVBoxLayout(inner)
        # 左右の余白は side。右はスクロールバー(12px)と合わせて side になるようにする(12_ui_right_pane/README.md §2)
        self.body.setContentsMargins(t.d("side"), 0, t.d("side") - t.px(12), t.d("pad"))
        self.body.setSpacing(t.d("pad"))
        self.stats_table = self.log_table = None
        getattr(self, f"_tab_{m.core_tab}")()
        # 統計・ログの表は表示範囲いっぱいに広げる(外側はスクロールさせない。10_ui_layout.md §3)
        if self.log_table is None and self.stats_table is None:
            self.body.addStretch(1)
        old = self.area.takeWidget()
        if old:
            old.deleteLater()
        self.area.setWidget(inner)
        restore_scroll(self, self.area, scroll)

    def _on_tick(self) -> None:
        if self.stats_table is not None:
            self._res_tick = (self._res_tick + 1) % RESOURCE_TICKS
            if self._res_tick == 0:
                self.sampler.sample(self.model.plugins(), self.cache.render_pids())
            self._fill_stats()
        if self.log_table is not None and self.model.log.seq != self._log_seq:
            self._fill_log()

    def _row(self, left: QWidget | None, *right: QWidget) -> None:
        h = QHBoxLayout()
        h.setSpacing(self.model.tokens.d("gap"))
        if left:
            h.addWidget(left, 1)
        else:
            h.addStretch(1)
        for w in right:
            h.addWidget(w)
        self.body.addLayout(h)

    # ==================================================================
    # 新着情報
    # ==================================================================
    def _tab_news(self) -> None:
        m, u = self.model, self.model.updates
        when = u.checked_at.strftime("%Y-%m-%d %H:%M") if u.checked_at else "--"
        text = m.tr("ui.news_last_checked", time=when)
        if u.check_failed and not u.checking:
            text += "  " + m.tr("ui.news_failed")
        self._row(label(text, "small"), self._check_button())
        if u.has_offer:
            self._offer_card()
        if u.expiry_text() is not None:
            self.body.addWidget(label(m.tr(u.expiry_text()), None, "warn", wrap=True))
        rows = u.news()
        if unread := [n["id"] for n, new in rows if new]:
            self._row(None, button(m.tr("ui.news_read_all"), "small", lambda: u.mark_read(unread)))
        for n in (n for n, new in rows if new):
            self._news_card(n, True)
        if u.feed is None:
            self.body.addWidget(label(m.tr("ui.news_empty" if u.enabled else "ui.update_disabled"), "small"))
            return
        core = u.feed.core
        if core.version == u.updater.version and core.notes:
            self._card(m.tr("ui.news_changes", version=core.version), u.text(core.notes))
        for n in (n for n, new in rows if not new):
            self._news_card(n, False)
        if not rows and not core.notes:
            self.body.addWidget(label(m.tr("ui.news_empty"), "small"))

    def _check_button(self) -> QWidget:
        m, u = self.model, self.model.updates
        b = button(m.tr("update.checking" if u.checking else "ui.news_check_now"), None, u.check)
        b.setEnabled(u.enabled and not u.checking and not u.busy)
        if not u.enabled:
            b.setToolTip(m.tr("ui.update_disabled"))
        return b

    def _update_button(self) -> QWidget:
        m, u = self.model, self.model.updates
        b = button(m.tr("ui.update_restart" if u.plan.kind != "none" else "ui.update_go"), "primary",
                   lambda: ask_update(m, self))
        b.setEnabled(not u.busy and (u.plan.kind == "none" or u.can_apply))
        return b

    def _offer_card(self) -> None:
        """更新のカード。常に先頭に置く(13_ui_core_panel/other_tabs.md §5)。"""
        m, t, u = self.model, self.model.tokens, self.model.updates
        c = card()
        v = QVBoxLayout(c)
        v.setContentsMargins(*[t.d("pad")] * 4)
        v.setSpacing(t.d("gap"))
        head = QHBoxLayout()
        head.setSpacing(t.d("gap"))
        head.addWidget(label(m.tr(u.offer_text()), "rowTitle"), 1)
        if u.failed_before and not DEV:              # 一度失敗した版は、手で入れ直す道も出す(16_updater.md §4.2)
            head.addWidget(button(m.tr("ui.update_open_page"), None, lambda: webbrowser.open(DOWNLOAD_PAGE)))
        if u.plan.kind != "manual":
            head.addWidget(self._update_button())
        v.addLayout(head)
        if u.busy:
            v.addWidget(label(m.tr(u.busy), "small"))
        elif u.plan.appliable and u.plan.automatic and u.updater.is_ready(u.plan):
            v.addWidget(label(m.tr("update.ready", version=u.plan.release.version), "small"))
        elif u.plan.kind == "manual":
            v.addWidget(label(m.tr("update.handover", version=u.plan.release.version), "small", wrap=True))
        if u.plan.kind != "none":
            if u.plan.release.notes:
                v.addWidget(label(u.text(u.plan.release.notes), None, wrap=True))
        else:
            for tool in u.tools:
                notes = u.text(tool.notes)
                line = f"{m.name(tool.id)}  v{tool.version}"
                v.addWidget(label(line + (f"\n{notes}" if notes else ""), None, wrap=True))
        self.body.addWidget(c)

    def _news_card(self, n: dict, unread: bool) -> None:
        """お知らせ1件。1行目に日付・印・「既読にする」、2行目に見出しを置く(13_ui_core_panel/other_tabs.md §5)。"""
        m, u = self.model, self.model.updates
        head = QHBoxLayout()
        head.setSpacing(m.tokens.d("gap"))
        head.addWidget(label(n["date"], "mono", "muted"))
        if unread:
            head.addWidget(label(m.tr("ui.news_unread"), "badge", "badge"), 0, Qt.AlignVCenter)
        if n["important"]:
            head.addWidget(label(m.tr("ui.news_important"), "badge", "warn"), 0, Qt.AlignVCenter)
        head.addStretch(1)
        if unread:
            head.addWidget(button(m.tr("ui.news_mark_read"), "small", lambda: u.mark_read([n["id"]])))
        self._card(u.text(n["title"]), "\n\n".join(x for x in (u.text(n["body"]), u.news_done(n)) if x), head)

    def _card(self, title: str, body: str, head: QHBoxLayout | None = None) -> None:
        t = self.model.tokens
        c = card()
        v = QVBoxLayout(c)
        v.setContentsMargins(*[t.d("pad")] * 4)
        v.setSpacing(t.px(4))
        if head is not None:
            v.addLayout(head)
        v.addWidget(label(title, "rowTitle", wrap=True))
        if body:
            v.addWidget(label(body, None, wrap=True))
        self.body.addWidget(c)

    # ==================================================================
    # プラグイン
    # ==================================================================
    def _tab_plugins(self) -> None:
        m, t = self.model, self.model.tokens
        snap = m.snap
        when = datetime.fromtimestamp(snap["last_scan"]).strftime("%H:%M:%S") if snap["last_scan"] else "--:--:--"
        self._row(label(m.tr("ui.last_scan", time=when, count=snap["scan_count"]), "small"),
                  button(m.tr("ui.rescan"), None, m.rescan))
        ops = QWidget()
        fl = FlowLayout(t.d("gap"))
        ops.setLayout(fl)
        fl.addWidget(button(m.tr("ui.open_plugins_dir"), "small", lambda: open_folder(paths.PLUGINS_DIR)))
        fl.addWidget(button(m.tr("ui.redeploy_bundled"), "small", lambda: confirm(
            m, self, m.tr("ui.confirm_redeploy_bundled"), "ui.ok_redeploy", m.redeploy_bundled)))
        self.body.addWidget(ops)
        self.body.addWidget(label(m.tr("ui.redeploy_note"), "small", wrap=True))

        ids = sorted(m.plugins())                    # 一覧は ID 順。左ペインの並び順とは切り離す(13_ui_core_panel/plugins_tab.md §1.1)
        if not ids:
            self.body.addWidget(label(m.tr("ui.no_plugins"), "muted"))
            self._add_tools()
            return
        c = card()
        cv = QVBoxLayout(c)
        cv.setContentsMargins(0, 0, 0, 0)
        cv.setSpacing(0)
        for i, pid in enumerate(ids):
            if i:
                div = QFrame()
                div.setProperty("role", "divider")
                cv.addWidget(div)
            cv.addWidget(self._plugin_row(pid))
        self.body.addWidget(c)
        self._add_tools()

    def _add_tools(self) -> None:
        """いまの系統で配っていて、まだ入っていないツール(13_ui_core_panel/plugins_tab.md §1.4)。"""
        m, t, u = self.model, self.model.tokens, self.model.updates
        self.body.addSpacing(t.d("gap"))
        self.body.addWidget(label(m.tr("ui.add_tools"), "head"))
        if u.feed is None:
            text = "ui.update_disabled" if not u.enabled else "update.checking" if u.checking else "ui.news_failed"
            self._row(label(m.tr(text), "small"), self._check_button())
            return
        rows = u.additions()
        if not rows:
            self.body.addWidget(label(m.tr("ui.add_tools_none"), "small"))
            return
        for tool, ok in rows:
            name = u.text(tool.name, tool.id)
            c = card()
            h = QHBoxLayout(c)
            h.setContentsMargins(*[t.d("pad")] * 4)
            h.setSpacing(t.d("gap"))
            v = QVBoxLayout()
            v.setSpacing(t.px(2))
            v.addWidget(label(name, "rowTitle"))
            if tool.summary:
                v.addWidget(label(u.text(tool.summary), "small", wrap=True))
            v.addWidget(label(m.tr("ui.add_tool_line", id=tool.id, version=tool.version,
                                   size=fmt_bytes(tool.package.size)), "mono", "muted"))
            if not ok:
                v.addWidget(label(m.tr("ui.add_tool_needs_core"), "small"))
            h.addLayout(v, 1)
            busy = u.busy_tool == tool.id and u.busy is not None
            b = button(m.tr(u.busy) if busy else m.tr("ui.add_tool"), None, lambda x=tool: u.add(x))
            b.setAccessibleName(m.tr("ui.add_tool_named", name=name))
            b.setEnabled(ok and not u.busy)
            h.addWidget(b)
            self.body.addWidget(c)

    def _plugin_row(self, pid: str) -> QWidget:
        """ID → 表示名 → メッセージ の3段と、3つのボタン(13_ui_core_panel/plugins_tab.md §1.1)。"""
        m, t = self.model, self.model.tokens
        p = m.plugin(pid)
        man = p["manifest"]
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(t.d("gap"), t.d("gap"), t.d("pad"), t.d("gap"))
        v.setSpacing(t.d("gap"))
        top = QHBoxLayout()
        top.setSpacing(t.d("gap"))
        is_open = pid in m.expanded
        name = m.name(pid)
        # 状態インジケータの周りは広く取る。小さい印なので、詰めると形が見分けにくい(§1.1)
        top.addSpacing(t.px(4))
        top.addWidget(Indicator(m, m.display_state(p)))
        top.addSpacing(t.d("pad"))
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(label(m.tr("ui.plugin_id_line", id=pid), "mono", "muted"))
        title = QHBoxLayout()
        title.setSpacing(t.px(6))
        if p["activity"]:                            # 左ペインの行と同じ 活動 → 件数 → 名前 の順(11_ui_left_pane/row.md §1.4)
            title.addWidget(ActivityMark(m, p["activity"]), 0, Qt.AlignVCenter)
        if p["badge"]:
            title.addWidget(BadgeMark(m, p["badge"]), 0, Qt.AlignVCenter)
        title.addWidget(label(name, "rowTitle"))
        if is_custom(pid):
            title.addWidget(label(m.tr("custom.mark"), "badge"), 0, Qt.AlignVCenter)
        u = m.updates
        if u.feed is not None and pid in u.feed.kept:
            title.addWidget(label(m.tr(f"ui.channel_{u.feed.kept[pid]}"), "badge"), 0, Qt.AlignVCenter)
        if pid in u.updater.pins:
            title.addWidget(label(m.tr("ui.pinned_mark"), "badge"), 0, Qt.AlignVCenter)
        title.addStretch(1)
        names.addLayout(title)
        # 左ペインと同じ文言・色・切り替え。隠したツールの通知(黄)もここで確かめられる(§1.1)
        notice = NoticeLabel(m, m.row_entries(p))
        notice.setToolTip(m.tooltip(p))
        names.addWidget(notice)
        if not man.loaded:                           # 読み込みに失敗した理由は行の下に常に出す
            names.addWidget(label(m.tr(man.error), "small", "error", wrap=True))
            if m.i18n.hint(man.error):
                names.addWidget(label(m.i18n.hint(man.error), "small", wrap=True))
        if p["error"] and p["error"].id == "plugin.tampered":
            self._tampered(names, pid, name)
        if (note := u.tool_note(pid, man.version)):
            names.addWidget(label(note, "small", wrap=True))
        if man.error and man.error.id == "plugin.core_too_old" and u.versions(pid):    # 本体を古い版に戻した(16_updater.md §6)
            line = QHBoxLayout()
            line.addWidget(self._version_button(pid, "ui.versions_pick_working"))
            line.addStretch(1)
            names.addLayout(line)
        if p["state"] == "error" and u.back(pid) is not None:       # 引き継いだ後、まだ一度も動いていない(16_updater.md §4.5)
            names.addLayout(self._handover_line(pid))
        top.addLayout(names, 1)
        # 起動/停止 ・ 画面を表示 ・ 詳細表示 の3つ。他の操作と設定は詳細の中へ移した(§1.1)
        on = p["state"] in ("starting", "running")
        toggle = button(m.tr("ui.action_stop" if on else "ui.action_start"), None if on else "primary",
                        lambda: m.toggle(pid))
        set_min_text_width(toggle, m.tr("ui.action_start"), m.tr("ui.action_stop"))
        toggle.setAccessibleName(m.tr("ui.action_stop_named" if on else "ui.action_start_named", name=name))
        toggle.setEnabled(man.loaded)
        top.addWidget(toggle)
        opener = button(m.tr("ui.open_plugin"), None, lambda: m.select(pid))
        opener.setAccessibleName(m.tr("ui.open_plugin_named", name=name))
        top.addWidget(opener)

        def flip():
            m.expanded.symmetric_difference_update({pid})
            m.changed.emit()
        detail = button(m.tr("ui.hide_detail" if is_open else "ui.show_detail"), None, flip)
        detail.setAccessibleName(m.tr("ui.collapse_map" if is_open else "ui.expand_map", name=name))
        set_min_text_width(detail, m.tr("ui.show_detail"), m.tr("ui.hide_detail"))
        top.addWidget(detail)
        v.addLayout(top)
        if is_open:
            v.addWidget(self._plugin_detail(pid, p))
        return w

    def _version_button(self, target: str, text: str) -> QWidget:
        """版を選ぶ窓を開くボタン(16_updater.md §6)。"""
        m, u = self.model, self.model.updates
        busy = u.busy is not None and u.busy_tool == target
        b = button(m.tr(u.busy) if busy else m.tr(text), "small", lambda: choose_version(m, self, target))
        b.setEnabled(not u.busy and bool(u.versions(target)))
        return b

    def _handover_line(self, pid: str) -> QHBoxLayout:
        """引き継ぐ前のツールに戻す・引き継いだ先に替えるボタン。どちらも本体を起動し直す(16_updater.md §4.5)。"""
        m, u = self.model, self.model.updates
        h = QHBoxLayout()
        h.setSpacing(m.tokens.d("gap"))
        for found, back in ((u.back(pid), True), (u.forward(pid), False)):
            if found is None:
                continue
            names = u.names(u.back_ids(found) if back else found.to)
            key = "handover.back" if back else "handover.forward"
            b = button(m.tr(key, names=names), "small", lambda x=found, y=back, k=key, n=names: confirm(
                m, self, m.tr(f"{k}_confirm", names=n, old=u.names(x.to)), "ui.versions_restart", lambda: u.hand(x, y)))
            b.setEnabled(not u.busy and u.enabled)
            h.addWidget(b)
        h.addStretch(1)
        return h

    def _tampered(self, v: QVBoxLayout, pid: str, name: str) -> None:
        """配布したものと中身が違うので起動しなかったツール。勝手には戻さず、押したときだけ戻す(17_tool_guard.md §2.3)。"""
        m, u = self.model, self.model.updates
        v.addWidget(label(m.i18n.hint(m.plugin(pid)["error"]), "small", wrap=True))
        h = QHBoxLayout()
        busy = u.busy_tool == pid and u.busy is not None
        b = button(m.tr(u.busy) if busy else m.tr("ui.restore_tool"), "small", lambda: confirm(
            m, self, m.tr("ui.confirm_restore_tool", name=name), "ui.ok_restore_tool", lambda: u.restore(pid)))
        b.setAccessibleName(m.tr("ui.restore_tool_named", name=name))
        b.setEnabled(not u.busy and u.restore_source(pid) is not None)
        h.addWidget(b)
        h.addStretch(1)
        v.addLayout(h)

    def _plugin_settings(self, pid: str) -> QWidget:
        """詳細の中の「本体での扱い」(13_ui_core_panel/plugins_tab.md §1.3.1)。

        ツール自身の設定画面の共通 UI(../plugin/09_webview_ui/views.md §1.2)と同じ項目・同じ文言にする。
        """
        m, t = self.model, self.model.tokens
        man = m.plugin(pid)["manifest"]
        name = m.name(pid)
        order = m.order()
        pos = order.index(pid)
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(t.d("pad"))
        listed = QCheckBox(m.tr("ui.show_in_list"))
        listed.setChecked(m.is_listed(pid))
        listed.setAccessibleName(m.tr("ui.show_in_list_named", name=name))
        listed.setToolTip(m.tr("ui.show_in_list_hint"))
        listed.toggled.connect(lambda val: m.set_listed(pid, val))
        h.addWidget(listed)
        auto = QCheckBox(m.tr("ui.autostart"))
        auto.setChecked(bool(m.state.tool(pid).get("autostart")))
        auto.setAccessibleName(m.tr("ui.autostart_named", name=name))
        auto.setToolTip(m.tr("ui.autostart_hint"))
        auto.setEnabled(man.loaded)
        auto.toggled.connect(lambda val: m.set_autostart(pid, val))
        h.addWidget(auto)
        h.addStretch(1)
        # 並び順は「一覧に表示」と無関係に動かせる。隠したツールを飛ばずに1段ずつ入れ替える(§1.3.1)
        h.addWidget(label(m.tr("ui.position"), "small"))
        h.addWidget(label(f"{pos + 1} / {len(order)}", "mono"))
        up = button("▲", "compact", lambda: m.move(pid, -1))
        up.setAccessibleName(m.tr("ui.move_up", name=name))
        up.setToolTip(up.accessibleName())
        up.setEnabled(pos > 0)
        down = button("▼", "compact", lambda: m.move(pid, 1))
        down.setAccessibleName(m.tr("ui.move_down", name=name))
        down.setToolTip(down.accessibleName())
        down.setEnabled(pos < len(order) - 1)
        h.addWidget(up)
        h.addWidget(down)
        return w

    def _plugin_detail(self, pid: str, p: dict) -> QWidget:
        """バージョン → 本体での扱い → 説明 → 宣言されたアクセス → 操作 → 連携マップ(13_ui_core_panel/plugins_tab.md §1.3)。"""
        m, t = self.model, self.model.tokens
        man = p["manifest"]
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(t.px(4) + t.d("indicator") + t.d("pad"), 0, 0, t.d("pad"))  # 行の名前の位置にそろえる
        v.setSpacing(t.px(4))
        result = m.tr("ui.load_ok") if man.loaded else m.tr("ui.load_failed")
        v.addWidget(label(m.tr("ui.version_line", version=man.version or "?", result=result), "mono",
                          "muted" if man.loaded else "error"))
        u = m.updates
        if (u.updater.allow_old or pid in u.updater.pins) and u.versions(pid):
            line = QHBoxLayout()
            line.addWidget(self._version_button(pid, "ui.versions_pick"))
            line.addStretch(1)
            v.addLayout(line)
        if u.back(pid) is not None and p["state"] != "error" or u.forward(pid) is not None:
            v.addLayout(self._handover_line(pid))
        v.addSpacing(t.d("gap"))
        v.addWidget(self._plugin_settings(pid))
        if man.loaded:
            desc = m.i18n.pick(man.description, man.description_i18n)
            if desc:
                v.addWidget(label(desc, "small", wrap=True))
            self._permissions(v, man)
        v.addSpacing(t.d("gap"))
        v.addWidget(label(m.tr("ui.operations"), "small"))
        ops = QWidget()
        ol = FlowLayout(t.d("gap"))
        ops.setLayout(ol)
        name = m.name(pid)
        ol.addWidget(button(m.tr("ui.open_data_dir"), "small", lambda: open_folder(paths.data_dir(pid))))
        ol.addWidget(button(m.tr("ui.clear_cache"), "small", lambda: confirm(
            m, self, m.tr("ui.confirm_clear_cache", name=name), "ui.ok_clear",
            lambda: (m.pm.clear_cache(pid), m.core_op(Msg.of("ui.cache_cleared", name=name))))))
        ol.addWidget(button(m.tr("ui.reinstall_deps"), "small", lambda: confirm(
            m, self, m.tr("ui.confirm_reinstall_deps", name=name), "ui.ok_rebuild",
            lambda: (m.pm.reinstall_deps(pid), m.core_op(Msg.of("ui.deps_reinstalling", name=name))))))
        ol.addWidget(button(m.tr("ui.delete_plugin"), "danger", lambda: confirm(
            m, self, m.tr("ui.confirm_delete_plugin", name=name), "ui.ok_delete",
            lambda: (m.pm.delete_plugin(pid, False), m.core_op(Msg.of("ui.plugin_deleted", name=name))))))
        ol.addWidget(button(m.tr("ui.delete_all"), "danger", lambda: confirm(
            m, self, m.tr("ui.confirm_delete_all", name=name), "ui.ok_delete",
            lambda: (m.pm.delete_plugin(pid, True), m.core_op(Msg.of("ui.plugin_deleted", name=name))))))
        v.addWidget(ops)
        if man.loaded:
            v.addSpacing(t.d("gap"))
            v.addWidget(label(m.tr("ui.linkmap"), "small"))
            lm = m.snap.get("linkmap", {}).get(pid, {"rows": [], "scopes": [], "runtime": False})
            rows = linkmap.build(man.ports, lm["rows"], lm["runtime"])
            if not rows:
                v.addWidget(label(m.tr("ui.no_ports"), "small"))
            for row in rows:
                v.addWidget(self._port_row(row))
                for child in row.children:
                    v.addWidget(self._port_row(child, indent=True))
        return w

    def _port_row(self, row: linkmap.MapRow, indent: bool = False) -> QFrame:
        m, t = self.model, self.model.tokens
        port, state, peers = row.port, row.state, row.peers
        f = QFrame()
        f.setProperty("role", "port")
        g = QGridLayout(f)
        g.setContentsMargins(t.px(8) + (t.px(24) if indent else 0), t.px(5), t.px(8), t.px(5))
        g.setHorizontalSpacing(t.d("gap"))
        g.setVerticalSpacing(t.px(2))
        g.addWidget(label("" if indent else port.direction, "mono", "muted"), 0, 0, Qt.AlignTop)
        text = m.i18n.pick(port.label, port.label_i18n) if port.source == "manifest" else port.label
        head = QHBoxLayout()
        head.setSpacing(t.px(6))
        head.addWidget(label(port.topic, "mono", wrap=True))
        if row.group:
            note = m.tr("ui.declared_scope_short") if row.count is None else m.tr("ui.port_group_count", count=row.count)
            if row.count is not None and row.count and not row.children:
                note += "  " + m.tr("ui.port_group_folded")
            head.addWidget(label(note, "small", "muted"))
        elif text and not port.topic.endswith(text):
            head.addWidget(label(text, "small"))
        domain = topics.domain_of(port.topic)
        if domain and not port.topic.startswith("system.") and domain not in self.known_domains:
            mark = Indicator(m, "warn", t.px(10))
            mark.setToolTip(m.tr("link.unknown_domain", domain=domain))
            head.addWidget(mark)
        head.addStretch(1)
        g.addLayout(head, 0, 1)

        peer = QHBoxLayout()
        peer.setSpacing(t.px(6))
        pub = port.direction == "publish"
        peer.addWidget(label("-->" if pub else "<--", "mono", "muted"))
        if state == "connected":
            for i, ps in enumerate(peers):
                text = m.tr("ui.peer_count", name=m.name(ps.pid), count=ps.count) if ps.count > 1 else m.name(ps.pid)
                peer.addWidget(label(text + ("," if i < len(peers) - 1 else ""), "small",
                                     None if ps.running else "disabled"))
        elif state == "idle":
            names = ", ".join(m.name(ps.pid) for ps in peers)
            peer.addWidget(label(m.tr("link.peer_stopped_publish" if pub else "link.peer_stopped_subscribe",
                                      name=names), "small", "disabled", wrap=True))
        else:
            peer.addWidget(label(m.tr("ui.no_receiver" if pub else "ui.no_sender"), "small"))
        if port.expect_peer == "warn" and state != "connected":
            mark = Indicator(m, "warn")
            mark.setToolTip(m.tr("link.peer_missing_publish" if pub else "link.peer_missing_subscribe",
                                 topic=port.topic))
            peer.addWidget(mark)
            peer.addWidget(label("[!]", "small", "warn"))
        peer.addStretch(1)
        g.addLayout(peer, 1, 1)
        reason = m.i18n.pick(port.reason, port.reason_i18n) if port.source == "manifest" else port.reason
        if reason and not indent:
            g.addWidget(label(m.tr("ui.reason", reason=reason), "small", wrap=True), 2, 1)
        g.setColumnStretch(1, 1)
        g.setColumnMinimumWidth(0, t.px(80))
        return f

    def _permissions(self, v: QVBoxLayout, man) -> None:
        m, t = self.model, self.model.tokens
        ports = man.ports
        perms = [k for k, ok in [
            ("perm.link_publish", any(x.direction == "publish" for x in ports)),
            ("perm.link_subscribe", any(x.direction == "subscribe" for x in ports)),
            ("perm.discovery", man.discovery),
            ("perm.osc_send", any(x.direction == "publish" and x.topic == "osc.in.vrc" for x in ports)),
            ("perm.external_program", bool(man.external_programs)),
            ("perm.webview", man.ui_mode == "webview")] if ok]
        if not perms:
            return
        v.addSpacing(t.d("gap"))
        v.addWidget(label(m.tr("ui.permissions"), "small"))
        chips = QWidget()
        fl = FlowLayout(t.px(6))
        chips.setLayout(fl)
        for k in perms:
            ch = QFrame()
            ch.setProperty("role", "chip")
            hl = QHBoxLayout(ch)
            hl.setContentsMargins(t.px(8), t.px(2), t.px(8), t.px(2))
            hl.addWidget(label(m.tr(k), "small"))
            fl.addWidget(ch)
        v.addWidget(chips)
        for prog in man.external_programs:
            reason = m.i18n.pick(prog.reason, prog.reason_i18n)
            v.addWidget(label(f"{prog.id}: {prog.url}" + (f" — {reason}" if reason else ""), "small", wrap=True))

    # ==================================================================
    # 統計・ログ(上部の切り替えで片方ずつ出す。ログのスクロールと画面のスクロールが重ならないように)
    # ==================================================================
    def _tab_stats(self) -> None:
        m = self.model
        self.body.addWidget(segmented(m, [(k, m.tr(f"ui.view_{k}")) for k in STATS_VIEWS], m.stats_view,
                                      m.set_stats_view))
        if m.stats_view == "log":
            self._view_log()
        else:
            self._view_stats()

    def _view_stats(self) -> None:
        m, t = self.model, self.model.tokens
        self._row(label(m.tr("ui.stats_note", limit=FLOOD_RATE, sec=FLOOD_SEC), "small", wrap=True),
                  button(m.tr("ui.reset_counters"), None, m.pm.reset_counters))
        n = len(m.order()) + 2                       # プラグイン + 本体 + ソフト全体
        tbl = DataTable(n, len(self.STATS_COLS))
        tbl.setHorizontalHeaderLabels([m.tr(c) for _, c in self.STATS_COLS])
        tbl.horizontalHeaderItem(0).setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        tbl.verticalHeader().hide()
        tbl.verticalHeader().setDefaultSectionSize(t.d("row_height"))
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tbl.setSelectionMode(QAbstractItemView.NoSelection)
        tbl.setFocusPolicy(Qt.NoFocus)
        tbl.setShowGrid(False)
        tbl.setWordWrap(False)
        tbl.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        hh = tbl.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.Fixed)
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.sectionClicked.connect(self._sort_stats)
        hh.setFixedHeight(t.px(52))
        # 高さは右ペインの表示範囲に合わせて伸縮させ、表の中だけをスクロールさせる(ログと同じ。13_ui_core_panel/other_tabs.md §3.1)
        tbl.setMinimumHeight(t.px(160))
        # 内容に合わせた自動の列幅(ResizeToContents)は、セルを書き換えるたびに全行を計り直して重いため使わない
        tbl.ensurePolished()
        bold = QFont(tbl.font())
        bold.setBold(True)
        fm, fm_bold = QFontMetrics(tbl.font()), QFontMetrics(bold)
        samples = self._stats_samples(fm_bold)
        for j, (k, head) in enumerate(self.STATS_COLS[1:], start=1):
            widest = max([fm_bold.horizontalAdvance(sample) for sample in samples[k]]
                         + [fm.horizontalAdvance(line) for line in m.tr(head).split("\n")])
            # QSS の item の左右の余白(px(8) × 2)を列幅に足し、その上で切り詰められない余裕を取る
            tbl.setColumnWidth(j, widest + 2 * t.px(8) + t.px(10))
        self._stats_cells = {}
        for i in range(n):
            for j in range(len(self.STATS_COLS)):
                item = QTableWidgetItem("")
                item.setTextAlignment((Qt.AlignLeft if j == 0 else Qt.AlignRight) | Qt.AlignVCenter)
                if i >= n - 2:                       # 本体・ソフト全体
                    item.setFont(bold)
                tbl.setItem(i, j, item)
        self.stats_table = tbl
        self.body.addWidget(tbl, 1)
        if self.sampler is None:
            self.sampler = ResourceSampler()
        self.sampler.sample(m.plugins(), self.cache.render_pids())
        self._res_tick = 0
        self._fill_stats()

    def _stats_samples(self, fm: QFontMetrics) -> dict[str, tuple[str, ...]]:
        """列幅を決めるための見本。列幅は表を作るときに1回だけ決め、更新のたびに計り直さない。

        数字・小数点・単位の文字は1文字ずつ幅が違うので、**その中で一番広いものを使って**
        起こりうる最長の形を組み立てる。決め打ちの文字列を並べると、そこに無い組み合わせ
        (例: `88.8 MB`。`M` は `G` より広い)が出たときに切り詰められる。
        """
        d = max("0123456789", key=fm.horizontalAdvance)
        widest = lambda units: max(units, key=fm.horizontalAdvance)   # noqa: E731
        # 件数は 3桁 / 1〜2桁+小数1桁+単位 / 3桁+単位 の3通り(09_statistics.md §4.1)
        unit = widest(COUNT_UNITS[1:])
        count = (d * 3, f"{d}{d}.{d}{unit}", f"{d * 3}{unit}")
        byte = widest(BYTE_UNITS)
        return dict.fromkeys(self.FLOW_KEYS, count) | {
            "cpu": (f"{d}{d}.{d}%",), "mem": (f"{d}{d}.{d} {byte}", f"{d * 3} {byte}")}

    def _sort_stats(self, col: int) -> None:
        key = self.STATS_COLS[col][0]
        s = self.stats_sort
        s["desc"] = not s["desc"] if s["key"] == key else True
        s["key"] = key
        self._fill_stats()

    def _fill_stats(self) -> None:
        """プラグインの行(並べ替えの対象)の下に、本体・ソフト全体の2行を固定で置く。"""
        m, t = self.model, self.model.tokens
        tbl = self.stats_table
        res = self.sampler.values if self.sampler else {}
        per = res.get("plugins", {})
        rows = []
        for pid in m.order():
            p = m.plugin(pid)
            sent, recv, dropped, oversize = p["counters"]
            sr, rr = m.rate(pid)
            cpu, mem = per.get(pid) or (None, None)
            rows.append(dict(p=p, name=m.name(pid), sent_rate=sr, sent=sent, recv_rate=rr, recv=recv,
                             dropped=dropped, oversize=oversize, cpu=cpu, mem=mem))
        key = self.stats_sort["key"]
        if key:
            desc = self.stats_sort["desc"]
            rows.sort(key=lambda r: -1 if r[key] is None else r[key], reverse=(not desc) if key == "name" else desc)
        flows = {k: sum(r[k] for r in rows) for k in self.FLOW_KEYS}
        fixed = []
        for name, key_, extra in (("ui.stats_core", "core", {}), ("ui.stats_software", "software", flows)):
            cpu, mem = res.get(key_) or (None, None)
            fixed.append(dict(name=m.tr(name), cpu=cpu, mem=mem, **extra))
        tones = {"warn": t.qcolor("status_warn"), "muted": t.qcolor("text_muted"), "": t.qcolor("text")}
        if tbl.rowCount() != len(rows) + len(fixed):
            return
        # 表示が変わったセルだけを書き換える(250ms ごとに全セルを作り直すと、再描画とレイアウトで画面がもたつく)
        cells = self._stats_cells
        for i, r in enumerate(rows + fixed):
            summary = "p" not in r
            for j, (k, _) in enumerate(self.STATS_COLS):
                if k == "name":
                    text = ("! " if r.get("dropped") and not summary else "") + r["name"]
                elif r.get(k) is None:
                    text = "-"
                elif k == "cpu":
                    text = fmt_pct(r[k])
                elif k == "mem":
                    text = fmt_bytes(r[k])
                else:
                    text = fmt_num(r[k])
                tone = ""
                if not summary:
                    if (k == "dropped" and r["dropped"]) or (k == "sent_rate" and r["sent_rate"] > FLOOD_RATE):
                        tone = "warn"
                    elif j == 0 and r["p"]["state"] != "running":
                        tone = "muted"
                if cells.get((i, j)) == (text, tone):
                    continue
                cells[(i, j)] = (text, tone)
                item = tbl.item(i, j)
                item.setText(text)
                item.setForeground(tones[tone])

    # ==================================================================
    # 設定
    # ==================================================================
    def _tab_settings(self) -> None:
        m, t = self.model, self.model.tokens
        c = card()
        g = QGridLayout(c)
        g.setContentsMargins(t.d("pad"), t.d("pad"), t.d("pad"), t.d("pad"))
        g.setHorizontalSpacing(t.d("pad"))
        g.setVerticalSpacing(t.px(6))
        r = 0
        too_wide = [p for p in ("M", "L") if preset_width(p) >= m.available_width]
        g.addWidget(label(m.tr("ui.setting_size")), r, 0)
        g.addWidget(segmented(m, [("S", "S"), ("M", "M"), ("L", "L")], m.preset, m.set_preset, disabled=too_wide), r, 1)
        r += 1
        note = m.tr("ui.setting_size_note", scale=t.k, width=t.d("window_width"))
        if too_wide:
            note += "\n" + m.tr("ui.setting_size_limited")
        g.addWidget(label(note, "small", wrap=True), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_theme")), r, 0)
        g.addWidget(segmented(m, [("light", m.tr("ui.theme_light")), ("dark", m.tr("ui.theme_dark"))],
                              t.theme, m.set_theme), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_theme_note"), "small"), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_language")), r, 0)
        lang_row = QHBoxLayout()
        combo = ComboBox()
        combo.addItem(m.tr("ui.lang_auto"), "auto")
        for lf in m.i18n.available():
            combo.addItem(lf.display_name, lf.tag)       # 各言語自身の表記で出す
        setting = m.state.window["language"]
        combo.setCurrentIndex(max(0, combo.findData(setting if m.i18n.has(setting) else "auto")))
        combo.currentIndexChanged.connect(lambda _i: m.set_language(combo.currentData()))
        lang_row.addWidget(combo, 1)
        lang_row.addWidget(button(m.tr("ui.reload_lang"), None, m.reload_languages))
        g.addLayout(lang_row, r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_notice_rotate")), r, 0)
        options = [(s, m.tr("ui.notice_rotate_sec", sec=s) if s else m.tr("ui.notice_rotate_off"))
                   for s in NOTICE_ROTATE_CHOICES]
        g.addWidget(segmented(m, options, m.state.window["notice_rotate_sec"], m.set_notice_rotate), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_notice_rotate_note"), "small", wrap=True), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_activity_blink")), r, 0)
        names = dict(zip(ACTIVITY_BLINK_CHOICES, ("off", "slow", "normal", "fast"), strict=True))
        options = [(ms, m.tr(f"ui.activity_blink_{names[ms]}")) for ms in ACTIVITY_BLINK_CHOICES]
        g.addWidget(segmented(m, options, m.state.window["activity_blink_ms"], m.set_activity_blink), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_activity_blink_note"), "small", wrap=True), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_channel")), r, 0)
        upd = m.state.update
        if DEV:                                  # 開発用のアプリは開発者版だけを受け取る(16_updater.md §7)
            g.addWidget(label(m.tr("ui.channel_dev")), r, 1)
        else:
            options = [(k, m.tr(f"ui.channel_{k}")) for k in ("stable", "preview")]
            g.addWidget(segmented(m, options, upd["channel"], m.set_channel), r, 1)
        r += 1
        note = m.tr(f"ui.channel_{upd['channel']}_note")
        waiting = m.updates.waiting_stable()
        if waiting:
            note += "\n" + m.tr("update.waiting_stable", version=waiting)
        g.addWidget(label(note, "small", wrap=True), r, 1)
        r += 1
        u = m.updates
        g.addWidget(label(m.tr("ui.old_setting")), r, 0)
        old = QCheckBox(m.tr("ui.old_enable"))
        old.setChecked(u.updater.allow_old)
        old.setEnabled(u.enabled and not u.busy)
        old.toggled.connect(self._toggle_old)
        g.addWidget(old, r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.old_setting_note"), "small", wrap=True), r, 1)
        r += 1
        if u.updater.allow_old or "core" in u.updater.pins:
            line = QHBoxLayout()
            line.setSpacing(t.d("gap"))
            pinned = "ui.old_core_pinned" if "core" in u.updater.pins else "ui.old_core"
            line.addWidget(label(m.tr(pinned, version=u.updater.version)))
            line.addWidget(self._version_button("core", "ui.versions_pick"))
            line.addStretch(1)
            g.addLayout(line, r, 1)
            r += 1
            if not any(x["release"].version != u.updater.version for x in u.versions("core")):
                g.addWidget(label(m.tr("ui.old_none"), "small", wrap=True), r, 1)
                r += 1
        g.addWidget(label(m.tr("custom.setting")), r, 0)
        stopped = m.custom_stopped()
        custom = QCheckBox(m.tr("custom.enable"))
        custom.setChecked(m.state.custom_tools["enabled"])
        custom.setEnabled(stopped is None or custom.isChecked())     # 止められている間も、オフにはできる
        custom.toggled.connect(self._toggle_custom)
        g.addWidget(custom, r, 1)
        r += 1
        note = m.tr("custom.setting_note")
        if stopped is not None:
            note += "\n" + "\n".join(x for x in (m.tr("custom.stopped"), m.updates.text(stopped)) if x)
        g.addWidget(label(note, "small", wrap=True), r, 1)
        r += 1
        g.addWidget(label(m.tr("ui.setting_debug")), r, 0)
        dbg = QCheckBox(m.tr("ui.debug_log"))
        dbg.setChecked(m.log.debug_enabled)
        dbg.toggled.connect(m.set_debug)
        g.addWidget(dbg, r, 1)
        g.setColumnStretch(1, 1)
        g.setColumnMinimumWidth(0, t.px(180))
        self.body.addWidget(c)

    def _toggle_old(self, on: bool) -> None:
        """オンにするときは注意を、固定したままオフにするときは最新に戻ることを確かめる(16_updater.md §6)。"""
        m, u = self.model, self.model.updates
        if on:
            days = u.feed.old_days if u.feed else OLD_DAYS
            confirm(m, self, m.tr("ui.old_warning", days=days), "ui.old_enable_ok", lambda: u.set_allow_old(True))
        elif u.updater.pins:
            confirm(m, self, m.tr("ui.old_off"), "ui.old_off_ok", lambda: u.set_allow_old(False))
        else:
            u.set_allow_old(False)
        m.changed.emit()                                 # やめたときは、チェックを元に戻す

    def _toggle_custom(self, on: bool) -> None:
        """オンにするときだけ、何が起こりうるかを説明して同意を得る(17_tool_guard.md §3)。"""
        m = self.model
        if on:
            confirm(m, self, m.tr("custom.enable_warning"), "custom.enable_ok", lambda: m.set_custom_tools(True))
            m.changed.emit()                         # やめたときは、チェックを元に戻す
        else:
            m.set_custom_tools(False)

    def _view_log(self) -> None:
        m, t = self.model, self.model.tokens
        flt = m.log_filter
        level = ComboBox()
        level.addItem(m.tr("ui.log_level_info"), "INFO")
        level.addItem(m.tr("ui.log_level_warn"), "WARN")
        level.setCurrentIndex(0 if flt["level"] == "INFO" else 1)
        level.currentIndexChanged.connect(lambda _: (flt.update(level=level.currentData()), self._fill_log()))
        src = ComboBox()
        src.addItem(m.tr("ui.log_all_sources"), "all")
        for s in ["core", *m.order()]:
            src.addItem(s, s)
        src.setCurrentIndex(max(0, src.findData(flt["source"])))
        src.currentIndexChanged.connect(lambda _: (flt.update(source=src.currentData()), self._fill_log()))
        h = QHBoxLayout()
        h.setSpacing(t.d("gap"))
        h.addWidget(level)
        h.addWidget(src)
        h.addStretch(1)
        h.addWidget(button(m.tr("ui.open_log_dir"), None, lambda: open_folder(paths.LOGS_DIR)))
        self.body.addLayout(h)

        tbl = DataTable(0, 4)
        tbl.setHorizontalHeaderLabels([m.tr("ui.col_time"), m.tr("ui.col_level"), m.tr("ui.col_source"),
                                       m.tr("ui.col_text")])
        tbl.verticalHeader().hide()
        tbl.verticalHeader().setDefaultSectionSize(t.px(30))
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tbl.setAlternatingRowColors(True)
        tbl.setWordWrap(False)
        hh = tbl.horizontalHeader()
        for i in range(3):
            hh.setSectionResizeMode(i, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.Stretch)
        tbl.setMinimumHeight(t.px(160))            # 高さは右ペインの表示範囲に合わせて伸縮する
        self.log_table = tbl
        self.body.addWidget(tbl, 1)
        self._fill_log()

    def _fill_log(self) -> None:
        m, t = self.model, self.model.tokens
        tbl = self.log_table
        seq, entries = m.log.snapshot()
        self._log_seq = seq
        flt = m.log_filter
        rank = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3}
        min_rank = 2 if flt["level"] == "WARN" else 1
        items = [e for e in reversed(entries)
                 if rank[e["level"]] >= min_rank and flt["source"] in ("all", e["source"])]
        tone = {"WARN": t.qcolor("status_warn"), "ERROR": t.qcolor("status_error")}
        tbl.setRowCount(len(items))
        for r, e in enumerate(items):
            lv = {"ERROR": "✕ ERROR", "WARN": "▲ WARN"}.get(e["level"], e["level"])
            src = e["source"] + ("" if e["subsystem"] == "-" else f"/{e['subsystem']}")
            for col, text in enumerate([e["time"].strftime("%H:%M:%S.%f")[:-3], lv, src, e["text"]]):
                it = QTableWidgetItem(text)
                if col == 3:
                    it.setToolTip(text)
                if col == 1 and e["level"] in tone:
                    it.setForeground(tone[e["level"]])
                tbl.setItem(r, col, it)

    # ==================================================================
    # 使い方・情報(使い方 → バージョン情報 → OSSのライセンス表示)
    # ==================================================================
    HELP_SECTIONS = ("screen", "start", "link", "plugins", "redeploy", "other")

    def _tab_help(self) -> None:
        self._help_head("ui.help_head_usage")
        self._help_usage()
        self._help_head("ui.help_head_version")
        self._help_version()
        self._help_changes()
        self._help_head("ui.help_head_oss")
        self._help_licences()

    def _help_head(self, key: str) -> None:
        """節の大見出しと、その直下の全幅の区切り線。節の間はカードの間隔より広く空ける。"""
        m, t = self.model, self.model.tokens
        if self.body.count():
            self.body.addSpacing(t.d("pad"))
        box = QVBoxLayout()
        box.setSpacing(t.d("gap"))
        box.addWidget(label(m.tr(key), "head"))
        rule = QFrame()
        rule.setProperty("role", "headRule")
        box.addWidget(rule)
        self.body.addLayout(box)

    def _help_usage(self) -> None:
        m, t = self.model, self.model.tokens
        for key in self.HELP_SECTIONS:
            c = card()
            v = QVBoxLayout(c)
            v.setContentsMargins(t.d("pad"), t.d("pad"), t.d("pad"), t.d("pad"))
            v.setSpacing(t.d("gap"))
            v.addWidget(label(m.tr(f"ui.help_{key}_title"), "rowTitle"))
            for para in m.tr(f"ui.help_{key}_body").split("\n"):
                v.addWidget(label(para, None, None, wrap=True))
            self.body.addWidget(c)

    def _help_version(self) -> None:
        m, t = self.model, self.model.tokens
        info = version_info()
        c = card()
        g = QGridLayout(c)
        g.setContentsMargins(t.d("pad"), t.d("pad"), t.d("pad"), t.d("pad"))
        g.setHorizontalSpacing(t.d("pad"))
        commit = info.get("commit") or ""
        rows = [("ui.info_name", APP_NAME),
                ("ui.info_version", info.get("version", "?") + (f" ({commit})" if commit else "")),
                ("ui.info_build", info.get("build", "?")), ("ui.info_api", str(SUPPORTED_API))]
        for i, (k, val) in enumerate(rows):
            g.addWidget(label(m.tr(k), "muted"), i, 0)
            g.addWidget(label(val), i, 1)
        i = len(rows)
        u = m.updates
        channel = m.tr(f"ui.channel_{m.state.update['channel']}")
        if not u.enabled:
            text = m.tr("ui.update_disabled")
        elif u.plan.release is not None:
            text = m.tr("ui.update_status_offer", channel=channel, version=u.plan.release.version)
        elif u.tools:
            text = m.tr("ui.update_status_tools", channel=channel, count=len(u.tools))
        else:
            text = m.tr("ui.update_status_latest" if u.checked_at else "ui.update_status_unknown", channel=channel)
        g.addWidget(label(m.tr("ui.info_update"), "muted"), i, 0)
        line = QHBoxLayout()
        line.addWidget(label(text), 1)
        if u.has_offer and u.plan.kind != "manual":
            line.addWidget(self._update_button())
        g.addLayout(line, i, 1)
        g.setColumnStretch(1, 1)
        self.body.addWidget(c)
        if not DEV:                              # ダウンロードページにあるのは通常版だけ
            links = QHBoxLayout()
            links.addWidget(button(m.tr("ui.update_open_page"), "small", lambda: webbrowser.open(DOWNLOAD_PAGE)))
            links.addStretch(1)
            self.body.addLayout(links)

    def _help_changes(self) -> None:
        """更新履歴。新しい順に数版だけ出し、残りは「すべて表示」で出す(13_ui_core_panel/other_tabs.md §4.2.1)。"""
        m, t = self.model, self.model.tokens
        entries = changes.load(paths.CHANGES_FILE)
        if not entries:
            return
        c = card()
        v = QVBoxLayout(c)
        v.setContentsMargins(*[t.d("pad")] * 4)
        v.setSpacing(t.d("gap"))
        v.addWidget(label(m.tr("ui.info_changes"), "rowTitle"))
        for e in entries if self.changes_all else entries[:changes.SHOWN]:
            box = QVBoxLayout()
            box.setSpacing(t.px(4))
            box.addWidget(label(e["version"], "mono", "muted"))
            for para in m.i18n.pick(e["en-GB"], e).split("\n"):
                box.addWidget(label(para, None, None, wrap=True))
            v.addLayout(box)
        if not self.changes_all and len(entries) > changes.SHOWN:
            line = QHBoxLayout()
            line.addWidget(button(m.tr("ui.info_changes_all", count=len(entries)), None, self._show_all_changes))
            line.addStretch(1)
            v.addLayout(line)
        self.body.addWidget(c)

    def _show_all_changes(self) -> None:
        self.changes_all = True
        self.rebuild()

    def _help_licences(self) -> None:
        m, t = self.model, self.model.tokens
        tbl = DataTable(len(CORE_OSS), 2)
        tbl.setHorizontalHeaderLabels([m.tr("ui.info_oss"), m.tr("ui.info_licence")])
        tbl.verticalHeader().hide()
        tbl.verticalHeader().setDefaultSectionSize(t.d("row_height"))
        tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        tbl.setSelectionMode(QAbstractItemView.NoSelection)
        tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        tbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        for r, (n, lic) in enumerate(CORE_OSS):
            tbl.setItem(r, 0, QTableWidgetItem(n))
            tbl.setItem(r, 1, QTableWidgetItem(lic))
        tbl.setFixedHeight(t.d("row_height") * len(CORE_OSS) + t.px(40))
        self.body.addWidget(tbl)
        for key in ("ui.info_gpl", "ui.info_lgpl"):
            self.body.addWidget(label(m.tr(key), "small", wrap=True))
