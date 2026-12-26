"""ミキサー1種類(アナログ / デジタル)分のチャンネル群(doc_v2/standard_plugins/mixer/behaviour.md §1)。

合成の中身は analog_logic.py / digital_logic.py が持つ。ここは次を受け持つ。
- 設定ファイルの読み書きと検証
- 受信時の即時計算と publish、キープアライブ・ランプ・無操作タイムアウトの定期処理
本体との接続(ports・catalog・link_status)と webview は main.py が2つのエンジンをまとめて扱う。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

KEEPALIVE_S = 1.0


class Engine:
    def __init__(self, kind: str, logic, path: Path, launcher, cat, port_info) -> None:
        self.kind = kind
        self.logic = logic
        self.path = path
        self.launcher = launcher
        self.cat = cat
        self.port_info = port_info
        self.lock = threading.Lock()
        self.channels: list = []
        self.by_topic: dict[str, list] = {}
        self.peers: dict[str, int] = {}
        self.config = {"schema_version": 1, "channels": []}

    # ---- 設定 ----
    def load(self, fallback: Path | None = None) -> None:
        raw, source = [], None
        for p in (self.path, fallback):
            if p is None or not p.exists():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                raw, source = (data.get("channels", []) if isinstance(data, dict) else []), p
                break
            except (OSError, ValueError):
                continue
        channels = [self.logic.normalize_channel(c) for c in raw if isinstance(c, dict)]
        ensure_ids(channels)
        if source is not None and source != self.path:           # 取り込んだ設定は自分の設定ファイルへ書いておく
            self.path.write_text(json.dumps({"schema_version": 1, "channels": channels}, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        self._apply(channels)

    def _apply(self, channels: list[dict]) -> None:
        with self.lock:
            old = {c.cfg["id"]: c for c in self.channels}
            self.config = {"schema_version": 1, "channels": channels}
            self.channels = [self.logic.Channel(cfg, self.port_info) for cfg in channels if cfg["enabled"]]
            for ch in self.channels:                    # 同じ結線元の直前の値を引き継ぐ(保存のたびに出力が途切れないように)
                prev = old.get(ch.cfg["id"])
                if prev is not None:
                    ch.adopt(prev)
                ch.set_peers(self.peers)
            self.by_topic = {}
            for ch in self.channels:
                for i, src in enumerate(ch.sources):
                    self.by_topic.setdefault(src.topic, []).append((ch, i))

    def validate(self, channels: list[dict]) -> str:
        targets = set()
        for c in channels:
            if not c["target"].startswith(self.logic.TARGET_PREFIX) or c["target"].endswith("*"):
                return self.cat.t("error.target_required")
            if c["enabled"] and c["target"] in targets:
                return self.cat.t("error.target_duplicate", target=c["target"])
            if c["enabled"]:
                targets.add(c["target"])
            for s in c["sources"]:
                if not (s["topic"].startswith("axis.out.") or s["topic"].startswith("button.out.")) or s["topic"].endswith("*"):
                    return self.cat.t("error.source_invalid", target=c["target"])
        return ""

    def save(self, channels: list[dict]) -> str:
        channels = [self.logic.normalize_channel(c) for c in channels if isinstance(c, dict)]
        ensure_ids(channels)
        err = self.validate(channels)
        if err:
            return err
        self.path.write_text(json.dumps({"schema_version": 1, "channels": channels}, ensure_ascii=False, indent=2),
                             encoding="utf-8")
        self._apply(channels)
        return ""

    # ---- 本体との連携 ----
    def ports(self) -> tuple[set, set]:
        with self.lock:
            return {c.cfg["target"] for c in self.channels}, set(self.by_topic)

    def update_ranges(self) -> None:
        with self.lock:
            for ch in self.channels:
                ch.update_ranges(self.port_info)

    def set_peers(self, peers: dict, now: float) -> None:
        """publisher が居なくなった結線元は、その時点で外す(ソース消失。無効化できない)。"""
        self.peers = peers
        with self.lock:
            for ch in self.channels:
                ch.set_peers(peers)
                self._publish(ch, now, force=False)

    def on_link(self, topic: str, payload: bytes, now: float) -> None:
        targets = self.by_topic.get(topic)
        if not targets:
            return
        with self.lock:
            for ch, i in targets:
                ch.on_value(i, payload, now)
                self._publish(ch, now, force=False)

    def _publish(self, ch, now: float, force: bool) -> None:
        value = ch.compute(now)
        if force or ch.sent is None or ch.differs(value, ch.sent):
            self.launcher.publish(ch.cfg["target"], self.logic.encode(value))
            ch.sent, ch.sent_at = value, now

    def tick(self, now: float) -> bool:
        """ランプ・チャタリング防止・無操作タイムアウト・キープアライブ。ランプ中・無効時間の明け待ちなら True。"""
        busy = False
        with self.lock:
            for ch in self.channels:
                busy |= ch.tick(now)
                self._publish(ch, now, force=now - ch.sent_at >= KEEPALIVE_S)
        return busy

    def live(self, now: float) -> list[dict]:
        with self.lock:
            return [ch.live(now) for ch in self.channels]

    def publish_state(self, now: float) -> None:
        self.launcher.publish(self.logic.STATE_TOPIC, json.dumps({"channels": self.live(now)}).encode("utf-8"))

    def neutral_all(self) -> None:
        with self.lock:
            for ch in self.channels:
                self.launcher.publish(ch.cfg["target"], self.logic.encode(ch.neutral()))


def ensure_ids(channels: list[dict]) -> None:
    """ID は内部の識別用(画面には出さない)。空・重複していれば振り直す。"""
    used: set[str] = set()
    for c in channels:
        if not c["id"] or c["id"] in used:
            n = 1
            while f"ch{n}" in used or any(x["id"] == f"ch{n}" for x in channels):
                n += 1
            c["id"] = f"ch{n}"
        used.add(c["id"])
