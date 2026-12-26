"""XInputエミュレータの判定部分(vgamepad に依存しない。テストから直接使う)。"""

from __future__ import annotations

import math
import struct

AXES = {                      # スロット名 -> unit
    "left_stick_x": "signed", "left_stick_y": "signed",
    "right_stick_x": "signed", "right_stick_y": "signed",
    "left_trigger": "ratio", "right_trigger": "ratio",
}
BUTTONS = ["a", "b", "x", "y", "lb", "rb", "back", "start", "guide", "left_thumb", "right_thumb",
           "dpad_up", "dpad_down", "dpad_left", "dpad_right"]
CONNECT_TOPIC = "button.in.xinput.connect"
MIN_DELAY_S = 10.0
MAX_DELAY_S = 300.0


def decode_axis(payload: bytes, unit: str) -> float | None:
    if len(payload) != 4:
        return None
    v = struct.unpack("<f", payload)[0]
    if math.isnan(v) or math.isinf(v):
        return None
    return max(-1.0 if unit == "signed" else 0.0, min(1.0, v))


def decode_button(payload: bytes) -> bool | None:
    return bool(payload[0]) if len(payload) == 1 else None


class ConnectionHold:
    """仮想パッドを接続しておくべきかを決める。

    - `signal`: `button.in.xinput.connect` で `1` を受け取るたびに接続を延長する。
      最後に `1` を受け取ってから `delay_s` 秒経つまで接続を保つ。`0` を受け取ってもすぐには切断しない。
      送り元は値が変わらなくても1秒ごとに現在値を再送する(キープアライブ)ので、`1` が届き続ける間は切れない。
    - `always`: プラグインが動いている間は常に接続する。
    """

    def __init__(self, mode: str = "signal", delay_s: float = MIN_DELAY_S) -> None:
        self.mode = mode
        self.delay_s = clamp_delay(delay_s)
        self.last_true: float | None = None
        self.level = False

    def on_signal(self, level: bool, now: float) -> None:
        self.level = level
        if level:
            self.last_true = now

    def wanted(self, now: float) -> bool:
        if self.mode == "always":
            return True
        return self.last_true is not None and now - self.last_true < self.delay_s

    def remaining(self, now: float) -> float | None:
        """切断までの残り秒数。信号 `1` を受け取り続けている間・接続不要の間は None。"""
        if self.mode == "always" or self.last_true is None or not self.wanted(now):
            return None
        if self.level and now - self.last_true < 1.5:
            return None
        return self.delay_s - (now - self.last_true)


def clamp_delay(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return MIN_DELAY_S
    return max(MIN_DELAY_S, min(MAX_DELAY_S, v))
