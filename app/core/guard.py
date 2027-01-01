"""ツールを起動してよいかを、起動の直前に確かめる(doc_v2/core/17_tool_guard.md)。

- 配布ツール ...... 中身のハッシュが、署名付きの更新情報に載っているものか、本体に同梱した版と同じなら起動する
- カスタムツール .. 名前が `custom_` で始まるもの。設定で使えるようにしてあり、その中身に同意していれば起動する

`check()` は準備ワーカー、`name_error()` は管理スレッド、ほかは GUI スレッドから呼ぶ。
共有する値は、書き換えずに丸ごと差し替える。
"""

from __future__ import annotations

import hashlib
import os
import shutil
from collections.abc import Iterable
from pathlib import Path

from . import bundled
from .deps import PrepareError
from .localization import Msg
from .manifest import Manifest, is_custom
from .update_rules import Feed, parse_version

RECORDS = (bundled.RECORD, bundled.OLD_RECORD)
PYCACHE = "__pycache__"
# このクラスが出すエラー。状況が変わりうるので、再読み込みで消す(process.py の _scan)
ERRORS = ("plugin.not_distributed", "plugin.unverified", "plugin.tampered", "custom.off", "custom.stopped", "custom.declined")


def digest(files: Iterable[tuple[str, bytes]]) -> str:
    """(/ 区切りの相対パス, その中身の sha256)の並びから、ツールの中身のハッシュを作る。"""
    h = hashlib.sha256()
    for rel, sha in sorted(files):
        h.update(rel.encode("utf-8") + b"\0" + sha)
    return h.hexdigest()


def _is_link(e: os.DirEntry) -> bool:
    return e.is_symlink() or e.is_junction()


def _walk(folder: Path, rel: str = ""):
    """数えるものを (相対パス, sha256) で返す。数えないのは、本体の記録と Windows が勝手に作るものだけ。"""
    with os.scandir(folder) as entries:
        for e in entries:
            name = rel + e.name
            if _is_link(e):                               # 中を見ずに飛ばすと、確かめていないものを読み込めてしまう
                yield name, b"link"
            elif e.is_dir():
                yield from _walk(Path(e.path), name + "/")
            elif name not in RECORDS and not bundled.inert(e.name):
                with open(e.path, "rb") as f:
                    yield name, hashlib.file_digest(f, "sha256").digest()


def folder_hash(folder: Path) -> str:
    return digest(_walk(folder))


def clear_pycache(folder: Path) -> None:
    """`__pycache__` を消す。Python はソースより先にこれを使うので、残すと中身を確かめたことにならない。

    消せなかったものは folder_hash が数えるので、違うものとして止まる。
    """
    with os.scandir(folder) as entries:
        for e in list(entries):
            if _is_link(e) or not e.is_dir():
                continue
            if e.name.lower() == PYCACHE:
                shutil.rmtree(e.path, ignore_errors=True)
            else:
                clear_pycache(Path(e.path))


class ToolGuard:
    def __init__(self, bundled_dir: Path, *, allow_custom: bool = False, consents: dict[str, str] | None = None,
                 reason_text=lambda table: "") -> None:
        self.bundled_dir = bundled_dir
        self.allow_custom = allow_custom
        self.consents = dict(consents or {})             # {id: 同意したときの中身のハッシュ}
        self.reason_text = reason_text
        self.feed: Feed | None = None                    # いまの系統
        self._feeds: dict[str, Feed] = {}                # 受け取ったことのある系統すべて
        self._bundled: dict[str, tuple[str, str]] = {}   # {id: (版, ハッシュ)}。同梱版は動いている間は変わらない

    # ---- 更新情報 ----
    def remember(self, feed: Feed | None) -> None:
        """いまの系統ではない更新情報。系統を変える前に入れたツールを確かめるために使う。"""
        if feed is not None:
            self._feeds = {**self._feeds, feed.channel: feed}

    def set_feed(self, feed: Feed | None) -> None:
        self.remember(feed)
        self.feed = feed

    def custom_stop(self) -> dict | None:
        """カスタムツールをすべて止める指定。あれば理由の表(空のことがある)。"""
        if self.feed is not None:
            return self.feed.custom_stop
        return next((f.custom_stop for f in self._feeds.values() if f.custom_stop is not None), None)

    # ---- 配布ツール ----
    def _bundled_copy(self, pid: str) -> tuple[str, str] | None:
        folder = self.bundled_dir / pid
        if pid not in self._bundled and (folder / "plugin.toml").exists():
            self._bundled[pid] = bundled.version_text(folder), folder_hash(folder)
        return self._bundled.get(pid)

    def _hashes(self, pid: str) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for feed in self._feeds.values():
            for version, known in feed.hashes.get(pid, {}).items():
                out.setdefault(version, set()).update(known)
        if (copy := self._bundled_copy(pid)) is not None:
            out.setdefault(copy[0], set()).add(copy[1])
        return out

    def name_error(self, pid: str) -> Msg | None:
        """配布ツールでもカスタムツールでもない名前なら、読み込まない理由。"""
        if is_custom(pid) or self._bundled_copy(pid) or any(pid in f.tools or pid in f.hashes for f in self._feeds.values()):
            return None
        return Msg.of("plugin.not_distributed" if self._feeds else "plugin.unverified", id=pid)

    # ---- 起動の直前 ----
    def check(self, m: Manifest, ask) -> None:
        """起動してよければ戻る。だめなら PrepareError。ask(ハッシュ, 前に同意したことがあるか) は利用者に同意を求める。"""
        if is_custom(m.id):
            stop = self.custom_stop()                    # 止める指定を先に見る。同意を求めてから断らないように
            if stop is not None:
                raise PrepareError(Msg.of("custom.stopped"), self.reason_text(stop))
            if not self.allow_custom:
                raise PrepareError(Msg.of("custom.off"))
        try:
            clear_pycache(m.dir)
            now = folder_hash(m.dir)
        except OSError as e:
            raise PrepareError(Msg.of("plugin.unreadable"), repr(e)) from e
        if is_custom(m.id):
            if self.consents.get(m.id) != now and not ask(now, m.id in self.consents):
                raise PrepareError(Msg.of("custom.declined"))
            return
        known = self._hashes(m.id)
        if not known:
            raise PrepareError(Msg.of("plugin.unverified"))
        if now not in known.get(m.version, ()) or parse_version(m.version) is None:
            raise PrepareError(Msg.of("plugin.tampered"))
