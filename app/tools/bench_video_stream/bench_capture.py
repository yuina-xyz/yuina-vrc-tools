"""全画面の取り込み経路を実測する。

3つの経路を同じ条件(出力 1920x1080 NV12・同じフレーム率・同じ秒数)で比べる。

  ddagrab   ddagrab -> ffmpeg(hwdownload,scale,nv12) -> 名前付きパイプ -> Python
  wgc       windows-capture(WGC, BGRA) -> Python(cv2 resize + NV12)
  dxgi      DXGI Desktop Duplication(Python) -> Python(cv2 resize + NV12)

`--consumer` を付けると、Python が受け取った NV12 をもう1本の名前付きパイプへ書き、
ffmpeg に読ませて捨てる(配信役へ中継する分のコストまで込みで測る)。

出す数字: 実際に届いた枚数と fps、各プロセスの CPU 秒(GetProcessTimes)、Python 側の1枚あたりの ms。
"""

from __future__ import annotations

import argparse
import os
import statistics
import subprocess
import sys
import threading
import time

import numpy as np

OUT_W, OUT_H = 1920, 1080
FRAME_BYTES = OUT_W * OUT_H * 3 // 2
PIPE_BUF = 16 * 1024 * 1024


# ---------------------------------------------------------------- CPU 時間(外部依存なし)
def cpu_seconds(pid: int) -> float:
    """そのプロセスがこれまでに使った CPU 秒(ユーザー + カーネル)。終わっていれば nan。"""
    import ctypes
    from ctypes import wintypes
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return float("nan")
    try:
        creation, exit_, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_),
                                   ctypes.byref(kernel), ctypes.byref(user)):
            return float("nan")
        def to_s(ft):
            return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7
        return to_s(kernel) + to_s(user)
    finally:
        k32.CloseHandle(handle)


def self_cpu_seconds() -> float:
    return cpu_seconds(os.getpid())


# ---------------------------------------------------------------- 名前付きパイプ
def pipe_name(kind: str) -> str:
    return r"\\.\pipe\bench_{}_{}".format(kind, os.getpid())


def make_pipe(name: str, inbound: bool):
    import win32pipe
    access = win32pipe.PIPE_ACCESS_INBOUND if inbound else win32pipe.PIPE_ACCESS_OUTBOUND
    return win32pipe.CreateNamedPipe(
        name, access, win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_WAIT, 1, PIPE_BUF, PIPE_BUF, 0, None)


class Consumer:
    """配信役の代わり。名前付きパイプから NV12 を読んで捨てる ffmpeg。"""

    def __init__(self, ffmpeg: str, fps: int) -> None:
        self.name = pipe_name("out")
        self.handle = make_pipe(self.name, inbound=False)
        args = [ffmpeg, "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "nv12", "-s", "{}x{}".format(OUT_W, OUT_H),
                "-framerate", str(fps), "-i", self.name, "-f", "null", "-"]
        self.proc = subprocess.Popen(args)
        threading.Thread(target=self._connect, daemon=True).start()
        self.ready = threading.Event()
        self.dropped = 0

    def _connect(self) -> None:
        import win32pipe
        try:
            win32pipe.ConnectNamedPipe(self.handle, None)
        except Exception:  # noqa: BLE001
            pass
        self.ready.set()

    def write(self, data) -> None:
        if not self.ready.is_set():
            self.dropped += 1
            return
        import win32file
        try:
            win32file.WriteFile(self.handle, data)
        except Exception:  # noqa: BLE001
            self.dropped += 1

    def stop(self) -> None:
        import win32file
        try:
            win32file.CloseHandle(self.handle)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            self.proc.kill()


