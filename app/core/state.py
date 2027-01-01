"""`state.json`(doc_v2/core/06_state_json.md)。

本体側の管理情報のみを持つ。GUI スレッドから使う前提で、書き込みは 500ms デバウンスする。
"""

from __future__ import annotations

import copy
import json
import os
import threading
from datetime import datetime
from pathlib import Path

from . import DEV

SCHEMA_VERSION = 2
DEBOUNCE_SEC = 0.5
NOTICE_ROTATE_CHOICES = (0, 2, 3, 5, 10)      # 通知の切り替え間隔(秒)。0 は切り替えない
NEWS_READ_MAX = 200                           # 既読の記録の上限。フィードのお知らせ(20件まで)より十分に多い
ACTIVITY_BLINK_CHOICES = (0, 3200, 1600, 800)  # 活動中の印の明暗を切り替える間隔(ms)。0 は点滅させない
# version 1 の点滅間隔(遅い / 標準 / 速い)を、同じ呼び名の新しい間隔へ読み替える
_BLINK_V1_TO_V2 = {1200: 3200, 800: 1600, 500: 800}


def initial_state() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "tools": {},
        "tools_order": [],
        "window": {"size_preset": "M", "theme": "dark", "language": "auto", "notice_rotate_sec": 3,
                   "activity_blink_ms": 1600},
        "update": {"channel": "dev" if DEV else "stable"},
        "custom_tools": {"enabled": False},
        "news": {"read": None},                   # None は、新しく入れてからまだお知らせを受け取っていない
    }


def _migrate(data: dict) -> dict:
    version = data.get("schema_version", 0)
    if version == 0:
        # version 0: schema_version を持たない最初期の形。欠けたキーを補うだけで読める
        data["schema_version"] = version = 1
    if version == 1:
        # version 2: 活動表示の点滅を遅くした。選んでいた「遅い / 標準 / 速い」を保つ
        window = data.get("window")
        if isinstance(window, dict):
            ms = window.get("activity_blink_ms")
            if not isinstance(ms, bool) and ms in _BLINK_V1_TO_V2:
                window["activity_blink_ms"] = _BLINK_V1_TO_V2[ms]
        data["schema_version"] = 2
    return data


def _normalise(data: dict) -> dict:
    base = initial_state()
    window = data.get("window") if isinstance(data.get("window"), dict) else {}
    out = {
        "schema_version": SCHEMA_VERSION,
        "tools": data.get("tools") if isinstance(data.get("tools"), dict) else {},
        "tools_order": [x for x in data.get("tools_order", []) if isinstance(x, str)],
        # 知っているキーだけを採る。設定から外した項目が古いファイルに残り続けないようにする
        "window": {**base["window"], **{k: v for k, v in window.items() if k in base["window"]}},
    }
    if out["window"]["size_preset"] not in ("S", "M", "L"):
        out["window"]["size_preset"] = "M"
    if out["window"]["theme"] not in ("light", "dark"):
        out["window"]["theme"] = "dark"
    if (out["window"]["notice_rotate_sec"] not in NOTICE_ROTATE_CHOICES
            or isinstance(out["window"]["notice_rotate_sec"], bool)):
        out["window"]["notice_rotate_sec"] = base["window"]["notice_rotate_sec"]
    if (out["window"]["activity_blink_ms"] not in ACTIVITY_BLINK_CHOICES
            or isinstance(out["window"]["activity_blink_ms"], bool)):
        out["window"]["activity_blink_ms"] = base["window"]["activity_blink_ms"]
    update = data.get("update") if isinstance(data.get("update"), dict) else {}
    if not DEV and update.get("channel") in ("stable", "preview"):      # 開発用のアプリは、いつも開発者版を受け取る
        out["update"] = {"channel": update["channel"]}
    else:
        out["update"] = base["update"]
    custom = data.get("custom_tools")
    out["custom_tools"] = {"enabled": isinstance(custom, dict) and custom.get("enabled") is True}
    # この項目ができる前からの利用者は、すべて未読から始める(重要なお知らせを見落とさせない)
    read = data["news"].get("read", []) if isinstance(data.get("news"), dict) else []
    out["news"] = {"read": read if read is None else
                   [x for x in read if isinstance(x, str)] if isinstance(read, list) else []}
    return out


