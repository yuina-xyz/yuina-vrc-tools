"""動作状況のカウンターのリセット(doc_v2/standard_plugins/video_stream/ui_status.md §3)。

数える側(FFmpeg・取り込みの土台・渡し役・音声)の値は外から0へ戻せないので、
押したときの値を覚えて差し引く。**数える相手が作り直されたら、覚えた値は捨てる**
(作り直された相手は0から数えている)。表示役(`vs_preview.dll`)は自分で0へ戻せるので、ここを通さない。

標準ライブラリだけで動かす(テストが実装を直接読み込む)。
"""

from __future__ import annotations


def _same(a: tuple, b: tuple) -> bool:
    return len(a) == len(b) and all(x is y or x == y for x, y in zip(a, b, strict=True))


def _minus(value, base):
    """覚えた値を差し引く。相手が内側で数え直していて覚えた値より小さいときは、そのまま返す。"""
    if isinstance(value, list) and isinstance(base, list):
        return [_minus(v, b) for v, b in zip(value, base, strict=False)] + value[len(base):]
    if isinstance(value, (int, float)) and isinstance(base, (int, float)):
        return value - base if value >= base else value
    return value


class Counters:
    """区分ごとに「相手」と「押したときの値」を覚える。

    相手は、数えているものを区別できる値の組(オブジェクトそのもの・開始した時刻など)。
    オブジェクトは同じものかどうかで比べる。
    """

    def __init__(self) -> None:
        self._marks: dict = {}                    # 区分 -> (相手, {キー: 押したときの値})

    def mark(self, section: str, owner: tuple, values: dict, keys: tuple) -> None:
        self._marks[section] = (tuple(owner), {k: values[k] for k in keys if k in values})

    def apply(self, section: str, owner: tuple, values: dict) -> dict:
        mark = self._marks.get(section)
        if mark is None:
            return values
        if not _same(mark[0], tuple(owner)):
            del self._marks[section]              # 相手が作り直された。0から数えている
            return values
        out = dict(values)
        for key, base in mark[1].items():
            if key in out:
                out[key] = _minus(out[key], base)
        return out
