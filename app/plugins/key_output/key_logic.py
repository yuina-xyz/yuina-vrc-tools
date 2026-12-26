"""キースロットの判定(doc_v2/standard_plugins/key_output/behaviour.md・§6)。

OS への送信は行わない。「今そのキーが押されているべきか」だけを決める。
"""

from __future__ import annotations

import re

MODES = ("follow", "pulse", "toggle")
WHEN_INACTIVE = ("skip", "activate", "always")
NO_UPDATE_RELEASE_S = 10.0
_SLOT = re.compile(r"^[a-z0-9_]{1,64}$")


def clamp_int(value, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(value)))
    except (TypeError, ValueError):
        return default


def slot_name_for(key: str, taken: set) -> str:
    """キー名からスロット名を作る(`CTRL+SHIFT+A` -> `ctrl_shift_a`)。重複したら `_2` から番号を足す。"""
    base = re.sub(r"[^a-z0-9_]", "_", key.lower().replace("+", "_"))[:60] or "key"
    name, n = base, 2
    while name in taken:
        name, n = f"{base}_{n}", n + 1
    return name


def normalize_slots(slots, valid_key) -> list[dict]:
    """画面から届いたスロット一覧を検証する。不正な行は捨て、スロット名の重複は後の行を捨てる。"""
    out, taken = [], set()
    for s in slots if isinstance(slots, list) else []:
        key = str(s.get("key", "")).upper() if isinstance(s, dict) else ""
        if not valid_key(key):
            continue
        slot = str(s.get("slot") or "")
        if not _SLOT.match(slot):
            slot = slot_name_for(key, taken)
        if slot in taken:
            continue
        taken.add(slot)
        mode = s.get("mode") if s.get("mode") in MODES else "follow"
        out.append({"slot": slot, "key": key, "label": str(s.get("label") or key)[:64], "mode": mode,
                    "pulse_ms": clamp_int(s.get("pulse_ms"), 10, 5000, 50),
                    "repeat_ms": clamp_int(s.get("repeat_ms"), 0, 5000, 0)})
    return out


class Slot:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.level = False            # 最後に受け取った値
        self.last_rx: float | None = None
        self.toggled = False
        self.edge = False             # pulse: まだ処理していない立ち上がり
        self.pulse_until = 0.0
        self.next_repeat: float | None = None

    @property
    def mode(self) -> str:
        return self.cfg["mode"]

    def on_level(self, level: bool, now: float) -> None:
        rising = level and not self.level
        self.level, self.last_rx = level, now
        if not rising:
            if not level:
                self.next_repeat = None
            return
        if self.mode == "pulse":
            self.edge = True
        elif self.mode == "toggle":
            self.toggled = not self.toggled

    def release(self) -> None:
        """送り元が居なくなった・無通信・「すべてのキーを離す」。"""
        self.level = self.toggled = self.edge = False
        self.pulse_until = 0.0
        self.next_repeat = None

    def check_timeout(self, now: float) -> bool:
        """`1` を受け取ってから10秒更新が無ければ離す。離したら True。"""
        if self.level and self.last_rx is not None and now - self.last_rx >= NO_UPDATE_RELEASE_S:
            self.release()
            return True
        return False

    def needs_target(self, now: float) -> bool:
        """キーを押すために送り先ウィンドウが前面である必要があるか。"""
        if self.mode == "follow":
            return self.level
        if self.mode == "toggle":
            return self.toggled
        return self.edge or (self.next_repeat is not None and now >= self.next_repeat and now >= self.pulse_until)

    def pressed(self, now: float, target_ok: bool) -> bool:
        """今そのキーを押しているべきか。"""
        if self.mode == "follow":
            return self.level and target_ok
        if self.mode == "toggle":
            return self.toggled and target_ok
        if now >= self.pulse_until and self.needs_target(now):
            self.edge = False
            if target_ok:                                   # 前面でなければその立ち上がりは送らない
                self.pulse_until = now + self.cfg["pulse_ms"] / 1000
                repeat = self.cfg["repeat_ms"]
                self.next_repeat = now + repeat / 1000 if repeat and self.level else None
            else:
                self.next_repeat = None
        return now < self.pulse_until
