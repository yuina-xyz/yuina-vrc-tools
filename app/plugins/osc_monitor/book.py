"""アドレスごとの最新値と受信回数(doc_v2/standard_plugins/osc_monitor/behaviour.md §1)。

回/秒・回/分はどちらも「区切りごとに確定した回数」を表示する。
回/秒は整数秒ごと、回/分はプラグインの起動から60秒ごとに区切る。
"""

from __future__ import annotations

import threading
import time

from pythonosc.osc_message import OscMessage, ParseError

MAX_ROWS = 500


class Window:
    """区切り(整数の番号)ごとに回数を数え、直前に確定した区切りの回数を返す。"""

    __slots__ = ("index", "count", "prev_index", "prev_count")

    def __init__(self) -> None:
        self.index, self.count = -1, 0
        self.prev_index, self.prev_count = -2, 0

    def add(self, index: int) -> None:
        if index != self.index:
            self.prev_index, self.prev_count = self.index, self.count
            self.index, self.count = index, 0
        self.count += 1

    def completed(self, index: int) -> int:
        """区切り `index` の直前の区切りの回数。何も届かなかった区切りは 0。"""
        if self.index == index - 1:
            return self.count
        if self.prev_index == index - 1:
            return self.prev_count
        return 0


class Entry:
    __slots__ = ("payload", "sender", "last", "per_sec", "per_min", "decoded_for", "decoded")

    def __init__(self) -> None:
        self.payload = b""
        self.sender = ""
        self.last = 0.0
        self.per_sec = Window()
        self.per_min = Window()
        self.decoded_for = None
        self.decoded = ("", "")


class Book:
    """受信側と送信側で1つずつ持つ。"""

    def __init__(self, clock=time.monotonic) -> None:
        self.clock = clock
        self.started = clock()
        self.rows: dict[str, Entry] = {}
        self.lock = threading.Lock()
        self.total = 0

    def _indexes(self, now: float) -> tuple[int, int]:
        return int(now), int((now - self.started) // 60)

    def add(self, address: str, payload: bytes, sender: str) -> None:
        now = self.clock()
        sec, minute = self._indexes(now)
        with self.lock:
            e = self.rows.get(address)
            if e is None:
                e = self.rows[address] = Entry()
            e.payload, e.sender, e.last = payload, sender, now
            e.per_sec.add(sec)
            e.per_min.add(minute)
            self.total += 1

    def clear(self) -> None:
        with self.lock:
            self.rows.clear()
            self.total = 0

    def snapshot(self, search: str, favourites: set, interval: float) -> tuple[list[dict], int]:
        now = self.clock()
        sec, minute = self._indexes(now)
        with self.lock:
            items = [(a, e) for a, e in self.rows.items() if search in a.lower()]
            count = len(self.rows)
        items.sort(key=lambda x: (x[0] not in favourites, x[0].lower()))
        out = []
        for address, e in items[:MAX_ROWS]:
            if e.decoded_for is not e.payload:
                e.decoded, e.decoded_for = decode(e.payload), e.payload
            out.append({
                "address": address, "type": e.decoded[0], "value": e.decoded[1], "sender": e.sender,
                "per_min": e.per_min.completed(minute) if minute > 0 else None,   # 最初の1分が終わるまでは未確定
                "per_sec": e.per_sec.completed(sec),
                "fresh": now - e.last <= interval, "fav": address in favourites,
            })
        return out, count


def type_name(v) -> str:
    if isinstance(v, bool):
        return "Bool"
    if isinstance(v, int):
        return "Int"
    if isinstance(v, float):
        return "Float"
    if isinstance(v, str):
        return "String"
    if isinstance(v, bytes):
        return "Blob"
    return type(v).__name__


def fmt(v) -> str:
    if isinstance(v, bool):
        return "True" if v else "False"
    if isinstance(v, float):
        return f"{v:.3f}"
    if isinstance(v, bytes):
        return f"<{len(v)} bytes>"
    return str(v)


def decode(payload: bytes) -> tuple[str, str]:
    try:
        params = OscMessage(payload).params
    except (ParseError, IndexError):
        return "?", ""
    return ", ".join(type_name(p) for p in params), ", ".join(fmt(p) for p in params)


def address_of(payload: bytes) -> str:
    end = payload.find(b"\0")
    return (payload[:end] if end > 0 else payload).decode("utf-8", errors="replace")
