"""VRコントローラーの判定部分(doc_v2/standard_plugins/vr_controller/behaviour.md)。

OpenVR には触らない。SteamVR Input のアクションの値からトピックごとの値を作り、送るべきかどうかを決める。
アクションは `steamvr\\actions.json` に宣言してある(名前は `/actions/main/in/<hand>_<アクション>`)。
"""

from __future__ import annotations

import math

KEEPALIVE_S = 1.0
HANDS = ("left", "right")
ACTION_SET = "/actions/main"

RATIO = ("trigger", "grip")                 # vector1 のアクション。そのまま出す
STICK = "stick"                             # vector2 のアクション。stick_x / stick_y に分けて出す
SIGNED = ("stick_x", "stick_y")
BUTTONS = {                                 # boolean のアクション
    "left": ("stick_click", "x", "y", "menu"),
    "right": ("stick_click", "a", "b"),
}


def names(hand: str) -> list[str]:
    """その手の入力名。トピックの第4セグメントは `<hand>_<name>` になる。"""
    return [*RATIO, *SIGNED, *BUTTONS[hand]]


def topic(hand: str, name: str) -> str:
    kind = "button" if name in BUTTONS[hand] else "axis"
    return f"{kind}.out.controller.{hand}_{name}"


def all_topics() -> list[str]:
    return [topic(h, n) for h in HANDS for n in names(h)]


def action(hand: str, name: str) -> str:
    return f"{ACTION_SET}/in/{hand}_{name}"


def actions(hand: str) -> dict[str, list[str]]:
    """その手のアクション名を型ごとに返す。"""
    return {"vector1": [action(hand, n) for n in RATIO],
            "vector2": [action(hand, STICK)],
            "boolean": [action(hand, n) for n in BUTTONS[hand]]}


def all_actions() -> list[str]:
    return [a for h in HANDS for group in actions(h).values() for a in group]


def _clamp(v: float, lo: float, hi: float) -> float:
    if not math.isfinite(v):
        return 0.0
    return round(max(lo, min(hi, v)), 3)                 # 細かい揺れで毎回送らないよう 0.001 に丸める


def neutral(hand: str) -> dict[str, float | int]:
    return {n: 0 if n in BUTTONS[hand] else 0.0 for n in names(hand)}


def decode(hand: str, analog: dict[str, tuple[bool, float, float]], digital: dict[str, tuple[bool, bool]]) -> dict[str, float | int]:
    """アクションの値から、その手の全入力の値を作る。
    analog はアクション名 -> (有効か, x, y)、digital はアクション名 -> (有効か, 押しているか)。
    有効でない(割り当てが無い・デバイスが無い)アクションと、取れなかったアクションは中立にする。"""
    values = neutral(hand)
    for n in RATIO:
        active, x, _y = analog.get(action(hand, n), (False, 0.0, 0.0))
        if active:
            values[n] = _clamp(x, 0.0, 1.0)
    active, x, y = analog.get(action(hand, STICK), (False, 0.0, 0.0))
    if active:
        values["stick_x"], values["stick_y"] = _clamp(x, -1.0, 1.0), _clamp(y, -1.0, 1.0)
    for n in BUTTONS[hand]:
        active, state = digital.get(action(hand, n), (False, False))
        values[n] = 1 if active and state else 0
    return values


class Sender:
    """トピックごとに、値が変わったら即座に、変わらなくても KEEPALIVE_S ごとに送る。"""

    def __init__(self, keepalive_s: float = KEEPALIVE_S) -> None:
        self.keepalive_s = keepalive_s
        self.sent: dict[str, tuple[float | int, float]] = {}

    def due(self, topic_name: str, value: float | int, now: float) -> bool:
        last = self.sent.get(topic_name)
        if last is not None and last[0] == value and now - last[1] < self.keepalive_s:
            return False
        self.sent[topic_name] = (value, now)
        return True
