"""ミキサー(アナログ)の変換と合成(doc_v2/standard_plugins/mixer/behaviour.md §3)。"""

from __future__ import annotations

import math
import struct

TARGET_PREFIX = "axis.in."
STATE_TOPIC = "state.out.mixer.analog"
POLICIES = ("priority", "latest", "max", "min", "sum", "average")
EPS = 1e-6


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
        conv = s.get("convert") if isinstance(s.get("convert"), dict) else {}
        ramp = conv.get("ramp_ms", s.get("ramp_ms", 0))
        sources.append({
            "topic": str(s.get("topic", "")).strip(),
            "invert": bool(s.get("invert", False)),
            "normalize": bool(s.get("normalize", True)),
            "scale": _f(s.get("scale"), 1.0, -10.0, 10.0),
            "offset": _f(s.get("offset"), 0.0, -1.0, 1.0),
            "deadzone": _f(s.get("deadzone"), 0.02, 0.0, 0.5),
            "idle_timeout_ms": int(_f(s.get("idle_timeout_ms"), 0, 0, 600000)),
            "on_value": _f(s.get("on_value", conv.get("on_value")), 1.0, -1.0, 1.0),
            "off_value": _f(s.get("off_value", conv.get("off_value")), 0.0, -1.0, 1.0),
            "ramp_up_ms": int(_f(s.get("ramp_up_ms", conv.get("ramp_up_ms", ramp)), 0, 0, 5000)),
            "ramp_down_ms": int(_f(s.get("ramp_down_ms", conv.get("ramp_down_ms", ramp)), 0, 0, 5000)),
        })
    policy = raw.get("policy", "priority")
    neutral = raw.get("neutral")
    return {
        "id": str(raw.get("id", "")).strip(),
        "enabled": bool(raw.get("enabled", True)),
        "target": str(raw.get("target", "")).strip(),
        "policy": policy if policy in POLICIES else "priority",
        "neutral": None if neutral is None else _f(neutral, 0.0, -1.0, 1.0),
        "sources": sources,
    }


def encode(value: float) -> bytes:
    return struct.pack("<f", value)


def _range(r, default=(0.0, 1.0)) -> tuple[float, float]:
    if isinstance(r, list) and len(r) == 2:
        try:
            lo, hi = float(r[0]), float(r[1])
            if hi > lo:
                return lo, hi
        except (TypeError, ValueError):
            pass
    return default


class Source:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.topic = cfg["topic"]
        self.is_axis = self.topic.startswith("axis.")
        self.src_range = (0.0, 1.0)
        self.raw: float | None = None        # 受け取った値(button は 0/1)
        self.level = 0.0                     # button の変換後の値(ランプ中は途中の値)
        self.target_level = 0.0
        self.received = False
        self.changed_at = 0.0
        self.peers: int | None = None
        self.ramp_at = 0.0

    def on_value(self, payload: bytes, now: float, out_lo: float, out_hi: float) -> None:
        c = self.cfg
        if self.is_axis:
            if len(payload) != 4:
                return
            v = struct.unpack("<f", payload)[0]
            if math.isnan(v) or math.isinf(v):
                return
        else:
            if len(payload) != 1:
                return
            v = 1.0 if payload[0] else 0.0
            if abs(self.level - self.target_level) <= EPS:
                self.ramp_at = now                   # ランプはここから数える(ランプ中の再送では数え直さない)
            self.target_level = c["on_value"] if v else c["off_value"]
            ramp = c["ramp_up_ms"] if v else c["ramp_down_ms"]
            if not self.received or ramp <= 0:
                self.level = self.target_level
        if self.raw is None or abs(v - self.raw) > EPS or not self.received:
            self.changed_at = now
        self.raw = v
        self.received = True

    def tick(self, now: float, out_lo: float, out_hi: float) -> bool:
        """button のランプを進める。ランプ中なら True。"""
        if self.is_axis or abs(self.level - self.target_level) <= EPS:
            self.ramp_at = now
            return False
        c = self.cfg
        up = self.target_level > self.level
        ms = c["ramp_up_ms"] if (self.raw or 0) else c["ramp_down_ms"]
        dt = now - self.ramp_at
        self.ramp_at = now
        if ms <= 0:
            self.level = self.target_level
            return False
        span = abs(c["on_value"] - c["off_value"]) or (out_hi - out_lo)
        step = span * dt * 1000 / ms
        self.level = min(self.target_level, self.level + step) if up else max(self.target_level, self.level - step)
        return abs(self.level - self.target_level) > EPS

    def value(self, out_lo: float, out_hi: float, neutral: float) -> float | None:
        """invert → scale/offset → デッドゾーンまで適用した、出力側の範囲での値。"""
        if not self.received:
            return None
        c = self.cfg
        if self.is_axis:
            v = self.raw
            if c["normalize"]:
                lo, hi = self.src_range
                v = out_lo + (v - lo) / (hi - lo) * (out_hi - out_lo)
        else:
            v = self.level
        if c["invert"]:
            v = (out_lo + out_hi - v) if c["normalize"] or not self.is_axis else -v
        v = v * c["scale"] + c["offset"] if self.is_axis else v
        if abs(v - neutral) <= c["deadzone"]:
            v = neutral
        return v

    def active(self, now: float) -> bool:
        if not self.received or self.peers == 0:
            return False
        idle = self.cfg["idle_timeout_ms"]
        return idle <= 0 or (now - self.changed_at) * 1000 <= idle or abs(self.level - self.target_level) > EPS