# ---------------------------------------------------------------- 変換
def to_nv12(bgra: np.ndarray, interp) -> np.ndarray:
    """BGRA を 1920x1080 の NV12 にする。縮小してから色を変える(逆にすると色差が荒れる)。

    `interp` が "step" のときは、いまの wgc.py と同じ整数分の1の間引きで縮める。
    """
    import cv2
    if interp == "step":
        h, w = bgra.shape[0], bgra.shape[1]
        n = max(1, min(w // OUT_W, h // OUT_H))
        part = bgra[:OUT_H * n:n, :OUT_W * n:n, :4]
        small = np.ascontiguousarray(part)
        if small.shape[0] != OUT_H or small.shape[1] != OUT_W:
            small = cv2.resize(small, (OUT_W, OUT_H), interpolation=cv2.INTER_LINEAR)
    else:
        small = cv2.resize(bgra, (OUT_W, OUT_H), interpolation=interp)
    i420 = cv2.cvtColor(small, cv2.COLOR_BGRA2YUV_I420)
    quarter = OUT_H // 4
    u = i420[OUT_H:OUT_H + quarter].reshape(OUT_H // 2, OUT_W // 2)
    v = i420[OUT_H + quarter:OUT_H + quarter * 2].reshape(OUT_H // 2, OUT_W // 2)
    out = np.empty((OUT_H * 3 // 2, OUT_W), dtype=np.uint8)
    out[:OUT_H] = i420[:OUT_H]
    uv = out[OUT_H:].reshape(OUT_H // 2, OUT_W)
    uv[:, 0::2] = u
    uv[:, 1::2] = v
    return out


# ---------------------------------------------------------------- 経路
class Result:
    def __init__(self) -> None:
        self.frames = 0
        self.per_frame_ms: list = []
        self.children: list = []          # (名前, pid, 開始時のCPU秒)
        self.note = ""


def run_ddagrab(ffmpeg: str, fps: int, seconds: float, consumer, monitor: int, cursor: bool) -> Result:
    res = Result()
    name = pipe_name("dda")
    handle = make_pipe(name, inbound=True)
    vf = "hwdownload,format=bgra,scale={}:{}:flags=bilinear,format=nv12".format(OUT_W, OUT_H)
    args = [ffmpeg, "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "ddagrab=output_idx={}:framerate={}:draw_mouse={}".format(
                monitor, fps, 1 if cursor else 0),
            "-vf", vf, "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "nv12", "-y", name]
    proc = subprocess.Popen(args)
    res.children.append(("ffmpeg(ddagrab)", proc.pid, cpu_seconds(proc.pid)))

    import msvcrt
    import win32pipe
    win32pipe.ConnectNamedPipe(handle, None)
    fd = msvcrt.open_osfhandle(handle.Detach(), os.O_RDONLY | os.O_BINARY)
    buf = bytearray(FRAME_BYTES)
    view = memoryview(buf)
    deadline = time.monotonic() + seconds
    with os.fdopen(fd, "rb", 0) as stream:
        while time.monotonic() < deadline:
            got = 0
            t = time.perf_counter()
            while got < FRAME_BYTES:
                read = stream.readinto(view[got:])
                if not read:
                    res.note = "ffmpeg が閉じた"
                    proc.kill()
                    return res
                got += read
            if consumer:
                consumer.write(bytes(buf))
            res.per_frame_ms.append((time.perf_counter() - t) * 1000.0)
            res.frames += 1
    proc.kill()
    return res


def run_wgc(fps: int, seconds: float, consumer, monitor: int, cursor: bool, interp: int) -> Result:
    import cv2  # noqa: F401  読み込みだけ先に
    from windows_capture import WindowsCapture
    res = Result()
    state = {"latest": None, "arrived": 0}
    lock = threading.Lock()

    cap = WindowsCapture(cursor_capture=cursor, draw_border=False, monitor_index=monitor + 1)

    @cap.event
    def on_frame_arrived(frame, control):  # noqa: ANN001
        t = time.perf_counter()
        out = to_nv12(frame.frame_buffer, interp)
        with lock:
            state["latest"] = out
            state["arrived"] += 1
            res.per_frame_ms.append((time.perf_counter() - t) * 1000.0)

    @cap.event
    def on_closed():  # noqa: ANN001
        res.note = "capture_closed"

    control = cap.start_free_threaded()
    # 配信のフレーム率で最新の1枚を送り出す(rawpipe.Source と同じ刻み)
    interval = 1.0 / fps
    next_at = time.monotonic()
    deadline = next_at + seconds
    while time.monotonic() < deadline:
        with lock:
            frame = state["latest"]
        if consumer and frame is not None:
            consumer.write(frame.data)
        if frame is not None:
            res.frames += 1
        next_at += interval
        delay = next_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    control.stop()
    res.note = (res.note + " ").strip() + " WGCから届いた枚数={}".format(state["arrived"])
    return res


def run_dxgi(fps: int, seconds: float, consumer, monitor: int, interp: int) -> Result:
    from windows_capture import DxgiDuplicationSession
    res = Result()
    session = DxgiDuplicationSession(monitor_index=monitor + 1)   # DXGI は1から
    arrived = 0
    interval = 1.0 / fps
    next_at = time.monotonic()
    deadline = next_at + seconds
    latest = None
    while time.monotonic() < deadline:
        frame = session.acquire_frame(timeout_ms=int(interval * 1000))
        if frame is not None:
            t = time.perf_counter()
            arr = frame.to_numpy()
            if arr.ndim == 3 and arr.shape[2] == 4:
                latest = to_nv12(arr, interp)
                res.per_frame_ms.append((time.perf_counter() - t) * 1000.0)
                arrived += 1
        if consumer and latest is not None:
            consumer.write(latest.data)
        if latest is not None:
            res.frames += 1
        next_at += interval
        delay = next_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        elif delay < -1.0:
            next_at = time.monotonic()
    res.note = "DXGIから届いた枚数={}".format(arrived)
    return res


# ---------------------------------------------------------------- 動き
def start_motion(ffplay: str) -> subprocess.Popen | None:
    """画面全体を動かす。WGC と DXGI は絵が変わったときしか1枚を出さないため。"""
    # 画面のどこかが変われば WGC も DXGI も画面全体の1枚を出すので、小さな窓で足りる
    args = [ffplay, "-hide_banner", "-loglevel", "error", "-autoexit", "-noborder",
            "-x", "480", "-y", "270", "-left", "100", "-top", "100",
            "-f", "lavfi", "-i", "testsrc2=size=480x270:rate=60"]
    try:
        return subprocess.Popen(args)
    except Exception as e:  # noqa: BLE001
        print("動きを出せない:", e)
        return None


# ---------------------------------------------------------------- 本体
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=("ddagrab", "wgc", "dxgi"))
    ap.add_argument("--ffmpeg", default="")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--monitor", type=int, default=0)
    ap.add_argument("--cursor", action="store_true")
    ap.add_argument("--consumer", action="store_true", help="受け取った NV12 を ffmpeg へ中継する")
    ap.add_argument("--motion", action="store_true", help="画面全体を動かす(ffplay を全画面で出す)")
    ap.add_argument("--threads", type=int, default=1, help="cv2 のスレッド数")
    ap.add_argument("--interp", default="linear", choices=("linear", "area", "nearest", "step"))
    args = ap.parse_args()

    import cv2
    cv2.setNumThreads(args.threads)
    interp = {"linear": cv2.INTER_LINEAR, "area": cv2.INTER_AREA,
              "nearest": cv2.INTER_NEAREST, "step": "step"}[args.interp]

    ffmpeg = args.ffmpeg or os.environ.get("BENCH_FFMPEG", "ffmpeg")
    ffplay = os.path.join(os.path.dirname(ffmpeg), "ffplay.exe") if os.path.dirname(ffmpeg) else "ffplay"

    motion = start_motion(ffplay) if args.motion else None
    if motion:
        time.sleep(2.0)                       # 全画面になるのを待つ

    consumer = Consumer(ffmpeg, args.fps) if args.consumer else None
    t0 = self_cpu_seconds()
    wall = time.monotonic()

    try:
        if args.mode == "ddagrab":
            res = run_ddagrab(ffmpeg, args.fps, args.seconds, consumer, args.monitor, args.cursor)
        elif args.mode == "wgc":
            res = run_wgc(args.fps, args.seconds, consumer, args.monitor, args.cursor, interp)
        else:
            res = run_dxgi(args.fps, args.seconds, consumer, args.monitor, interp)
    finally:
        if motion:
            motion.kill()

    elapsed = time.monotonic() - wall
    py_cpu = self_cpu_seconds() - t0

    child_cpu = 0.0
    lines = []
    for name, pid, before in res.children:
        cpu = cpu_seconds(pid) - before
        child_cpu += 0.0 if cpu != cpu else cpu
        lines.append("  {:<18} CPU {:.2f}秒".format(name, cpu))

    if consumer:
        cpu = cpu_seconds(consumer.proc.pid)
        if cpu == cpu:
            child_cpu += cpu
        lines.append("  {:<18} CPU {:.2f}秒 (書けなかった枚={})".format(
            "ffmpeg(配信役の代わり)", cpu, consumer.dropped))
        consumer.stop()

    total = py_cpu + child_cpu
    print()
    print("== {}  fps指定={}  {:.1f}秒  出力 {}x{} NV12  中継={}  動き={}  cv2={}スレッド/{} ==".format(
        args.mode, args.fps, elapsed, OUT_W, OUT_H, "あり" if consumer else "なし",
        "あり" if motion else "なし", args.threads, args.interp))
    print("  送り出した枚数 {}  ({:.1f} fps)".format(res.frames, res.frames / elapsed if elapsed else 0))
    if res.per_frame_ms:
        print("  Python の1枚あたり  中央 {:.2f}ms  最大 {:.2f}ms".format(
            statistics.median(res.per_frame_ms), max(res.per_frame_ms)))
    print("  {:<18} CPU {:.2f}秒".format("python", py_cpu))
    for line in lines:
        print(line)
    print("  {:<18} CPU {:.2f}秒  = コア {:.0f}% 相当".format("合計", total, total / elapsed * 100 if elapsed else 0))
    if res.note:
        print("  " + res.note)


if __name__ == "__main__":
    sys.exit(main())