class StateStore:
    def __init__(self, path: Path, log=None) -> None:
        self.path = path
        self.log = log
        self.data = initial_state()
        self.reset_notice = False       # 破損して初期化した(app.state_corrupt を出す)
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()

    # ---- 読み込み ----
    def load(self) -> None:
        if not self.path.exists():
            self.data = initial_state()
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("root is not an object")
        except (OSError, ValueError) as e:
            self._quarantine(f"parse failed: {e}")
            return
        version = raw.get("schema_version", 0)
        if isinstance(version, int) and version > SCHEMA_VERSION and self._restore_backup(version):
            return
        if not isinstance(version, int) or version > SCHEMA_VERSION:
            self._quarantine(f"schema_version {version!r} is newer than supported {SCHEMA_VERSION}")
            return
        self.data = _normalise(_migrate(raw))

    def _restore_backup(self, version: int) -> bool:
        """前の版へ戻したとき、読める中で最も新しい控えを使う(16_updater.md §6.2)。元のファイルは退避する。"""
        from . import paths
        for folder in paths.backups():
            try:
                raw = json.loads((folder / self.path.name).read_text(encoding="utf-8"))
                old = raw.get("schema_version", 0)
                if not isinstance(old, int) or old > SCHEMA_VERSION:
                    continue
                data = _normalise(_migrate(raw))
            except (OSError, ValueError, AttributeError, TypeError):
                continue
            self._move_aside()
            self.data = data
            self.save_now()
            if self.log:
                self.log.core("WARN", "state", f"schema_version {version} is newer than supported {SCHEMA_VERSION}; "
                                               f"restored the backup {folder.name}")
            return True
        return False

    def _move_aside(self) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        try:
            os.replace(self.path, backup)
        except OSError:
            pass
        return backup

    def _quarantine(self, reason: str) -> None:
        backup = self._move_aside()
        if self.log:
            self.log.core("WARN", "state", f"{reason}; moved to {backup.name}", "app.state_corrupt")
        self.data = initial_state()
        self.data["news"]["read"] = []              # 新しく入れた人ではないので、未読から始める
        self.reset_notice = True
        self.save_now()

    # ---- 参照・更新 ----
    @property
    def window(self) -> dict:
        return self.data["window"]

    @property
    def update(self) -> dict:
        return self.data["update"]

    @property
    def custom_tools(self) -> dict:
        return self.data["custom_tools"]

    @property
    def news_read(self) -> list[str] | None:
        """既読にしたお知らせの id。None は、まだお知らせを受け取ったことが無い(13_ui_core_panel/other_tabs.md §5.1)。"""
        return self.data["news"]["read"]

    def mark_news_read(self, ids: list[str]) -> None:
        old = self.news_read or []
        self.data["news"]["read"] = (old + [x for x in ids if x not in old])[-NEWS_READ_MAX:]
        self.changed()

    def mark_news_unread(self, nid: str) -> None:
        """もう一度知らせる。お知らせに書かれたことが、この PC で実際に起きたとき。"""
        if nid in (self.news_read or []):
            self.data["news"]["read"] = [x for x in self.news_read if x != nid]
            self.changed()

    def custom_consents(self) -> dict[str, str]:
        """同意したカスタムツールの {id: そのときの中身のハッシュ}(17_tool_guard.md §3)。"""
        return {pid: t["custom_consent"] for pid, t in self.data["tools"].items()
                if isinstance(t, dict) and isinstance(t.get("custom_consent"), str)}

    def tool(self, pid: str) -> dict:
        return self.data["tools"].setdefault(pid, {})

    def register_plugin(self, pid: str, autostart_default: bool) -> None:
        """初めて検出したプラグインだけ autostart_default を書き込む(§3)。"""
        tools = self.data["tools"]
        if pid not in tools or "autostart" not in tools[pid]:
            tools.setdefault(pid, {})["autostart"] = bool(autostart_default)
            self.changed()
        if pid not in self.data["tools_order"]:
            self.data["tools_order"].append(pid)
            self.changed()

    def ordered_ids(self, known: list[str]) -> list[str]:
        order = [pid for pid in self.data["tools_order"] if pid in known]
        return order + [pid for pid in known if pid not in order]

    def take_over(self, sources: list[str], new: list[str], known: set[str]) -> dict:
        """引き継いだツールに、元のツールの自動起動・一覧に表示・並び順を渡す(16_updater.md §4.5)。known は前から入っていたもの。

        戻り値を undo_take_over へ渡せば、元に戻せる。
        """
        before = copy.deepcopy({"tools": self.data["tools"], "tools_order": self.data["tools_order"]})
        tools, order = self.data["tools"], self.data["tools_order"]
        rows = [tools[s] for s in sources if isinstance(tools.get(s), dict)]
        for pid in new:
            entry = tools.setdefault(pid, {})
            mine = [entry] if pid in known else []
            entry["autostart"] = any(r.get("autostart") is True for r in rows + mine)
            entry["hidden"] = bool(rows) and all(r.get("hidden") is True for r in rows + mine)
        placed = [p for p in new if p not in known]
        at = min((order.index(s) for s in sources if s in order), default=len(order))
        rest = [p for p in order[:at] if p not in placed]
        self.data["tools_order"] = rest + placed + [p for p in order[at:] if p not in placed]
        self.save_now()
        return before

    def undo_take_over(self, before: dict) -> None:
        self.data.update(before)
        self.save_now()

    def swap(self, a: str, b: str, known: list[str]) -> None:
        """2つのツールの位置を入れ替える。並べ替えは隠したツールも含めて隣と入れ替える
        ので(11_ui_left_pane/list.md §1)、ここで飛ばす処理は行わない。"""
        order = self.ordered_ids(known)
        if a not in order or b not in order:
            return
        i, j = order.index(a), order.index(b)
        order[i], order[j] = order[j], order[i]
        hidden = [x for x in self.data["tools_order"] if x not in known]
        self.data["tools_order"] = order + hidden
        self.changed()

    # ---- 保存 ----
    def changed(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
            self._timer = threading.Timer(DEBOUNCE_SEC, self.save_now)
            self._timer.daemon = True
            self._timer.start()

    def save_now(self) -> bool:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            data = copy.deepcopy(self.data)
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError as e:
            if self.log:
                self.log.core("ERROR", "state", f"save failed: {e}", "app.state_save_failed")
            return False
