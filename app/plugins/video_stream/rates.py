"""動作状況の10秒平均(doc_v2/standard_plugins/video_stream/ui_status.md §4)。

積み上がる値(枚数・送出量・出力時刻)を10秒ずつ区切り、区切りの間に増えた分と長さを覚える。
**10秒たつまでは何も出さず、出したら次の区切りまで変えない。**
数える相手が作り直されたら覚えた値は捨てる(作り直された相手は0から数えている)。
相手が内側で数え直した(値が減った)ときは、区切りだけを始め直し、前の区切りの結果は残す。

画面のカウンターのリセット(`counters.py`)とは関係なく、相手が数えた値そのものを使う。
標準ライブラリだけで動かす(テストが実装を直接読み込む)。
"""

from __future__ import annotations

WINDOW_S = 10.0


def _same(a: tuple, b: tuple) -> bool:
    return len(a) == len(b) and all(x is y or x == y for x, y in zip(a, b, strict=True))


class Rates:
    """区分ごとに「相手」「区切りの始まり(時刻と値)」「前の区切りの結果」を覚える。"""

    def __init__(self, window_s: float = WINDOW_S) -> None:
        self.window_s = window_s
        self._open: dict = {}                     # 区分 -> (相手, 始めた時刻, {キー: 始めたときの値})
        self._done: dict = {}                     # 区分 -> {"span_s": 長さ, キー: 増えた分}

    def sample(self, section: str, owner: tuple, at: float, values: dict) -> None:
        """いまの値を渡す。区切りの長さに届いていたら結果を作り、次の区切りを始める。"""
        values = {k: v for k, v in values.items() if isinstance(v, (int, float))}
        opened = self._open.get(section)
        if opened is None or not _same(opened[0], tuple(owner)):
            self._open[section] = (tuple(owner), at, values)
            self._done.pop(section, None)
            return
        _owner, since, base = opened
        if any(k in values and values[k] < v for k, v in base.items()):
            self._open[section] = (tuple(owner), at, values)
            return
        span = at - since
        if span < self.window_s:
            return
        done = {k: values[k] - v for k, v in base.items() if k in values}
        done["span_s"] = span
        self._done[section] = done
        self._open[section] = (tuple(owner), at, values)

    def forget(self, section: str) -> None:
        """相手がいなくなった(配信を止めた・取り込み役を降ろした)。"""
        self._open.pop(section, None)
        self._done.pop(section, None)

    def delta(self, section: str, key: str):
        """前の区切りで増えた分。まだ区切りが終わっていなければ None。"""
        done = self._done.get(section)
        return None if done is None or key not in done else done[key]

    def per_second(self, section: str, key: str):
        """前の区切りの1秒あたり。まだ区切りが終わっていなければ None。"""
        done = self._done.get(section)
        if done is None or key not in done or done["span_s"] <= 0:
            return None
        return done[key] / done["span_s"]

    def per_second_all(self, section: str) -> dict:
        """前の区切りの1秒あたりを、覚えているキーすべてについて。区切りが終わっていないキーは None。"""
        opened = self._open.get(section)
        keys = list(opened[2]) if opened else []
        return {k: self.per_second(section, k) for k in keys}
