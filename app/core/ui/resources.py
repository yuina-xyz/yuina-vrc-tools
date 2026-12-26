"""CPU・メモリの使用状況(doc_v2/core/09_statistics.md §7)。

本体・プラグインごと・ソフト全体(本体+全プラグイン)の3種類を測る。
プラグインは venv の python.exe(ランチャー)とその子孫に加え、**そのツールの画面(webview)を描いている
QtWebEngine の描画プロセス**をまとめて1つとして数える。描画プロセスは本体の子プロセスだが、
そこで動いているのはツールのページなので、ツールの使用量として出す(09_statistics.md §7)。
本体は、本体のプロセスとその子孫からツールの分を除いたもの(GPU など全ツールで共用する分は本体に残る)。

- 全プロセスの情報を NtQuerySystemInformation(SystemProcessInformation) の1回の呼び出しでまとめて取る。
  プロセスごとに API を呼ぶと、測定そのものが本体の CPU を使ってしまうため。
- メモリはタスクマネージャーの「メモリ」列と同じ、プライベート ワーキング セット(共有分を含まない)。
- CPU はタスクマネージャーと同じく全コアの合計に対する割合(0〜100%)。前回の測定からの CPU 時間の増分で求める。
"""

from __future__ import annotations

import ctypes
import os
import struct
import time

import psutil

SYSTEM_PROCESS_INFORMATION = 5
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
# SYSTEM_PROCESS_INFORMATION(x64)のうち使うフィールドの位置
_OFS = {"next": 0x00, "private_ws": 0x08, "create": 0x20, "user": 0x28, "kernel": 0x30, "pid": 0x50, "ppid": 0x58}


def snapshot() -> dict[int, tuple[int, int, int, int]]:
    """{pid: (ppid, 作成時刻, CPU時間(100ns), プライベートワーキングセット(byte))}"""
    ntdll = ctypes.WinDLL("ntdll")
    size = 1 << 20
    while True:
        buf = ctypes.create_string_buffer(size)
        need = ctypes.c_ulong(0)
        status = ntdll.NtQuerySystemInformation(SYSTEM_PROCESS_INFORMATION, buf, size, ctypes.byref(need)) & 0xFFFFFFFF
        if status == STATUS_INFO_LENGTH_MISMATCH:
            size = max(size * 2, need.value + 65536)
            continue
        if status != 0:
            raise OSError(f"NtQuerySystemInformation failed: 0x{status:08X}")
        break
    raw = buf.raw
    out = {}
    pos = 0
    while True:
        nxt = struct.unpack_from("<I", raw, pos)[0]
        private_ws = struct.unpack_from("<q", raw, pos + _OFS["private_ws"])[0]
        create, user, kernel = struct.unpack_from("<qqq", raw, pos + _OFS["create"])
        pid, ppid = struct.unpack_from("<QQ", raw, pos + _OFS["pid"])
        out[pid] = (ppid, create, user + kernel, private_ws)
        if not nxt:
            return out
        pos += nxt


def descendants(procs: dict, root: int) -> list[int]:
    """root とその子孫の pid。親の pid が再利用された場合に備え、親より後に作られたものだけを子とみなす。"""
    if root not in procs:
        return []
    kids: dict[int, list[int]] = {}
    for pid, (ppid, create, _cpu, _mem) in procs.items():
        if pid != ppid and ppid in procs and create >= procs[ppid][1]:
            kids.setdefault(ppid, []).append(pid)
    out, stack = [], [root]
    while stack:
        pid = stack.pop()
        out.append(pid)
        stack.extend(kids.get(pid, ()))
    return out


class ResourceSampler:
    def __init__(self) -> None:
        self.cores = psutil.cpu_count() or 1
        self._prev: dict[int, tuple[int, int]] = {}        # pid -> (作成時刻, CPU時間)
        self._prev_time: float | None = None
        self.values: dict = {}

    def sample(self, plugins: dict, webviews: dict[str, int] | None = None) -> dict:
        """plugins はスナップショットの plugins、webviews は {プラグインID: 描画プロセスのID}。戻り値は
        {"plugins": {pid: (cpu, mem) | None}, "core": (cpu, mem), "software": (cpu, mem)}。
        mem はバイト。停止中のプラグインは None。"""
        now = time.monotonic()
        procs = snapshot()
        elapsed = now - self._prev_time if self._prev_time is not None else 0.0
        prev, self._prev, self._prev_time = self._prev, {}, now

        def measure(pids) -> tuple[float, int]:
            cpu_ticks = mem = 0
            for pid in pids:
                _ppid, create, cpu, private_ws = procs[pid]
                before = prev.get(pid)
                if before is not None and before[0] == create:     # 同じプロセスの前回値があるときだけ増分を足す
                    cpu_ticks += max(0, cpu - before[1])
                self._prev[pid] = (create, cpu)
                mem += private_ws
            cpu_pct = cpu_ticks / 1e7 / elapsed / self.cores * 100 if elapsed > 0 else 0.0
            return min(100.0, cpu_pct), mem

        seen: set[int] = set()
        out = {}
        for plugin_id, p in plugins.items():
            tree = descendants(procs, p.get("proc_pid")) if p.get("proc_pid") else []
            # そのツールの画面を描いているプロセスも、そのツールの分として数える。
            # 同じ描画プロセスを2つのツールが使っていた場合は、先に数えたほうだけに足す(二重に数えない)
            view_pid = (webviews or {}).get(plugin_id)
            if view_pid and view_pid not in seen:
                tree += [pid for pid in descendants(procs, view_pid) if pid not in seen]
            seen.update(tree)
            out[plugin_id] = measure(tree) if tree else None
        core = [pid for pid in descendants(procs, os.getpid()) if pid not in seen]
        core_v = measure(core)
        running = [v for v in out.values() if v]
        software = (core_v[0] + sum(v[0] for v in running), core_v[1] + sum(v[1] for v in running))
        self.values = {"plugins": out, "core": core_v, "software": software}
        return self.values
