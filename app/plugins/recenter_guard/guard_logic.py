"""正面リセット補償の判定(doc_v2/standard_plugins/recenter_guard/behaviour.md §2〜§4)。

OpenVR に触れない。姿勢の取得と書き戻しは呼び出し側(main.py)が行い、ここへ渡す。

Raw 座標(SlimeVR が使う絶対座標)は正面リセットで変わらないため、
    M = Raw * Standing^-1   (Standing 原点の Raw 座標上の姿勢)
を記録し続ければ、リセットで M が飛んだときに元の値へ戻せる。
リセットのイベントを伴わない M の変化(OVR Advanced Settings の移動など)はそのまま受け入れる。
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Callable

Pose = list[list[float]]                 # 3x4(回転 3x3 + 平行移動)。OpenVR の HmdMatrix34_t と同じ並び

SETTLE_S = 0.1                           # リセットのイベントから、姿勢に反映されるのを待つ時間
HISTORY_S = 3.0                          # 姿勢の履歴を持つ時間
ECHO_S = 1.0                             # 自分の書き戻しでもリセットのイベントが来る。この時間内の「ずれのない」リセットは反響とみなす
VERIFY_S = 0.3                           # 書き戻してから、反映されたかを確かめるまでの時間
ANGLE_THRESHOLD_DEG = 0.2                # 原点が「変わった」とみなすしきい値
POS_THRESHOLD_M = 0.005


# ---- 姿勢の計算 ----
def mul(a: Pose, b: Pose) -> Pose:
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)]
            + [a[i][3] + sum(a[i][k] * b[k][3] for k in range(3))] for i in range(3)]


def inverse(a: Pose) -> Pose:
    r = [[a[j][i] for j in range(3)] for i in range(3)]
    return [r[i] + [-sum(r[i][k] * a[k][3] for k in range(3))] for i in range(3)]


def yaw_deg(p: Pose) -> float:
    return math.degrees(math.atan2(p[0][2], p[2][2]))


def wrap_deg(d: float) -> float:
    return (d + 180.0) % 360.0 - 180.0


@dataclass(frozen=True)
class PoseDiff:
    angle_deg: float = 0.0               # 回転の差
    yaw_deg: float = 0.0                 # 水平方向の向きの差
    dx: float = 0.0
    dy: float = 0.0                      # 高さの差
    dz: float = 0.0

    @property
    def distance(self) -> float:
        return math.sqrt(self.dx * self.dx + self.dy * self.dy + self.dz * self.dz)

    def significant(self) -> bool:
        return self.angle_deg > ANGLE_THRESHOLD_DEG or self.distance > POS_THRESHOLD_M


def diff(a: Pose, b: Pose) -> PoseDiff:
    rel = mul(inverse(a), b)
    tr = rel[0][0] + rel[1][1] + rel[2][2]
    return PoseDiff(angle_deg=math.degrees(math.acos(max(-1.0, min(1.0, (tr - 1.0) / 2.0)))),
                    yaw_deg=wrap_deg(yaw_deg(b) - yaw_deg(a)),
                    dx=b[0][3] - a[0][3], dy=b[1][3] - a[1][3], dz=b[2][3] - a[2][3])


@dataclass(frozen=True)
class Sample:
    time: float                          # time.monotonic()
    standing: Pose                       # Standing 原点の Raw 座標上の姿勢
    seated: Pose                         # Seated 原点の Raw 座標上の姿勢


@dataclass(frozen=True)
class Event:
    name: str                            # behaviour.md §4 の表
    diff: PoseDiff | None = None


class Guard:
    """1つの SteamVR セッションの間の判定。`tick()` を 10ms 程度ごとに呼ぶ。

    `restore(sample)` は原点を sample の値へ書き戻し、成功したら True を返す(呼び出し側が OpenVR で行う)。"""

    def __init__(self, restore: Callable[[Sample], bool], auto_restore: bool = True) -> None:
        self._restore_fn = restore
        self.auto_restore = auto_restore
        self.detected = 0
        self.restored = 0
        self.hmd = False
        self.last: Event | None = None   # 最後に検出したリセットの結果
        self.last_undone = False
        self._history: deque[Sample] = deque()
        self._current: Sample | None = None
        self._pending: float | None = None
        self._last_commit: float | None = None
        self._pre_reset: Sample | None = None
        self._last_restore: Sample | None = None
        self._verify_at: float | None = None

    @property
    def can_undo(self) -> bool:
        return self._pre_reset is not None

    def reset_signalled(self, now: float) -> None:
        """StandingZeroPoseReset / SeatedZeroPoseReset を受けた。1回のリセットで両方が来るので1回にまとめる。"""
        if self._pending is None:
            self._pending = now

    def tick(self, now: float, sample: Sample | None) -> list[Event]:
        """sample は HMD の姿勢が取れなければ None。"""
        events: list[Event] = []
        self.hmd = sample is not None
        if sample is not None:
            self._current = sample
        cur = self._current

        if self._pending is not None and now - self._pending >= SETTLE_S and cur is not None:
            # イベントより前の履歴を新しい順に見て、リセット後の値と違う最初のもの = リセット直前の値
            before = next((s for s in reversed(self._history) if s.time <= self._pending
                           and (diff(s.standing, cur.standing).significant() or diff(s.seated, cur.seated).significant())),
                          None)
            echo = self._last_commit is not None and self._pending - self._last_commit < ECHO_S
            self._pending = None
            if before is None:
                if not echo:                                   # 自分の書き戻しの反響なら記録しない
                    self.detected += 1
                    events.append(self._set_last(Event("recenter_unchanged")))
            else:
                self.detected += 1
                self._pre_reset = before
                d = diff(before.standing, cur.standing)
                name = ("recenter_kept" if not self.auto_restore
                        else "recenter_restored" if self._restore(before, now) else "recenter_restore_failed")
                events.append(self._set_last(Event(name, d)))
        elif sample is not None and self._pending is None:
            self._history.append(sample)
        while self._history and now - self._history[0].time > HISTORY_S:
            self._history.popleft()

        if self._verify_at is not None and now >= self._verify_at and cur is not None and self._last_restore is not None:
            self._verify_at = None
            d = diff(self._last_restore.standing, cur.standing)
            if d.significant():
                events.append(Event("restore_mismatched", d))
        return events

    def undo(self, now: float) -> Event | None:
        """直前のリセットを取り消す。取り消せるものが無ければ None。"""
        if self._pre_reset is None:
            return None
        if not self._restore(self._pre_reset, now):
            return Event("recenter_undo_failed")
        self.last_undone = True
        return Event("recenter_undone")

    def _set_last(self, ev: Event) -> Event:
        self.last = ev
        self.last_undone = False
        return ev

    def _restore(self, target: Sample, now: float) -> bool:
        if not self._restore_fn(target):
            return False
        self.restored += 1
        self._last_commit = now
        self._last_restore = target
        self._verify_at = now + VERIFY_S
        self._history.clear()                                  # 書き戻す前の(リセット後の)値を履歴に残さない
        return True