class Channel:
    def __init__(self, cfg: dict, port_info) -> None:
        self.cfg = cfg
        self.sources = [Source(s) for s in cfg["sources"]]
        self.out_range = (0.0, 1.0)
        self.sent = None
        self.sent_at = 0.0
        self.adopted: int | None = None
        self.update_ranges(port_info)

    def update_ranges(self, port_info) -> None:
        self.out_range = _range(port_info(self.cfg["target"], "subscribe").get("range"))
        for s in self.sources:
            if s.is_axis:
                s.src_range = _range(port_info(s.topic, "publish").get("range"))

    def adopt(self, prev: "Channel") -> None:
        old = {s.topic: s for s in prev.sources}
        for s in self.sources:
            o = old.get(s.topic)
            if o is not None:
                s.raw, s.received, s.changed_at, s.peers = o.raw, o.received, o.changed_at, o.peers
                s.level, s.target_level, s.ramp_at = o.level, o.target_level, o.ramp_at
        self.sent, self.sent_at = prev.sent, prev.sent_at

    def set_peers(self, peers: dict) -> None:
        for s in self.sources:
            if s.topic in peers:
                s.peers = peers[s.topic]

    def neutral(self) -> float:
        n = self.cfg["neutral"]
        lo, hi = self.out_range
        if n is None:
            n = 0.0 if lo < 0 < hi else lo
        return max(lo, min(hi, n))

    def on_value(self, index: int, payload: bytes, now: float) -> None:
        self.sources[index].on_value(payload, now, *self.out_range)

    def compute(self, now: float) -> float:
        lo, hi = self.out_range
        neutral = self.neutral()
        policy = self.cfg["policy"]
        vals = []
        for i, s in enumerate(self.sources):
            if s.active(now):
                v = s.value(lo, hi, neutral)
                if v is not None:
                    vals.append((i, s, v))
        self.adopted = None
        result = neutral
        if policy == "priority":
            for i, _s, v in vals:                      # 操作されている(デッドゾーンの外にある)最上位を採用する
                if abs(v - neutral) > EPS:
                    self.adopted, result = i, v
                    break
        elif vals:
            if policy == "latest":
                i, _s, result = max(vals, key=lambda x: x[1].changed_at)
                self.adopted = i
            elif policy == "max":
                i, _s, result = max(vals, key=lambda x: abs(x[2] - neutral))
                self.adopted = i
            elif policy == "min":
                i, _s, result = min(vals, key=lambda x: abs(x[2] - neutral))
                self.adopted = i
            elif policy == "sum":
                result = neutral + sum(v - neutral for _i, _s, v in vals)
            elif policy == "average":
                result = neutral + sum(v - neutral for _i, _s, v in vals) / len(vals)
        return max(lo, min(hi, result))

    @staticmethod
    def differs(a, b) -> bool:
        return abs(a - b) > EPS

    def tick(self, now: float) -> bool:
        busy = False
        for s in self.sources:
            busy |= s.tick(now, *self.out_range)
        return busy

    def live(self, now: float) -> dict:
        lo, hi = self.out_range
        value = self.compute(now)
        neutral = self.neutral()
        return {"id": self.cfg["id"], "target": self.cfg["target"], "value": value, "signed": lo < 0,
                "active_source": self.adopted, "range": [lo, hi],
                "sources": [{"topic": s.topic, "raw": s.raw, "value": s.value(lo, hi, neutral), "signed": lo < 0,
                             "active": s.active(now), "adopted": i == self.adopted, "peers": s.peers}
                            for i, s in enumerate(self.sources)]}
