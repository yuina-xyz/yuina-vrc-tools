"""GUI 側のモデル。Process Manager のスナップショットを 250ms ごとにポーリングし、表示用の判定を行う。

状態インジケータの判定 ...... core/02_process_lifecycle.md §2
左ペインのメッセージ ........ core/11_ui_left_pane/row.md §1.3
通知の切り替え表示 .......... core/11_ui_left_pane/row.md §1.5
流量のレート ................ core/09_statistics.md §2
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from datetime import datetime

from PySide6.QtCore import QObject, QTimer, Signal

from .. import bundled
from ..bundled import deploy_bundled  # noqa: F401  main.py から使う
from ..localization import Msg
from ..manifest import is_custom
from .tokens import Tokens, preset_width

POLL_MS = 250
BLINK_MS = 500
CORE_OP_SEC = 30            # 本体操作の結果を本体機能行に出しておく時間(11_ui_left_pane/row.md §1.3)
MUTE_PENDING_SEC = 3
TABS = ("news", "plugins", "stats", "settings", "help")
STATS_VIEWS = ("stats", "log")              # 「統計・ログ」タブの中の切り替え(13_ui_core_panel/other_tabs.md §1)
MEDIA_KINDS = ("audio", "screen", "mic", "stream")
# プラグインの notices の level → 文言の色(QSS の tone)。plugin/03_control_channel/to_core.md §1
LEVEL_TONE = {"normal": "", "info": "info", "success": "success", "warn": "warn", "error": "error",
              "live": "live", "count": "badge"}


COUNT_UNITS = ("", "k", "M", "G", "T")
BYTE_UNITS = ("B", "KB", "MB", "GB", "TB")


def _scaled(value: float, step: float, units: tuple[str, ...]) -> tuple[str, str]:
    """数字が3桁を超えないように単位を繰り上げ、(数字, 単位) を返す(09_statistics.md §4.1)。

    単位を上げていない間は整数のまま(`0` 〜 `999`)。上げたあとは、整数部が2桁までなら小数1桁、
    3桁なら小数なしにする(`1.2k` / `12.3k` / `123k`)。列幅を広げずに桁を読めるようにするため。
    """
    v, i = float(value), 0
    while i < len(units) - 1 and v >= 1000:
        v, i = v / step, i + 1
    if i == 0:
        return f"{v:.0f}", units[0]
    text = f"{v:.1f}" if v < 99.95 else f"{v:.0f}"
    if float(text) >= 1000 and i < len(units) - 1:   # 丸めで4桁になったら、もう一段繰り上げる
        v, i = v / step, i + 1
        text = f"{v:.1f}"
    return text, units[i]


def fmt_num(n: float) -> str:
    """件数(累計・レート)の表示。3桁を超えないように k / M / G / T を切り替える。"""
    text, unit = _scaled(n, 1000.0, COUNT_UNITS)
    return text + unit


def fmt_bytes(n: float) -> str:
    """メモリ使用量の表示。3桁を超えないように B / KB / MB / GB / TB を切り替える。
    1段は1024倍(タスクマネージャーと同じ)。"""
    text, unit = _scaled(n, 1024.0, BYTE_UNITS)
    return f"{text} {unit}"


def fmt_pct(v: float) -> str:
    """CPU 使用率の表示。0.1%刻みで、3桁を超えないように 99.9% を上限にする。"""
    return f"{min(v, 99.9):.1f}%"


def shown_in_left_pane(p: dict, hidden: bool, show_all: bool) -> bool:
    """通常表示に出すツールか(11_ui_left_pane/list.md §4)。

    通常表示は**いま動かしているもの**だけを出す。稼働中(起動中を含む)で、かつ「一覧に表示」が
    入っているツールを出し、停止中のツールと「一覧に表示」を外したツールは隠す。
    ただし、エラー・活動表示・件数表示・メディア使用表示がある間は設定と状態に関係なく出す。
    黄の通知は弱い通知なので出さない。「すべて表示」中はすべて出す。
    """
    if show_all:
        return True
    if p["state"] == "error" or p["activity"] or p["badge"] or p.get("media"):
        return True
    return not hidden and p["state"] in ("starting", "running")


def sticky_in_left_pane(p: dict) -> bool:
    """スクロールしても一覧の上端・下端に留める行(11_ui_left_pane/list.md §5)。活動表示(状態不明を含む)か
    メディア使用表示があるツール。"""
    return bool(p["activity"]) or bool(p.get("media"))


class AppModel(QObject):
    changed = Signal()          # 表示内容が変わった(ビューを組み直す)
    tick = Signal()             # 250ms ポーリング
    blink = Signal(bool)        # 500ms 共有点滅タイマー(起動中の ▶)
    live_blink = Signal(bool)   # 活動中の ◉ の明暗。間隔は設定で選ぶ(止めると常に True)
    rotated = Signal()          # 通知の切り替え表示を1つ進める(全行同時)
    style_changed = Signal()    # テーマ・スケール変更(QSS を作り直す)
    _redeployed = Signal(int, list)     # 標準プラグインの再配置が終わった(件数・失敗した ID)
    question = Signal(dict)     # 準備ワーカーからの問い合わせ(外部プログラムのダウンロード同意)

    def __init__(self, pm, state, i18n, log, available_width: int) -> None:
        super().__init__()
        self._redeploying = False
        self._redeployed.connect(self._on_redeployed)
        self.pm, self.state, self.i18n, self.log = pm, state, i18n, log
        self.available_width = available_width
        win = state.window
        self.preset = win["size_preset"]
        self.downgraded = False
        while preset_width(self.preset) >= available_width and self.preset != "S":
            self.preset = {"L": "M", "M": "S"}[self.preset]
            self.downgraded = True
        self.tokens = Tokens(self.preset, win["theme"])
        self.selected = "core"
        self.core_tab = "news"
        self.stats_view = "stats"
        self.expanded: set[str] = set()
        self.show_all = False                        # 左ペインの「すべて表示」。保存しない
        self.scroll_to: str | None = None            # 並べ替えた行。左ペインがその行を見える位置へ動かす
        self._tool_req_seen = 0                      # プラグインから届いた設定変更の要求のうち、処理済みの番号
        self._tool_settings_pushed: dict | None = None
        self.log_filter = {"level": "INFO", "source": "all"}
        self.updates = None                          # 更新(update_service.py)。main が入れる
        self.last_core_op: Msg | None = None
        self._core_op_at = 0.0                       # 出し始めた時刻(CORE_OP_SEC を過ぎたら出さない)
        if self.downgraded:
            self._set_core_op(Msg.of("ui.size_preset_downgraded", preset=self.preset))
            log.core("INFO", "ui", f"size preset downgraded to {self.preset}", "ui.size_preset_downgraded")
        if state.reset_notice:
            self._set_core_op(Msg.of("app.state_corrupt"))
        self.popped: set[str] = set()
        self.paused: set[str] = set()                # 操作が無いので画面を止めているツール(保存しない)
        # ポップアウトしているかどうかは保存しない(12_ui_right_pane/README.md §4)。
        # 起動した直後はどのツールもポップアウトしていない状態から始める
        self.snap = pm.snapshot
        self._seen_scan = 0
        self._autostart_done = False
        self._asked: set[int] = set()
        self._hist: dict[str, deque] = {}
        self.mute_pending: dict[tuple[str, str], tuple[bool, float]] = {}   # (pid, kind) -> (要求した値, 期限)
        self._signature = None
        self._links_of: dict | None = None           # _links_sig を作った連携マップ
        self._links_sig: tuple = ()
        self._blink_on = True
        self._poll = QTimer(self, interval=POLL_MS, timeout=self._on_poll)
        self._poll.start()
        self._blink = QTimer(self, interval=BLINK_MS, timeout=self._on_blink)
        self._blink.start()
        self.live_on = True
        self._live_blink = QTimer(self, timeout=self._on_live_blink)
        self._apply_live_blink()
        self.rotate_index = 0
        self._rotate = QTimer(self, timeout=self._on_rotate)
        self._apply_rotate()

    # =====================================================================
    # 参照
    # =====================================================================
    def tr(self, msg, **kw) -> str:
        return self.i18n.tr(msg, **kw)

    def plugins(self) -> dict:
        return self.snap["plugins"]

    def order(self) -> list[str]:
        return self.state.ordered_ids(list(self.plugins()))

    def is_listed(self, pid: str) -> bool:
        """「一覧に表示」の設定値。非表示にしても起動・停止・状態の集計には影響しない。"""
        return not self.state.data["tools"].get(pid, {}).get("hidden", False)

    def left_order(self) -> list[str]:
        """左ペインに実際に出すツール(設定・「すべて表示」・強い通知の有無で決まる)。"""
        return [pid for pid in self.order()
                if shown_in_left_pane(self.plugins()[pid], not self.is_listed(pid), self.show_all)]

    def hidden_count(self) -> int:
        """「すべて表示」を押すと増える行の数。通常表示では停止中のツールも隠れる(11_ui_left_pane/list.md §4.2)。"""
        shown = set(self.left_order())
        return sum(1 for pid in self.plugins() if pid not in shown)

    def plugin(self, pid: str) -> dict | None:
        return self.plugins().get(pid)

    def name(self, pid: str) -> str:
        p = self.plugin(pid)
        if p is None:
            return pid
        m = p["manifest"]
        return self.i18n.pick(m.name, m.name_i18n) if m.loaded else pid

    def display_state(self, p: dict) -> str:
        s = p["state"]
        if s == "running":
            warned = self.notice_msgs(p) or any(x["level"] in ("warn", "error") for x in p["plugin_notices"])
            return "warn" if warned else "ok"
        return s

    def notice_msgs(self, p: dict) -> list[Msg]:
        out = []
        if p["plugin_warn"]:
            out.append(Msg.text(p["plugin_warn"]))
        if p["dropping"]:
            out.append(Msg.of("link.dropping", count=p["dropping"]))
        out += p["notices"]
        return out if p["state"] == "running" else []

    def activity_text(self, activity: dict) -> Msg:
        label = Msg.text(activity["label"]) if activity["label"] else Msg.of("ui.activity_active")
        return Msg.of("ui.activity_stale", label=self.tr(label)) if activity["stale"] else label

    def badge_text(self, badge: dict) -> Msg:
        return Msg.text(badge["label"]) if badge["label"] else Msg.of("ui.badge_count", count=badge["count"])

    def row_notices(self, p: dict) -> list[tuple[Msg, str]]:
        """通常以外の状態を重い順に並べる。2件以上あれば切り替えて表示する(11_ui_left_pane/row.md §1.5)。
        活動の状態不明 > エラー理由 > error > 通知理由 > warn > 活動 > live > 件数 > count > info > success > normal。"""
        items = p["plugin_notices"]

        def level(name):
            return [(Msg.text(x["text"]), LEVEL_TONE[name]) for x in items if x["level"] == name]
        act = p["activity"]
        out = []
        if act and act["stale"]:
            out.append((self.activity_text(act), "live"))
        if p["state"] == "error" and p["error"]:
            out.append((p["error"], "error"))
        out += level("error")
        out += [(n, "warn") for n in self.notice_msgs(p)]
        out += level("warn")
        if act and not act["stale"]:
            out.append((self.activity_text(act), "live"))
        out += level("live")
        if p["badge"]:
            out.append((self.badge_text(p["badge"]), "badge"))
        for name in ("count", "info", "success", "normal"):
            out += level(name)
        return out

    def row_entries(self, p: dict) -> list[tuple[str, str]]:
        """行のメッセージ欄に出す (文言, tone) の並び。通知が無ければ 直近の log > 状態文言 の1件。"""
        entries = self.row_notices(p)
        if not entries:
            if p["state"] == "starting" and p["phase"]:
                entries = [(p["phase"], "")]
            elif p["state"] in ("running", "starting") and p["last_log"]:
                entries = [(Msg.text(p["last_log"]), "")]
            else:
                state_id = {"idle": "plugin.stopped", "starting": "plugin.starting"}.get(p["state"], "ui.state_ok")
                entries = [(Msg.of(state_id), "")]
        return [(self.tr(msg), tone) for msg, tone in entries]

    def core_notices(self) -> list[tuple[str, str]]:
        """本体自身の通知だけ。プラグインの状態は上部の件数表示とツール行で見る(11_ui_left_pane/row.md §1.3)。"""
        out = []
        failed = sum(1 for p in self.plugins().values() if not p["manifest"].loaded)
        if failed:
            out.append((self.tr("ui.core_load_failed", count=failed), "warn"))
        if self.last_core_op and self.last_core_op.id == "app.state_corrupt":
            out.append((self.tr(self.last_core_op), "warn"))
        if self.custom_stopped() is not None and any(is_custom(pid) and p["state"] in ("starting", "running")
                                                     for pid, p in self.plugins().items()):
            out.append((self.tr("custom.stop_running"), "warn"))      # 動いている最中には切らない(17_tool_guard.md §3)
        if self.updates is not None:
            out += [(self.tr(msg), "warn") for msg in self.updates.notices()]
        return out

    def core_state(self) -> str:
        return "warn" if self.core_notices() else "ok"

    def core_entries(self) -> list[tuple[str, str]]:
        """進めている更新 > 本体の通知 > 直近に行った本体操作の結果 > 現在の主要設定の要約。

        操作の結果は CORE_OP_SEC だけ出し、過ぎたら設定の要約へ戻す。出したままだと、
        終わった操作の文言が残り続けて、まだ作業中のように見えるためである。
        """
        if self.updates is not None and self.updates.busy:
            return [(self.tr(self.updates.busy), "")]
        notices = self.core_notices()
        if notices:
            return notices
        if self.last_core_op and time.monotonic() - self._core_op_at < CORE_OP_SEC:
            return [(self.tr(self.last_core_op), "")]
        theme = self.tr("ui.theme_dark" if self.tokens.theme == "dark" else "ui.theme_light")
        return [(self.tr("ui.summary", preset=self.preset, theme=theme), "")]

    def news_badge(self) -> dict | None:
        """未読のお知らせの件数表示。本体機能行とタイトルバーの印に使う。"""
        count = len(self.updates.unread_news()) if self.updates is not None else 0
        return {"kind": "news", "count": count, "label": self.tr("ui.news_unread_count", count=count)} if count else None

    def tooltip(self, p: dict) -> str:
        ds = self.display_state(p)
        lines = [self.tr("ui.tooltip_state", state=self.tr(f"ui.state_{ds}"))]
        if p["pid"] and p["state"] in ("running", "starting", "error"):
            lines.append(self.tr("ui.tooltip_pid", pid=p["pid"]))
        if p["last_pong"]:
            lines.append(self.tr("ui.tooltip_heartbeat", time=datetime.fromtimestamp(p["last_pong"]).strftime("%H:%M:%S")))
        if p["error"]:
            lines.append(self.tr("ui.tooltip_error", text=self.tr(p["error"])))
            hint = self.i18n.hint(p["error"])
            if hint:
                lines.append(self.tr("ui.tooltip_hint", text=hint))
            if p["error_detail"]:
                lines.append(self.tr("ui.tooltip_detail", text=p["error_detail"]))
        for n in self.notice_msgs(p):
            lines.append(self.tr("ui.tooltip_notice", text=self.tr(n)))
        for x in p["plugin_notices"]:
            lines.append(self.tr("ui.tooltip_notice", text=x["text"]))
        if p["activity"]:
            lines.append(self.tr("ui.tooltip_activity", text=self.tr(self.activity_text(p["activity"]))))
        if p["badge"]:
            lines.append(self.tr("ui.tooltip_badge", text=self.tr(self.badge_text(p["badge"]))))
        for item in p["media"]:
            lines.append(self.tr("ui.tooltip_media", text=self.media_text(item, item["muted"])))
        if not self.is_listed(p["id"]):
            lines.append(self.tr("ui.tooltip_hidden"))
        if p["counters"][2]:
            lines.append(f"{self.tr('ui.dropped')}: {p['counters'][2]}")
        return "\n".join(lines)

    def status_counts(self) -> dict[str, int]:
        """左ペイン上部の集計(11_ui_left_pane/README.md §1.1)。「一覧に表示」を外したツールも数える。
        起動中は稼働に合算する。live は活動中(状態不明を含む)のツール数、message は kind=message の件数の合計。"""
        c = {"idle": 0, "ok": 0, "warn": 0, "error": 0, "live": 0, "message": 0}
        for p in self.plugins().values():
            s = self.display_state(p)
            c["ok" if s == "starting" else s] += 1
            if p["activity"]:
                c["live"] += 1
            if p["badge"] and p["badge"]["kind"] == "message":
                c["message"] += p["badge"]["count"]
        return c

    def media_state(self, pid: str, item: dict) -> tuple[bool, bool]:
        """(表示するミュート状態, 応答待ちか)。要求した値をプラグインが報告するまでは要求した値を薄く出す。"""
        pending = self.mute_pending.get((pid, item["kind"]))
        if pending is None:
            return item["muted"], False
        return pending[0], True

    def media_text(self, item: dict, muted: bool) -> str:
        name = self.tr(f"ui.media_{item['kind']}")
        if item["label"]:
            name = f"{name} ({item['label']})"
        return self.tr("ui.media_muted" if muted else "ui.media_in_use", name=name)

    def rate(self, pid: str) -> tuple[float, float]:
        h = self._hist.get(pid)
        if not h or len(h) < 2:
            return 0.0, 0.0
        (t0, s0, r0), (t1, s1, r1) = h[0], h[-1]
        dt = (t1 - t0) or 1
        return max(0.0, (s1 - s0) / dt), max(0.0, (r1 - r0) / dt)

    def webview_visible(self, p: dict) -> bool:
        return p["manifest"].ui_mode == "webview" and p["state"] == "running" and bool(p["ui_url"])

    # =====================================================================
    # 操作
    # =====================================================================
    def select(self, target: str, tab: str | None = None) -> None:
        self.selected = target
        if tab:
            self.core_tab = tab
        self.changed.emit()

    def toggle(self, pid: str) -> None:
        p = self.plugin(pid)
        if p is None:
            return
        if p["state"] in ("idle", "error"):
            self.pm.start(pid)
        else:
            self.pm.stop(pid)

    def set_autostart(self, pid: str, value: bool) -> None:
        self.state.tool(pid)["autostart"] = value
        self.state.changed()

    def set_listed(self, pid: str, listed: bool) -> None:
        self.state.tool(pid)["hidden"] = not listed
        self.state.changed()
        self.changed.emit()

    def set_stats_view(self, view: str) -> None:
        self.stats_view = view
        self.changed.emit()

    def toggle_mute(self, pid: str, kind: str) -> None:
        p = self.plugin(pid)
        item = next((x for x in (p or {}).get("media", []) if x["kind"] == kind), None)
        if item is None or p["state"] != "running":
            return
        muted, _pending = self.media_state(pid, item)
        self.mute_pending[(pid, kind)] = (not muted, time.monotonic() + MUTE_PENDING_SEC)
        self.pm.request_mute(pid, kind, not muted)
        self.changed.emit()

    def files_dropped(self, pid: str, paths: list[str], x: int = 0, y: int = 0) -> None:
        """webview へファイル・フォルダが落とされた(12_ui_right_pane/webview_host.md §2)。稼働中のツールにだけ渡す。

        x / y は落とした場所(ページの中の CSS ピクセル)。使うかどうかはプラグインが決める。
        """
        p = self.plugin(pid)
        if p is None or p["state"] != "running":
            return
        self.pm.send_files_dropped(pid, paths, x, y)

    def ui_geometry(self, pid: str, hwnd: int, origin: tuple, size: tuple) -> None:
        """webview の画面上の位置が変わった(12_ui_right_pane/webview_host.md §3)。稼働中のツールにだけ渡す。"""
        p = self.plugin(pid)
        if p is None or p["state"] != "running":
            return
        self.pm.send_ui_geometry(pid, hwnd, origin, size)

    def set_show_all(self, value: bool) -> None:
        self.show_all = value
        self.changed.emit()

    def set_popped(self, pid: str, popped: bool) -> None:
        # 出したかどうかは state.json に書かない(12_ui_right_pane/README.md §4)。
        # 置き場所(popout_geometry)だけはウィンドウ側が保存する
        if popped:
            self.popped.add(pid)
        else:
            self.popped.discard(pid)
        self.changed.emit()

    def move(self, pid: str, delta: int) -> bool:
        """左ペインの並び順を 1段動かす。

        **左ペインに出していないツールも含めて、隣と入れ替える**(11_ui_left_pane/list.md §1)。
        右ペインの操作エリアの ▲▼ と、本体機能パネルの詳細のどちらからでもこの振る舞いにする。
        """
        order = self.order()
        if pid not in order:
            return False
        i = order.index(pid) + delta
        if not 0 <= i < len(order):
            return False
        self.state.swap(pid, order[i], list(self.plugins()))
        self.scroll_to = pid
        self.changed.emit()
        return True

    def move_range(self, pid: str) -> tuple[bool, bool]:
        """(上へ動かせるか, 下へ動かせるか)。右ペインの操作エリアの ▲▼ の有効・無効に使う。"""
        order = self.order()
        if pid not in order:
            return False, False
        i = order.index(pid)
        return i > 0, i < len(order) - 1

    # ---- プラグインからの設定変更(plugin/03_control_channel/to_core.md §1 の set_tool_settings) ----
    def tool_setting_labels(self) -> dict:
        """プラグインの設定画面に出す共通UIの文言。本体が表示言語で解決して渡す
        (プラグインごとに同じ文言を持たせない。15_localization.md §10)。"""
        return {"head": self.tr("ui.tool_settings_head"), "listed": self.tr("ui.show_in_list"),
                "listed_hint": self.tr("ui.show_in_list_hint"), "autostart": self.tr("ui.autostart"),
                "autostart_hint": self.tr("ui.autostart_hint")}

    def tool_settings(self) -> dict:
        """プラグインへ伝える「本体での扱い」(../plugin/09_webview_ui/views.md §1.2)。

        並べ替えは本体側だけで行うため、順番は渡さない。
        """
        return {pid: {"listed": self.is_listed(pid), "autostart": bool(self.state.tool(pid).get("autostart"))}
                for pid in self.plugins()}

    def _push_tool_settings(self) -> None:
        values = self.tool_settings()
        if values != self._tool_settings_pushed:
            self._tool_settings_pushed = values
            self.pm.set_tool_settings(values, self.tool_setting_labels())

    def _apply_tool_requests(self) -> None:
        reqs = [r for r in self.snap.get("tool_requests", ()) if r["id"] > self._tool_req_seen]
        if not reqs:
            return
        self._tool_req_seen = max(r["id"] for r in reqs)
        self.pm.ack_tool_requests(self._tool_req_seen)
        for r in reqs:
            pid = r["plugin"]
            if self.plugin(pid) is None:
                continue
            if "listed" in r:
                self.set_listed(pid, r["listed"])
            if "autostart" in r:
                self.set_autostart(pid, r["autostart"])
                self.changed.emit()

    def rescan(self) -> None:
        self.pm.scan()

    def set_preset(self, preset: str) -> None:
        if preset_width(preset) >= self.available_width and preset != "S":
            return
        self.preset = self.tokens.preset = preset
        self.state.window["size_preset"] = preset
        self.state.changed()
        self.style_changed.emit()
        self.changed.emit()

    def set_theme(self, theme: str) -> None:
        self.tokens.theme = theme
        self.state.window["theme"] = theme
        self.state.changed()
        self.pm.set_theme(theme)
        self.style_changed.emit()
        self.changed.emit()

    def set_language(self, setting: str) -> None:
        self.state.window["language"] = setting
        self.state.changed()
        tag = self.i18n.resolve_setting(setting)
        self.i18n.set_current(tag)
        self.pm.set_language(tag)
        self.pm.set_tool_settings(self.tool_settings(), self.tool_setting_labels())
        self.changed.emit()

    def reload_languages(self) -> None:
        n = self.i18n.reload()
        self.i18n.set_current(self.i18n.resolve_setting(self.state.window["language"]))
        self._set_core_op(Msg.of("ui.lang_reloaded", count=n))
        self.log.core("INFO", "ui", f"loaded {n} language files", "ui.lang_reloaded")
        self.changed.emit()

    def set_channel(self, channel: str) -> None:
        self.state.update["channel"] = channel
        self.state.changed()
        self.updates.set_channel(channel)

    # ---- カスタムツール(17_tool_guard.md §3) ----
    def custom_stopped(self) -> dict | None:
        """更新情報で、すべて止められているか。止められていれば理由の表。"""
        return self.pm.guard.custom_stop() if self.pm.guard is not None else None

    def set_custom_tools(self, enabled: bool) -> None:
        """カスタムツールを使えるようにする・使えないようにする。使えないようにしたら、動いているものも止める。"""
        self.state.custom_tools["enabled"] = enabled
        self.state.changed()
        if self.pm.guard is not None:
            self.pm.guard.allow_custom = enabled
            for pid, p in self.plugins().items():
                if not enabled and is_custom(pid) and p["state"] in ("starting", "running"):
                    self.pm.stop(pid)
        self.pm.scan()                               # 「使えません」で止まっていた行を、起動できる状態に戻す
        self.changed.emit()

    def answer_custom(self, q: dict, agreed: bool) -> None:
        """カスタムツールの同意の窓の答え。同意は、その中身のハッシュと一緒に覚える。"""
        if agreed:
            self.state.tool(q["plugin"])["custom_consent"] = q["content"]
            self.state.changed()
            self.pm.guard.consents = self.state.custom_consents()
        self.pm.answer(q["id"], agreed)

    def set_debug(self, value: bool) -> None:
        self.log.debug_enabled = value

    def set_notice_rotate(self, sec: int) -> None:
        self.state.window["notice_rotate_sec"] = sec
        self.state.changed()
        self._apply_rotate()
        self.changed.emit()

    def _apply_rotate(self) -> None:
        """切り替え間隔を反映する。0 は切り替えず、最も重い1件を出し続ける。"""
        sec = self.state.window["notice_rotate_sec"]
        self._rotate.stop()
        self.rotate_index = 0
        if sec:
            self._rotate.start(sec * 1000)
        self.rotated.emit()

    def set_paused(self, pid: str, paused: bool) -> None:
        """画面を止める / 再開する(12_ui_right_pane/webview_memory.md §2)。止めている間は webview を持たない。"""
        if paused == (pid in self.paused):
            return
        if paused:
            self.paused.add(pid)
        else:
            self.paused.discard(pid)
        self.changed.emit()

    def set_activity_blink(self, ms: int) -> None:
        self.state.window["activity_blink_ms"] = ms
        self.state.changed()
        self._apply_live_blink()
        self.changed.emit()

    def _apply_live_blink(self) -> None:
        """活動中の印の点滅間隔を反映する。0 は点滅させず、通常の色で出し続ける。"""
        ms = self.state.window["activity_blink_ms"]
        self._live_blink.stop()
        self.live_on = True
        if ms:
            self._live_blink.start(ms)
        self.live_blink.emit(True)

    def _set_core_op(self, msg: Msg) -> None:
        self.last_core_op = msg
        self._core_op_at = time.monotonic()

    def core_op(self, msg: Msg) -> None:
        self._set_core_op(msg)
        self.changed.emit()

    def redeploy_bundled(self) -> None:
        """動いているものは止めて入れ替え、起動し直す(動いたままでは Windows がフォルダの名前を変えさせない)。"""
        if self._redeploying:
            return
        self._redeploying = True
        self.core_op(Msg.of("ui.redeploying"))

        def work():
            count, failed = 0, []
            skip = self.updates.excluded() if self.updates is not None else set()
            for pid in bundled.bundled_ids():
                if pid in skip:                          # 引き継いだツール・引き継ぐ前のツールと、二重にしない
                    continue
                ended, result = threading.Event(), []
                self.pm.replace_plugin(pid, lambda p=pid: bundled.redeploy(p),
                                       lambda e, r=result, ev=ended: (r.append(e), ev.set()))
                ended.wait()
                if result[0] is None:
                    count += 1
                else:
                    failed.append(pid)
                    self.log.core("ERROR", "process", f"could not redeploy standard plugin '{pid}': {result[0]}")
            self._redeployed.emit(count, failed)
        threading.Thread(target=work, name="redeploy", daemon=True).start()

    def _on_redeployed(self, count: int, failed: list) -> None:
        self._redeploying = False
        self.core_op(Msg.of("ui.redeploy_failed", ids=", ".join(failed)) if failed
                     else Msg.of("ui.redeploy_completed", count=count))

    # =====================================================================
    # ポーリング
    # =====================================================================
    def _on_blink(self) -> None:
        self._blink_on = not self._blink_on
        self.blink.emit(self._blink_on)

    def _on_live_blink(self) -> None:
        self.live_on = not self.live_on
        self.live_blink.emit(self.live_on)

    def _on_rotate(self) -> None:
        self.rotate_index += 1
        self.rotated.emit()

    def _on_poll(self) -> None:
        self.snap = self.pm.snapshot
        now = time.monotonic()
        for pid, p in self.plugins().items():
            h = self._hist.setdefault(pid, deque(maxlen=5))     # 直近1秒の移動平均
            h.append((now, p["counters"][0], p["counters"][1]))
        if self.snap["scan_seq"] != self._seen_scan:
            self._seen_scan = self.snap["scan_seq"]
            self._after_scan()
        for pid in list(self.popped):
            p = self.plugin(pid)
            if p is None or p["state"] in ("idle", "error"):
                self.set_popped(pid, False)          # 停止・エラーでポップアウトを解除する
        self._settle_mutes(now)
        self._apply_tool_requests()
        self._push_tool_settings()
        for q in self.snap["questions"]:
            if q["id"] not in self._asked:
                self._asked.add(q["id"])
                self.question.emit(q)
        self.tick.emit()
        sig = self._make_signature()
        if sig != self._signature:
            self._signature = sig
            self.changed.emit()

    def _settle_mutes(self, now: float) -> None:
        """プラグインが要求どおりに報告したら応答待ちを外す。期限までに報告が無ければ実際の状態の表示へ戻す。"""
        for key, (want, deadline) in list(self.mute_pending.items()):
            pid, kind = key
            p = self.plugin(pid)
            item = next((x for x in (p or {}).get("media", []) if x["kind"] == kind), None)
            if item is None or item["muted"] == want:
                del self.mute_pending[key]
            elif now >= deadline:
                del self.mute_pending[key]
                self.log.core("WARN", "ui", f"plugin '{pid}' did not apply the mute request ({kind})",
                              "ui.mute_not_applied")

    def _after_scan(self) -> None:
        for pid, p in self.plugins().items():
            if p["manifest"].loaded:
                self.state.register_plugin(pid, p["manifest"].autostart_default and not is_custom(pid))
        t = datetime.fromtimestamp(self.snap["last_scan"]).strftime("%H:%M") if self.snap["last_scan"] else "--:--"
        # ツールの追加・更新のあとの再走査では、その結果の知らせを「読み込みました」で消さない
        recent = (self.last_core_op is not None and self.last_core_op.id in ("update.tool_added", "update.tools_done",
                                                                               "update.tool_restored")
                  and time.monotonic() - self._core_op_at < CORE_OP_SEC)
        if not recent and (self._autostart_done or not self.last_core_op):
            # 起動直後の1回目だけは、幅の引き下げ・state.json の初期化の知らせを残す
            self._set_core_op(Msg.of("ui.scan_completed", count=self.snap["scan_count"], time=t))
        if not self._autostart_done:
            self._autostart_done = True
            for pid in self.order():                 # 表示順で起動要求だけを順に出す(§6)
                p = self.plugins()[pid]
                if p["manifest"].loaded and self.state.tool(pid).get("autostart"):
                    self.pm.start(pid)
        if self.selected != "core" and self.selected not in self.plugins():
            self.selected = "core"
        self.expanded &= set(self.plugins())

    def _make_signature(self):
        rows = []
        for pid in self.order():
            p = self.plugins()[pid]
            rows.append((pid, p["state"], self.display_state(p), tuple(self.row_entries(p)), p["ui_url"], p["pid"],
                         bool(p["counters"][2]), p["error_detail"], id(p["manifest"]),
                         tuple(sorted(p["activity"].items())) if p["activity"] else None,
                         tuple(sorted(p["badge"].items())) if p["badge"] else None,
                         tuple((x["kind"], x["muted"], x["label"]) for x in p["media"])))
        lm = self.snap.get("linkmap", {})
        if lm is not self._links_of:                 # 構成が変わらない間は同じオブジェクトが届く
            self._links_of = lm
            self._links_sig = tuple((pid, tuple((r[0].topic, r[0].direction, r[1], tuple(r[2])) for r in v["rows"]))
                                    for pid, v in sorted(lm.items()))
        return (tuple(rows), tuple(self.core_entries()), self._links_sig, self.i18n.current, self.snap["scan_seq"],
                tuple(sorted(self.mute_pending)))


def open_folder(path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.startfile(str(path))
