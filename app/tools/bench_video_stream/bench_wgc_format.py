"""WGC で取り込んだ絵を、どの形で ffmpeg へ渡すのが安いかを測る。

WGC(Python) -> 名前付きパイプ -> ffmpeg(必要なら縮小 -> 符号化) の全体を、渡し方を変えて比べる。

  raw       取り込んだ大きさの BGRA をそのまま渡し、縮小も色変換も ffmpeg に任せる
  bgra      cv2 で配信サイズへ縮めた BGRA を渡す(色変換は ffmpeg / 符号化器)
  bgr24     同上だが透過を落として3バイトにする
  nv12      cv2 で縮小と色変換まで済ませて渡す(提案の形)

測るもの: Python の CPU・ffmpeg の CPU・合計・実際に送れた fps・パイプへの書き込みで
待たされた時間(渡す量が多すぎると、ここが詰まる)。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import statistics
import subprocess
import threading
import time
from ctypes import wintypes

import numpy as np

PIPE_BUF = 16 * 1024 * 1024


def cpu_seconds(pid: int) -> float:
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x1000, False, int(pid))
    if not handle:
        return float("nan")
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return float("nan")
        def to_s(ft):
            return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7
        return to_s(times[2]) + to_s(times[3])
    finally:
        k32.CloseHandle(handle)


def make_pipe(name: str):
    import win32pipe
    return win32pipe.CreateNamedPipe(
        name, win32pipe.PIPE_ACCESS_OUTBOUND, win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_WAIT,
        1, PIPE_BUF, PIPE_BUF, 0, None)


# ---------------------------------------------------------------- 変換
def convert(bgra: np.ndarray, fmt: str, out_w: int, out_h: int, interp: int):
    """渡す形に整える。縮小してから色を変える(逆にすると色差が荒れる)。"""
    import cv2
    if fmt == "raw":
        return np.ascontiguousarray(bgra)
    small = cv2.resize(bgra, (out_w, out_h), interpolation=interp)
    if fmt == "bgra":
        return small
    if fmt == "bgr24":
        return cv2.cvtColor(small, cv2.COLOR_BGRA2BGR)
    i420 = cv2.cvtColor(small, cv2.COLOR_BGRA2YUV_I420)
    quarter = out_h // 4
    u = i420[out_h:out_h + quarter].reshape(out_h // 2, out_w // 2)
    v = i420[out_h + quarter:out_h + quarter * 2].reshape(out_h // 2, out_w // 2)
    out = np.empty((out_h * 3 // 2, out_w), dtype=np.uint8)
    out[:out_h] = i420[:out_h]
    uv = out[out_h:].reshape(out_h // 2, out_w)
    uv[:, 0::2] = u
    uv[:, 1::2] = v
    return out


PIX = {"raw": "bgra", "bgra": "bgra", "bgr24": "bgr24", "nv12": "nv12"}


def start_motion(ffplay: str):
    args = [ffplay, "-hide_banner", "-loglevel", "error", "-autoexit", "-noborder",
            "-x", "480", "-y", "270", "-left", "100", "-top", "100",
            "-f", "lavfi", "-i", "testsrc2=size=480x270:rate=60"]
    try:
        return subprocess.Popen(args)
    except Exception as e:  # noqa: BLE001
        print("動きを出せない:", e)
        return None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--format", required=True, choices=("raw", "bgra", "bgr24", "nv12"))
    ap.add_argument("--ffmpeg", default=os.environ.get("BENCH_FFMPEG", "ffmpeg"))
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--monitor", type=int, default=0)
    ap.add_argument("--out", default="1920x1080")
    ap.add_argument("--encoder", default="nvenc", choices=("nvenc", "x264", "none"))
    ap.add_argument("--bitrate", default="6000k")
    ap.add_argument("--threads", type=int, default=1)
    ap.add_argument("--interp", default="linear", choices=("linear", "area"))
    ap.add_argument("--motion", action="store_true")
    ap.add_argument("--enc-pix", default="", dest="enc_pix",
                    help="符号化器へ渡す画素形式を指定する(bgra なら NVENC が GPU で色を変える)")
    ap.add_argument("--throttle", action="store_true",
                    help="WGC の取り込み自体を配信フレーム率に絞る(minimum_update_interval)")
    args = ap.parse_args()

    import cv2
    cv2.setNumThreads(args.threads)
    interp = cv2.INTER_LINEAR if args.interp == "linear" else cv2.INTER_AREA
    out_w, out_h = (int(x) for x in args.out.split("x"))

    from windows_capture import WindowsCapture

    ffplay = os.path.join(os.path.dirname(args.ffmpeg), "ffplay.exe")
    motion = start_motion(ffplay) if args.motion else None
    if motion:
        time.sleep(2.0)

    # 最初の1枚で、取り込んだ大きさと渡す大きさを決める
    first = {}
    ready = threading.Event()
    probe = WindowsCapture(cursor_capture=False, draw_border=False, monitor_index=args.monitor + 1)

    @probe.event
    def on_frame_arrived(frame, control):  # noqa: ANN001
        if not ready.is_set():
            first["shape"] = frame.frame_buffer.shape
            ready.set()
        control.stop()

    @probe.event
    def on_closed():  # noqa: ANN001
        pass

    probe_ctl = probe.start_free_threaded()
    if not ready.wait(5.0):
        print("WGC から1枚も来ない")
        return
    try:
        probe_ctl.stop()
        time.sleep(0.3)
    except Exception:  # noqa: BLE001
        pass
    src_h, src_w = first["shape"][0], first["shape"][1]

    if args.format == "raw":
        send_w, send_h = src_w, src_h
    else:
        send_w, send_h = out_w, out_h
    pix = PIX[args.format]
    bpp = {"bgra": 4, "bgr24": 3, "nv12": 1.5}[pix]
    frame_bytes = int(send_w * send_h * bpp)

    # ---- 受け手の ffmpeg ----
    name = r"\\.\pipe\bench_fmt_{}".format(os.getpid())
    handle = make_pipe(name)
    ff = [args.ffmpeg, "-hide_banner", "-loglevel", "error",
          "-f", "rawvideo", "-pix_fmt", pix, "-s", "{}x{}".format(send_w, send_h),
          "-framerate", str(args.fps), "-i", name]
    if args.format == "raw" and (send_w, send_h) != (out_w, out_h):
        ff += ["-vf", "scale={}:{}:flags=bilinear".format(out_w, out_h)]
    if args.enc_pix:
        ff += ["-pix_fmt", args.enc_pix]
    if args.encoder == "nvenc":
        ff += ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "ll", "-g", str(args.fps * 2),
               "-rc", "cbr", "-b:v", args.bitrate, "-maxrate", args.bitrate, "-bufsize", args.bitrate]
    elif args.encoder == "x264":
        ff += ["-c:v", "libx264", "-preset", "veryfast", "-g", str(args.fps * 2), "-b:v", args.bitrate]
    else:
        ff += ["-c:v", "rawvideo"]
    ff += ["-f", "null", "-"]
    proc = subprocess.Popen(ff)

    import win32file
    import win32pipe
    connected = threading.Event()

    def connect():
        try:
            win32pipe.ConnectNamedPipe(handle, None)
        except Exception:  # noqa: BLE001
            pass
        connected.set()

    threading.Thread(target=connect, daemon=True).start()

    # ---- 取り込み ----
    state = {"latest": None, "arrived": 0}
    lock = threading.Lock()
    convert_ms: list = []
    cap_kw = {"cursor_capture": False, "draw_border": False, "monitor_index": args.monitor + 1}
    if args.throttle:
        cap_kw["minimum_update_interval"] = int(1000 / args.fps)
    cap = WindowsCapture(**cap_kw)

    @cap.event
    def on_frame_arrived(frame, control):  # noqa: ANN001,F811
        t = time.perf_counter()
        out = convert(frame.frame_buffer, args.format, out_w, out_h, interp)
        with lock:
            state["latest"] = out
            state["arrived"] += 1
            convert_ms.append((time.perf_counter() - t) * 1000.0)

    @cap.event
    def on_closed():  # noqa: ANN001,F811
        pass

    if not connected.wait(20.0):
        print("ffmpeg がパイプを開かない")
        proc.kill()
        return

    control = cap.start_free_threaded()
    t0 = cpu_seconds(os.getpid())
    wall = time.monotonic()
    interval = 1.0 / args.fps
    next_at = wall
    deadline = wall + args.seconds
    sent = 0
    write_ms: list = []
    while time.monotonic() < deadline:
        with lock:
            frame = state["latest"]
        if frame is not None:
            t = time.perf_counter()
            try:
                win32file.WriteFile(handle, frame.data)
            except Exception:  # noqa: BLE001
                break
            write_ms.append((time.perf_counter() - t) * 1000.0)
            sent += 1
        next_at += interval
        delay = next_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        elif delay < -1.0:
            next_at = time.monotonic()

    elapsed = time.monotonic() - wall
    py_cpu = cpu_seconds(os.getpid()) - t0
    arrived = state["arrived"]
    try:
        control.stop()
    except Exception:  # noqa: BLE001
        pass
    try:
        win32file.CloseHandle(handle)
    except Exception:  # noqa: BLE001
        pass
    ff_cpu = cpu_seconds(proc.pid)
    try:
        proc.wait(timeout=3)
    except Exception:  # noqa: BLE001
        proc.kill()
    if motion:
        motion.kill()

    total = py_cpu + (0.0 if ff_cpu != ff_cpu else ff_cpu)
    mbps = frame_bytes * sent / elapsed / 1024 / 1024
    print()
    print("== {:<6} 取り込み {}x{} -> 渡す {}x{} {:<5} ({:.1f}MB/枚)  fps指定={}  符号化={}  cv2={}/{}スレッド ==".format(
        args.format, src_w, src_h, send_w, send_h, pix, frame_bytes / 1024 / 1024,
        args.fps, args.encoder + ("/" + args.enc_pix if args.enc_pix else ""),
        args.interp, args.threads) + ("  取り込み間隔を絞る" if args.throttle else ""))
    print("  送れた枚数 {} ({:.1f} fps)   WGCから届いた枚数 {}   パイプ {:.0f} MB/s".format(
        sent, sent / elapsed, arrived, mbps))
    if convert_ms:
        print("  変換    中央 {:.2f}ms  最大 {:.2f}ms".format(statistics.median(convert_ms), max(convert_ms)))
    if write_ms:
        print("  書き込み 中央 {:.2f}ms  最大 {:.2f}ms".format(statistics.median(write_ms), max(write_ms)))
    print("  CPU  python {:.2f}秒   ffmpeg {:.2f}秒   合計 {:.2f}秒 = コア {:.0f}%".format(
        py_cpu, ff_cpu, total, total / elapsed * 100))


if __name__ == "__main__":
    main()
