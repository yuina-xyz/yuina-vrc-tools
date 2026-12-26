"""フォルダの一覧と、再生方法ごとの次のファイル(doc_v2/standard_plugins/video_stream/behaviour_source.md §2.2・§2.3)。

標準ライブラリだけで動かす(テストが実装を直接読み込む)。
"""

from __future__ import annotations

import os
import random
import re

# 一覧に並べる拡張子。**静止画は並べない**(GIF は動画として mpv に描かせる)
MOVIE_SUFFIXES = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".ts", ".wmv", ".flv", ".m4v", ".gif")
LIST_MAX = 1000                                      # 並べる数の上限


def _natural(name: str) -> list:
    """大文字小文字を区別せず、数字は数として比べる(`2.mp4` が `10.mp4` より先)。"""
    return [(0, int(part), "") if part.isdigit() else (1, 0, part)
            for part in re.split(r"(\d+)", name.casefold()) if part]


def list_folder(folder: str) -> dict:
    """フォルダの直下の動画を名前順に並べる。サブフォルダの中は見ない。

    返すのは `{"files": [フルパス, …], "more": 超えたか, "error": "" | "folder_missing"}`。"""
    if not folder:
        return {"files": [], "more": False, "error": ""}
    try:
        with os.scandir(folder) as it:
            names = [e.name for e in it if e.name.lower().endswith(MOVIE_SUFFIXES) and e.is_file()]
    except OSError:
        return {"files": [], "more": False, "error": "folder_missing"}
    names.sort(key=_natural)
    return {"files": [os.path.join(folder, n) for n in names[:LIST_MAX]],
            "more": len(names) > LIST_MAX, "error": ""}


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)) if a and b else False


class Picker:
    """次のファイルを決める。シャッフルの残りの順番だけを持つ(プロセスの中だけ)。"""

    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()
        self.deck: list = []                         # シャッフルのこの周の残り(先頭から流す)
        self.deck_key: tuple = ()                    # 残りを作ったときの(フォルダ, 再生方法)

    def forget(self, path: str) -> None:
        """一覧から手で選んだファイルを、この周の残りから外す。"""
        self.deck = [p for p in self.deck if not _same(p, path)]

    def next_file(self, mode: str, folder: str, files: list, current: str) -> str:
        """1本が終わったときに次に流すファイル。無ければ空(止まる)。"""
        if not files:
            return ""
        if mode == "order":
            for i, p in enumerate(files):
                if _same(p, current):
                    return files[(i + 1) % len(files)]
            return files[0]
        if mode == "random":
            return self.rng.choice(files)
        if mode == "shuffle":
            return self._draw(folder, files, current)
        return ""

    def _draw(self, folder: str, files: list, current: str) -> str:
        key = (os.path.normcase(folder), "shuffle")
        if key != self.deck_key:
            self.deck, self.deck_key = [], key
        # 消えたファイルは残りから外す
        known = {os.path.normcase(p) for p in files}
        self.deck = [p for p in self.deck if os.path.normcase(p) in known and not _same(p, current)]
        if not self.deck:
            self.deck = list(files)
            self.rng.shuffle(self.deck)
            # 並べ直した境目で同じファイルを続けない
            if len(self.deck) > 1 and _same(self.deck[0], current):
                self.deck.append(self.deck.pop(0))
        return self.deck.pop(0)

    def reset(self) -> None:
        """フォルダか再生方法を変えたとき。"""
        self.deck, self.deck_key = [], ()
