"""配信の停止タイマー(behaviour.md §2.2)。

配信を始めると残り1時間から数え、0になったら配信を止める。延長は1回30分で、
**残り時間が3時間を超える延長は断る**(配信を始めてからの合計には上限を置かない)。
時刻は `time.monotonic()` の値を呼び出し側から受け取る(試験で時刻を進められるように)。
"""

START_S = 3600.0                         # 配信を始めたときの残り時間
EXTEND_S = 1800.0                        # 延長1回ぶん
MAX_S = 3 * 3600.0                       # 残り時間の上限


class StopTimer:
    def __init__(self) -> None:
        self.deadline = 0.0                     # 止める時刻。0 なら数えていない

    def start(self, now: float) -> None:
        self.deadline = now + START_S

    def clear(self) -> None:
        self.deadline = 0.0

    def running(self) -> bool:
        return self.deadline > 0.0

    def remaining(self, now: float) -> float:
        return max(0.0, self.deadline - now) if self.deadline else 0.0

    def extend(self, now: float) -> str:
        """30分延ばす。断ったときは理由を返す(`not_streaming` / `timer_max`)。"""
        if not self.deadline:
            return "not_streaming"
        if self.remaining(now) + EXTEND_S > MAX_S:
            return "timer_max"
        self.deadline += EXTEND_S
        return ""

    def expired(self, now: float) -> bool:
        return bool(self.deadline) and now >= self.deadline

    def info(self, now: float) -> dict:
        """画面に渡す値。残りは切り上げた秒で返す(画面は分までしか出さない)。"""
        remaining = self.remaining(now)
        return {"running": self.running(), "remaining_s": int(-(-remaining // 1)),
                "extend_s": int(EXTEND_S), "max_s": int(MAX_S)}
