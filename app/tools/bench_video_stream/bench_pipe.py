"""いまの取り込み経路を実測する(doc_v2/standard_plugins/video_stream/measurements.md §4)。

  WGC(VRAM)-> ボックス縮小チェーン -> シェーダで NV12 -> 出力の大きさで1回だけ降ろす
            -> リングスロット -> 名前付きパイプ -> ffmpeg(符号化して捨てる)

出力は何本でも宣言できる。縮小チェーンを全出力で共有するので、小さい出力を足しても
ほとんど増えないことがこの計測で見える。

出す数字: 届いた枚数と fps、落とした枚数、リードバックの待ち、各プロセスの CPU。

    python bench_pipe.py --monitor 0 --out 3840x2160 --out 1920x1080 --preview 1280x720 --seconds 10 --cpu
    python bench_pipe.py --window メモ帳 --out 1920x1080 --seconds 10
"""

from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "video_stream"
sys.path.insert(0, str(PLUGIN))

import wgc  # noqa: E402

PIPE_BUF = 16 * 1024 * 1024
CHUNK = 1024 * 1024


def ffmpeg() -> str:
    return os.environ.get("BENCH_FFMPEG", "ffmpeg")


def cpu_seconds(pid: int) -> float:
    """そのプロセスが使ったCPU秒(カーネル+ユーザー)。"""
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x0400 | 0x0010, False, pid)
    if not handle:
        return 0.0
    try:
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return 0.0
        return (times[2].value + times[3].value) / 1e7
    finally:
        k32.CloseHandle(handle)


def parse_size(text: str) -> tuple:
    w, h = text.lower().split("x", 1)
    return int(w) & ~1, int(h) & ~1


def serve(name: str, cap, index: int, fps: int, stop: threading.Event, counts: list) -> None:
    """いちばん新しい1枚を複製せずにパイプへ書く(間隔調整は通さない。経路の重さだけを見る)。"""
    import win32file
    import win32pipe
    handle = win32pipe.CreateNamedPipe(
        name, win32pipe.PIPE_ACCESS_OUTBOUND, win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_WAIT,
        1, PIPE_BUF, PIPE_BUF, 0, None)
    try:
        win32pipe.ConnectNamedPipe(handle, None)
    except Exception:  # noqa: BLE001  相手が先に開いていた
        pass
    interval = 1.0 / fps
    next_at = time.monotonic()
    held = None
    try:
        while not stop.is_set():
            wait_ms = int(max(0.0, next_at - time.monotonic()) * 1000)
            frame = cap.read_latest(index, timeout_ms=min(wait_ms, 500))
            if frame is not None:
                if held is not None:
                    held.release()
                held = frame
                counts[index] += 1
            now = time.monotonic()
            if now < next_at or held is None:
                continue
            view = held.buffer()
            for off in range(0, len(view), CHUNK):
                win32file.WriteFile(handle, view[off:off + CHUNK])
            next_at += interval
            if next_at < now - 1.0:
                next_at = now
    except Exception:  # noqa: BLE001  ffmpeg が閉じた
        pass
    finally:
        if held is not None:
            held.release()
        try:
            win32file.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            pass


def drain(cap, index: int, fps: int, stop: threading.Event, counts: list) -> None:
    """プレビュー用の出力は、プラグインでは ffplay へ渡している。ここでは受け取って捨てるだけ。"""
    interval = 1.0 / fps
    next_at = time.monotonic()
    while not stop.is_set():
        wait_ms = int(max(0.0, next_at - time.monotonic()) * 1000)
        frame = cap.read_latest(index, timeout_ms=min(wait_ms, 500))
        if frame is not None:
            with frame:
                _ = frame.buffer()[:16]
            counts[index] += 1
        next_at = max(next_at + interval, time.monotonic() - 1.0)


