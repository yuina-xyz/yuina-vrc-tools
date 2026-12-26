"""バッテリー残量の低下の検出(doc_v2/standard_plugins/hmd_battery/behaviour.md §2)。

充電中かどうかの報告は不安定なので使わない。残量の増加を充電とみなす。
"""

from __future__ import annotations

import math


class NoValueWatch:
    """SteamVR に接続しているのに残量が取れない状態が grace_s 続いたか(左ペインの警告)。

    接続した直後は残量が一時的に取れないことがあるので、すぐには警告にしない。未接続(stop)の間は警告にしない。
    """

    def __init__(self, grace_s: float = 60.0) -> None:
        self.grace_s = grace_s
        self.since: float | None = None        # 残量が取れなくなった時刻(接続中だけ)

    def start(self, now: float) -> None:
        self.since = now

    def stop(self) -> None:
        self.since = None

    def update(self, has_value: bool, now: float) -> None:
        if has_value:
            self.since = now
        elif self.since is None:
            self.since = now

    def warn(self, now: float) -> bool:
        return self.since is not None and now - self.since >= self.grace_s


class DropDetector:
    """残量(%)を受け取り、通知すべき出来事を返す。

    - drop: `step_pct` の区切りを下回ったとき、前の区切りを下回ってから `window_min` 分以内なら通知する。
      区切りを初めて下回ったときは起点にするだけで通知しない。
    - threshold: `thresholds` のどれかを下回ったとき、下がる速さに関係なく1回だけ通知する。
    - 残量が最低値から `rise_pct` 以上増えたら充電とみなし、起点を捨てて数え直す。
    """

    def __init__(self, step_pct: float = 5, window_min: float = 10, rise_pct: float = 2,
                 thresholds: tuple = (30, 20, 10), drop_enabled: bool = True) -> None:
        self.drop_enabled = drop_enabled                     # False でも目盛りは数え続ける(画面の表示に使う)
        self.step_pct = step_pct
        self.window_min = window_min
        self.rise_pct = rise_pct
        self.thresholds = tuple(sorted(thresholds, reverse=True))
        self.low: float | None = None          # 起点を作ってからの最低値
        self.bucket: int | None = None         # 最低値が属する区切り(floor(low / step))
        self.crossed_at: float | None = None   # 直前に区切りを下回った時刻
        self.fired: set = set()                # 通知済みのしきい値

    def next_boundary(self) -> float | None:
        """次に下回ると「速さ」の判定をする目盛り。"""
        return self.bucket * self.step_pct if self.bucket is not None else None

    def pending_thresholds(self) -> list:
        """まだ通知していない残量のしきい値(高い順)。"""
        return [t for t in self.thresholds if t not in self.fired]

    def _bucket(self, pct: float) -> int:
        return math.floor(pct / self.step_pct + 1e-9)

    def update(self, pct: float, now: float) -> list[dict]:
        if self.low is None:
            self.low, self.bucket = pct, self._bucket(pct)
            return self._thresholds(pct)
        if pct >= self.low + self.rise_pct:
            self.low, self.bucket, self.crossed_at = pct, self._bucket(pct), None
            self.fired = {t for t in self.fired if pct < t}      # 上回ったしきい値はまた通知できるようにする
            return [{"kind": "charging", "pct": pct}]
        events = []
        self.low = min(self.low, pct)
        bucket = self._bucket(self.low)
        if bucket < self.bucket:
            boundary = (bucket + 1) * self.step_pct
            if self.crossed_at is not None:
                # 目盛りを下回るたびに、1つ前の目盛りからの時間で毎回判定する(1回知らせた後も同じ基準で続ける)
                minutes = round((now - self.crossed_at) / 60, 1)
                if self.drop_enabled and now - self.crossed_at <= self.window_min * 60:
                    events.append({"kind": "drop", "pct": pct, "boundary": boundary, "minutes": minutes})
            self.crossed_at, self.bucket = now, bucket
        return events + self._thresholds(pct)

    def _thresholds(self, pct: float) -> list[dict]:
        below = [t for t in self.thresholds if pct < t and t not in self.fired]
        if not below:
            return []
        self.fired.update(below)
        return [{"kind": "threshold", "pct": pct, "threshold": min(below)}]   # 一度に複数下回ったら低い方だけ
