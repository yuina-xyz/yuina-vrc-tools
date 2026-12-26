"""ログ(doc_v2/core/07_logging.md)。

本体のログとプラグインの `log` メッセージを時系列で1つのファイルへ統合する。
画面用に直近1000件をメモリ上のリングバッファにも持つ。どのスレッドから呼んでもよい。
"""

from __future__ import annotations

import re
import threading
from collections import deque
from datetime import datetime
from pathlib import Path

LEVELS = ("DEBUG", "INFO", "WARN", "ERROR")
MAX_BYTES = 32 * 1024 * 1024
KEEP_DAYS = 14
RING_SIZE = 1000

_NAME_RE = re.compile(r"^yuina-(\d{4}-\d{2}-\d{2})(?:\.\d+)?\.log$")


class AppLog:
    def __init__(self, logs_dir: Path | None) -> None:
        self.dir = logs_dir
        self.debug_enabled = False
        self.ring: deque[dict] = deque(maxlen=RING_SIZE)
        self.seq = 0                      # 画面側が更新の有無を判定するための通し番号
        self._lock = threading.Lock()
        self._fh = None
        self._day = ""
        self._part = 0
        self._once: set = set()

    # ------------------------------------------------------------------
    def write(self, level: str, source: str, subsystem: str, text: str, msg_id: str | None = None) -> None:
        if level == "DEBUG" and not self.debug_enabled:
            return
        now = datetime.now().astimezone()
        body = " ".join(str(text).replace("\t", " ").splitlines())
        if msg_id:
            body = f"[{msg_id}] {body}"   # 表示言語が変わっても突き合わせられるように ID を併記する
        entry = {"time": now, "level": level, "source": source, "subsystem": subsystem, "text": body}
        with self._lock:
            self.ring.append(entry)
            self.seq += 1
            if self.dir is None:
                return
            try:
                fh = self._file(now)
                stamp = now.isoformat(timespec="milliseconds")
                fh.write(f"{stamp}\t{level:<5}\t{source:<11}\t{subsystem:<11}\t{body}\n")
                fh.flush()
            except OSError:
                pass

    def core(self, level: str, subsystem: str, text: str, msg_id: str | None = None) -> None:
        self.write(level, "core", subsystem, text, msg_id)

    def once(self, key, level: str, subsystem: str, text: str) -> None:
        """同じ key について1回だけ記録する(未宣言トピック・未知の domain など)。"""
        with self._lock:
            if key in self._once:
                return
            self._once.add(key)
        self.core(level, subsystem, text)

    def snapshot(self) -> tuple[int, list[dict]]:
        with self._lock:
            return self.seq, list(self.ring)

    def close(self) -> None:
        with self._lock:
            if self._fh:
                self._fh.close()
                self._fh = None

    # ------------------------------------------------------------------
    def _file(self, now: datetime):
        day = now.strftime("%Y-%m-%d")
        if self._fh and day == self._day and self._fh.tell() < MAX_BYTES:
            return self._fh
        if self._fh:
            self._fh.close()
        if day != self._day:
            self._day, self._part = day, 0
            self._purge()
        self.dir.mkdir(parents=True, exist_ok=True)
        while True:
            name = f"yuina-{day}.log" if self._part == 0 else f"yuina-{day}.{self._part}.log"
            path = self.dir / name
            if not path.exists() or path.stat().st_size < MAX_BYTES:
                break
            self._part += 1
        self._fh = open(path, "a", encoding="utf-8")
        return self._fh

    def _purge(self) -> None:
        """14世代(日付)を超えた古いファイルを消す。"""
        if not self.dir.exists():
            return
        by_day: dict[str, list[Path]] = {}
        for p in self.dir.iterdir():
            m = _NAME_RE.match(p.name)
            if m:
                by_day.setdefault(m.group(1), []).append(p)
        for day in sorted(by_day)[:-KEEP_DAYS]:
            for p in by_day[day]:
                try:
                    p.unlink()
                except OSError:
                    pass
