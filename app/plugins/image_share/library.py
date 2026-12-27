"""お気に入りと履歴(doc_v2/standard_plugins/image_share/behaviour_library.md §1〜§5.9)。

`{{data_dir}}/library.json` に保存する。設定(config.json)とは分け、「既定値に戻す」で消えないようにする。
パスは Windows の流儀で比べる(大文字・小文字と区切り文字の違いを同じとみなす)。
"""

from __future__ import annotations

import json
import ntpath
import threading
import time
from pathlib import Path

PHOTO_HISTORY_MAX = 300
FOLDER_HISTORY_MAX = 30        # 保存する件数。表示はお気に入りを除いた先頭 FOLDER_HISTORY_SHOWN 件
FOLDER_HISTORY_SHOWN = 10
ROTATIONS = (0, 90, 180, 270)


def norm(path: str) -> str:
    return ntpath.normpath(str(path).strip()) if str(path).strip() else ""


def same(a: str, b: str) -> bool:
    return ntpath.normcase(norm(a)) == ntpath.normcase(norm(b))


class Library:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.folder_favorites: list[str] = []      # 登録した順
        self.folder_history: list[str] = []        # 新しい順
        self.photo_favorites: list[dict] = []      # [{"path", "at"}] 新しい順
        self.photo_history: list[dict] = []        # [{"path", "rotation", "flip_h", "flip_v", "kind", "url", "expires_at", "at"}] 新しい順
        if path is not None:
            self._load()

    # ---- 保存 ----
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        self.folder_favorites = _unique([norm(p) for p in data.get("folder_favorites", []) if isinstance(p, str) and norm(p)])
        self.folder_history = _unique([norm(p) for p in data.get("folder_history", []) if isinstance(p, str) and norm(p)])[:FOLDER_HISTORY_MAX]
        self.photo_favorites = _unique_rows([
            {"path": norm(r["path"]), "at": _float(r.get("at"))}
            for r in data.get("photo_favorites", []) if isinstance(r, dict) and isinstance(r.get("path"), str) and norm(r["path"])])
        self.photo_history = _unique_rows([
            {"path": norm(r["path"]), "rotation": r.get("rotation") if r.get("rotation") in ROTATIONS else 0,
             "flip_h": bool(r.get("flip_h")), "flip_v": bool(r.get("flip_v")),
             "kind": "video" if r.get("kind") == "video" else "image", "url": str(r.get("url") or ""),
             "expires_at": _float(r.get("expires_at")), "at": _float(r.get("at"))}
            for r in data.get("photo_history", []) if isinstance(r, dict) and isinstance(r.get("path"), str) and norm(r["path"])])[:PHOTO_HISTORY_MAX]

    def save(self) -> None:
        if self.path is None:
            return
        with self.lock:
            data = {"schema_version": 1, "folder_favorites": self.folder_favorites, "folder_history": self.folder_history,
                    "photo_favorites": self.photo_favorites, "photo_history": self.photo_history}
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)

    # ---- フォルダ ----
    def is_folder_favorite(self, path: str) -> bool:
        with self.lock:
            return any(same(p, path) for p in self.folder_favorites)

    def set_folder_favorite(self, path: str, on: bool) -> None:
        with self.lock:
            self.folder_favorites = [p for p in self.folder_favorites if not same(p, path)]
            if on and norm(path):
                self.folder_favorites.append(norm(path))

    def add_folder_history(self, path: str) -> None:
        with self.lock:
            if norm(path):
                self.folder_history = [norm(path)] + [p for p in self.folder_history if not same(p, path)]
                del self.folder_history[FOLDER_HISTORY_MAX:]

    def remove_folder_history(self, path: str | None) -> None:
        """path が None ならすべて消す。"""
        with self.lock:
            self.folder_history = [] if path is None else [p for p in self.folder_history if not same(p, path)]

    def recent_folders(self) -> list[str]:
        """最近共有したフォルダ。お気に入りに登録しているフォルダは出さない。"""
        with self.lock:
            return [p for p in self.folder_history if not self.is_folder_favorite(p)][:FOLDER_HISTORY_SHOWN]

    # ---- 写真 ----
    def is_photo_favorite(self, path: str) -> bool:
        with self.lock:
            return any(same(r["path"], path) for r in self.photo_favorites)

    def set_photo_favorite(self, path: str, on: bool, now: float | None = None) -> None:
        with self.lock:
            self.photo_favorites = [r for r in self.photo_favorites if not same(r["path"], path)]
            if on and norm(path):
                self.photo_favorites.insert(0, {"path": norm(path), "at": time.time() if now is None else now})

    def add_photo_history(self, path: str, rotation: int, kind: str, url: str, now: float | None = None,
                          flip_h: bool = False, flip_v: bool = False, expires_at: float = 0.0) -> None:
        """共有した写真。同じ写真は1件にまとめ、最後に共有したときの回転・反転・種類で先頭へ移す。お気に入りとは関係なく残す。
        切り抜き・画像調整は残さない(§5.8)。expires_at はサーバーが返したファイルの期限(不明なら 0)。"""
        with self.lock:
            row = {"path": norm(path), "rotation": rotation if rotation in ROTATIONS else 0,
                   "flip_h": bool(flip_h), "flip_v": bool(flip_v), "kind": "video" if kind == "video" else "image", "url": url,
                   "expires_at": float(expires_at or 0.0), "at": time.time() if now is None else now}
            self.photo_history = [row] + [r for r in self.photo_history if not same(r["path"], path)]
            del self.photo_history[PHOTO_HISTORY_MAX:]

    def remove_photo_history(self, path: str | None) -> tuple[int, dict] | None:
        """共有した写真の履歴を消す。path が None ならすべて消す。1件消したときは (元の位置, 消した行) を返す(戻すため)。"""
        with self.lock:
            if path is None:
                self.photo_history = []
                return None
            index = next((i for i, r in enumerate(self.photo_history) if same(r["path"], path)), None)
            if index is None:
                return None
            return index, self.photo_history.pop(index)

    def restore_photo_history(self, row: dict, index: int) -> bool:
        """消した行を元の位置へ戻す(§5.8)。その後に同じ写真を共有していれば、新しい方を残して戻さない。"""
        with self.lock:
            path = norm(row.get("path") or "") if isinstance(row, dict) else ""
            if not path or any(same(r["path"], path) for r in self.photo_history):
                return False
            restored = {"path": path, "rotation": row.get("rotation") if row.get("rotation") in ROTATIONS else 0,
                        "flip_h": bool(row.get("flip_h")), "flip_v": bool(row.get("flip_v")),
                        "kind": "video" if row.get("kind") == "video" else "image", "url": str(row.get("url") or ""),
                        "expires_at": _float(row.get("expires_at")), "at": _float(row.get("at"))}
            self.photo_history.insert(max(0, min(int(index), len(self.photo_history))), restored)
            del self.photo_history[PHOTO_HISTORY_MAX:]
            return True

    def expire_urls(self, keep_s: float, now: float | None = None) -> bool:
        """URL を残す時間(keep_s)か、サーバーの期限の早い方を過ぎた行の URL を消す(§5.8)。消したら True。"""
        now = time.time() if now is None else now
        changed = False
        with self.lock:
            for r in self.photo_history:
                if not r["url"]:
                    continue
                until = r["at"] + keep_s
                if r["expires_at"] > 0:
                    until = min(until, r["expires_at"])
                if now >= until:
                    r["url"] = ""
                    changed = True
        return changed

    def history_entry(self, path: str) -> dict | None:
        with self.lock:
            return next((dict(r) for r in self.photo_history if same(r["path"], path)), None)

    def knows_photo(self, path: str) -> bool:
        """お気に入りか履歴にある写真か(表示している場所の外の写真を開いてよいかの判断に使う)。"""
        with self.lock:
            return self.is_photo_favorite(path) or self.history_entry(path) is not None


def _float(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _unique(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if not any(same(p, q) for q in out):
            out.append(p)
    return out


def _unique_rows(rows: list[dict]) -> list[dict]:
    out: list[dict] = []
    for r in rows:
        if not any(same(r["path"], q["path"]) for q in out):
            out.append(r)
    return out