def sink(pipe: str, size: tuple, pix: str, fps: int, encoder: str) -> subprocess.Popen:
    """受け取って符号化し、捨てる。色の指定は**入力側**に置く(出力側だと libswscale が挟まる)。"""
    args = [ffmpeg(), "-hide_banner", "-loglevel", "error"]
    if pix == "nv12":
        args += ["-color_range", "tv", "-colorspace", "bt709"]
    args += ["-f", "rawvideo", "-pix_fmt", pix, "-video_size", "{}x{}".format(*size),
             "-framerate", str(fps), "-thread_queue_size", "64", "-i", pipe,
             "-c:v", encoder, "-b:v", "8000k", "-f", "null", "-"]
    return subprocess.Popen(args, stdin=subprocess.DEVNULL)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--monitor", type=int, default=0)
    ap.add_argument("--window", default="")
    ap.add_argument("--out", action="append", default=[], help="配信用の出力(NV12)。何本でも")
    ap.add_argument("--preview", default="", help="プレビュー用の出力(BGRA)。受け取るだけで符号化しない")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--encoder", default="h264_nvenc")
    ap.add_argument("--fit", default="pad", choices=("pad", "crop", "stretch"))
    ap.add_argument("--cpu", action="store_true", help="Python と ffmpeg の CPU を出す")
    args = ap.parse_args()

    wgc.set_dpi_aware()
    reason = wgc.available()
    if reason:
        print("取り込みが使えません:", reason)
        return 1

    if args.window:
        found = wgc.find_window(args.window)
        if found is None:
            print("ウィンドウが見つかりません:", args.window)
            return 1
        target, kind, label = found.handle, wgc.TARGET_WINDOW, found.title
    else:
        monitors = wgc.list_monitors()
        m = monitors[min(args.monitor, len(monitors) - 1)]
        target, kind, label = m.handle, wgc.TARGET_MONITOR, "%s %dx%d" % (m.device, m.width, m.height)

    outs = [parse_size(s) for s in (args.out or ["1920x1080"])]
    streams = [wgc.StreamSpec(w, h, wgc.FMT_NV12, name="%dx%d" % (w, h)) for w, h in outs]
    if args.preview:
        pw, ph = parse_size(args.preview)
        streams.append(wgc.StreamSpec(pw, ph, wgc.FMT_BGRA, name="preview"))

    print("対象: %s / 出力: %s / %dfps / %.0f秒"
          % (label, ", ".join("%s %s" % (s.name, s.pix) for s in streams), args.fps, args.seconds))

    cap = wgc.Capture(target, streams, target_kind=kind, fps=args.fps,
                      fit={"pad": wgc.FIT_PAD, "crop": 1, "stretch": wgc.FIT_STRETCH}[args.fit])
    cap.start()
    print("アダプター:", cap.adapter)

    stop = threading.Event()
    counts = [0] * len(streams)
    procs, threads = [], []
    for i, spec in enumerate(streams):
        if spec.format == wgc.FMT_NV12:
            name = r"\\.\pipe\bench_wgcpipe_{}_{}".format(os.getpid(), i)
            t = threading.Thread(target=serve, args=(name, cap, i, args.fps, stop, counts), daemon=True)
            procs.append(sink(name, (spec.width, spec.height), spec.pix, args.fps, args.encoder))
        else:
            t = threading.Thread(target=drain, args=(cap, i, args.fps, stop, counts), daemon=True)
        t.start()
        threads.append(t)

    py_before = cpu_seconds(os.getpid())
    ff_before = sum(cpu_seconds(p.pid) for p in procs)
    start = time.monotonic()
    time.sleep(args.seconds)
    duration = time.monotonic() - start
    st = cap.stats()
    py_cpu = cpu_seconds(os.getpid()) - py_before
    ff_cpu = sum(cpu_seconds(p.pid) for p in procs) - ff_before

    stop.set()
    for t in threads:
        t.join(2.0)
    for p in procs:
        p.terminate()
    cap.stop()
    cap.close()

    print("\nwgc frames arrived : %d (%.1f fps)" % (st.arrived, st.arrived / duration))
    print("gpu passes done    : %d (%.1f fps)" % (st.rendered, st.rendered / duration))
    print("readback waits     : %d (gave up %d)" % (st.readback_waits, st.readback_failed))
    print("source size        : %dx%d" % (st.src_width, st.src_height))
    for i, spec in enumerate(streams):
        print("  %-10s %4dx%-4d %-4s  read %.1f fps"
              % (spec.name, spec.width, spec.height, spec.pix, counts[i] / duration))
    if args.cpu:
        print("CPU: python %.0f%% / ffmpeg %.0f%%(%d プロセス合計)"
              % (py_cpu / duration * 100, ff_cpu / duration * 100, len(procs)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
