"""ミキサー(デジタル)の変換と合成(doc_v2/standard_plugins/mixer/behaviour.md §4)。"""

from __future__ import annotations

import math
import struct

TARGET_PREFIX = "button.in."
STATE_TOPIC = "state.out.mixer.digital"
POLICIES = ("or", "and", "priority", "latest")
H_MIN, H_MAX = 0.05, 0.20
DEBOUNCE_MAX_MS = 500


def _f(v, default: float, lo: float | None = None, hi: float | None = None) -> float:
    try:
        x = float(v)
        if math.isnan(x) or math.isinf(x):
            raise ValueError
    except (TypeError, ValueError):
        x = default
    if lo is not None:
        x = max(lo, x)
    if hi is not None:
        x = min(hi, x)
    return x


def normalize_channel(raw: dict) -> dict:
    sources = []
    for s in raw.get("sources", []) or []:
        if not isinstance(s, dict):
            continue
        th = s.get("threshold") if isinstance(s.get("threshold"), dict) else {}
        sources.append({
            "topic": str(s.get("topic", "")).strip(),
            "invert": bool(s.get("invert", th.get("invert", False))),
            "point": _f(s.get("point", th.get("point")), 0.5, -1.0, 1.0),
            "hysteresis": _f(s.get("hysteresis", th.get("hysteresis")), 0.10, H_MIN, H_MAX),
            "debounce_ms": int(_f(s.get("debounce_ms"), 30, 0, DEBOUNCE_MAX_MS)),
            "idle_timeout_ms": int(_f(s.get("idle_timeout_ms"), 0, 0, 600000)),
        })
    policy = raw.get("policy", "or")
    return {
        "id": str(raw.get("id", "")).strip(),
        "enabled": bool(raw.get("enabled", True)),
        "target": str(raw.get("target", "")).strip(),
        "policy": policy if policy in POLICIES else "or",
        "sources": sources,
    }


def encode(value: bool) -> bytes:
    return b"\x01" if value else b"\x00"


def thresholds(point: float, hysteresis: float, lo: float, hi: float) -> tuple[float, float, float]:
    """動作点を [lo + h/2, hi - h/2] へ収め、(point, on_at, off_at) を返す。"""
    h = max(H_MIN, min(H_MAX, hysteresis))
    p = max(lo + h / 2, min(hi - h / 2, point))
    return p, p + h / 2, p - h / 2


class Source:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.topic = cfg["topic"]
        self.is_axis = self.topic.startswith("axis.")
        self.range = (0.0, 1.0)
        self.raw: float | None = None      # axis の生値 / button の 0・1
        self.input = False                 # 動作点判定の結果 / button の値(チャタリング防止の前・反転前)
        self.state = False                 # チャタリング防止を通した状態(反転前)
        self.hold_until = 0.0              # この時刻までは state を変えない
        self.received = False
        self.changed_at = 0.0
        self.peers: int | None = None      # None = link_status がまだ届いていない

    @property
    def out(self) -> bool:
        return self.state != self.cfg["invert"]

    def on_value(self, payload: bytes, now: float) -> None:
        if self.is_axis:
            if len(payload) != 4:
                return
            v = struct.unpack("<f", payload)[0]
            if math.isnan(v) or math.isinf(v):
                return
            self.raw = v
            _p, on_at, off_at = thresholds(self.cfg["point"], self.cfg["hysteresis"], *self.range)
            if v > on_at:
                self.input = True
            elif v < off_at:
                self.input = False
        else:
            if len(payload) != 1:
                return
            self.input = payload[0] != 0
            self.raw = 1.0 if self.input else 0.0
        if not self.received:                  # 最初の値はそのまま採る(変化ではないので無効時間を始めない)
            self.state = self.input
            self.changed_at = now
        self.received = True
        self.settle(now)

    def settle(self, now: float) -> None:
        """入力の変化を state へ移す。移した直後の debounce_ms の間は次の変化を移さず、
        明けた時点で入力が違っていれば追従する(チャタリング防止)。"""
        if self.input == self.state or now < self.hold_until:
            return
        self.state = self.input
        self.changed_at = now
        self.hold_until = now + self.cfg["debounce_ms"] / 1000

    @property
    def pending(self) -> bool:
        """無効時間が明けるのを待っている変化がある。"""
        return self.received and self.input != self.state

    def active(self, now: float) -> bool:
        if not self.received or self.peers == 0:
            return False
        idle = self.cfg["idle_timeout_ms"]
        return idle <= 0 or (now - self.changed_at) * 1000 <= idle


class Channel:
    def __init__(self, cfg: dict, port_info) -> None:
        self.cfg = cfg
        self.sources = [Source(s) for s in cfg["sources"]]
        self.sent = None
        self.sent_at = 0.0
        self.update_ranges(port_info)

    def update_ranges(self, port_info) -> None:
        for s in self.sources:
            r = port_info(s.topic, "publish").get("range")
            if s.is_axis and isinstance(r, list) and len(r) == 2 and r[1] > r[0]:
                s.range = (float(r[0]), float(r[1]))

    def adopt(self, prev: "Channel") -> None:
        old = {s.topic: s for s in prev.sources}
        for s in self.sources:
            o = old.get(s.topic)
            if o is not None:
                s.raw, s.input, s.state, s.received, s.changed_at, s.peers = o.raw, o.input, o.state, o.received, o.changed_at, o.peers
                s.hold_until = o.hold_until
        self.sent, self.sent_at = prev.sent, prev.sent_at

    def set_peers(self, peers: dict) -> None:
        for s in self.sources:
            if s.topic in peers:
                s.peers = peers[s.topic]

    def on_value(self, index: int, payload: bytes, now: float) -> None:
        self.sources[index].on_value(payload, now)

    def neutral(self) -> bool:
        return False

    def compute(self, now: float) -> bool:
        policy = self.cfg["policy"]
        act = [s for s in self.sources if s.active(now)]
        if policy == "or":
            return any(s.out for s in act)
        if policy == "and":                       # 外れた結線元はOFF扱いなので、全員がアクティブでONのときだけON
            return bool(self.sources) and len(act) == len(self.sources) and all(s.out for s in act)
        if policy == "priority":
            return act[0].out if act else False
        if policy == "latest":
            return max(act, key=lambda s: s.changed_at).out if act else False
        return False

    @staticmethod
    def differs(a, b) -> bool:
        return a != b

    def tick(self, now: float) -> bool:
        """チャタリング防止の無効時間が明けた変化を移す。待っている変化があれば True(細かく回してもらう)。"""
        busy = False
        for s in self.sources:
            s.settle(now)
            busy |= s.pending
        return busy

    def live(self, now: float) -> dict:
        value = self.compute(now)
        out = []
        for s in self.sources:
            p, on_at, off_at = thresholds(s.cfg["point"], s.cfg["hysteresis"], *s.range)
            out.append({"topic": s.topic, "raw": s.raw, "state": int(s.out), "active": s.active(now),
                        "peers": s.peers, "range": list(s.range), "point": p, "on_at": on_at, "off_at": off_at})
        return {"id": self.cfg["id"], "target": self.cfg["target"], "value": int(value), "sources": out}
