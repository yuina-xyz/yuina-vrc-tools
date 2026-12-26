"""取り込みの上限と、配信用の間隔調整を実機で測る(doc_v2/standard_plugins/video_stream/measurements.md §13)。

  動く窓(自前の Tk)─ WGC(MinUpdateInterval で上限)─ 全フレームを NV12 化
                                  └─ 目盛りごとに read_tick() ─ 選んだ1枚だけ読み戻す

渡し役と同じ刻み方(目盛りは配信フレーム率の等間隔で動かさない・待ちの刻みは 1ms)で
read_tick() を呼び、新しい絵・繰り返し・捨てた枚数を数える。

出す数字:
  - 届いた・変換した枚数/秒と、上限を MinUpdateInterval でかけているか
  - WGC の時刻(SystemRelativeTime)と QPC の差(変換し終えるまでの遅れ)と、時刻の間隔
  - 目盛りごとの 新しい絵 / 繰り返し / 捨てた / 保留の上限で出した / 遅らせ量

    python bench_pacing.py --fps 60 --seconds 10                   # Tk の窓(描き替えは不揃い)
    python bench_pacing.py --fps 60 --mpv 60 --seconds 10          # mpv が vsync ごとに1枚描く窓
    python bench_pacing.py --fps 60 --mpv 60 --cap-fps 60          # 上限をぎりぎりにしたとき

`--mpv` は `$env:BENCH_MPV`(無ければ本体のキャッシュの mpv.exe)を使う。
"""

from __future__ import annotations

import argparse
import ctypes
import os
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "video_stream"
sys.path.insert(0, str(PLUGIN))

import wgc  # noqa: E402

FREQ = ctypes.c_int64()
ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(FREQ))


def qpc() -> int:
    v = ctypes.c_int64()
    ctypes.windll.kernel32.QueryPerformanceCounter(ctypes.byref(v))
    return v.value


def ms(ticks: float) -> float:
    return ticks * 1000.0 / FREQ.value


class Anim:
    """動き続ける小さな窓。`fps` が 0 なら描けるだけ描く(画面のリフレッシュごとに中身が変わる)。"""

    def __init__(self, fps: int, size=(640, 360)) -> None:
        import tkinter as tk
        self.tk = tk.Tk()
        self.tk.title("bench_pacing")
        self.tk.geometry("%dx%d+40+40" % size)
        self.tk.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.tk, width=size[0], height=size[1], bg="#202020", highlightthickness=0)
        self.canvas.pack()
        self.box = self.canvas.create_rectangle(0, 140, 80, 220, fill="#e0a040", outline="")
        self.text = self.canvas.create_text(320, 60, fill="#ffffff", font=("Consolas", 28))
        self.size = size
        self.n = 0
        self.period_ms = int(1000 / fps) if fps else 1
        self.tk.update()
        self.hwnd = int(self.tk.wm_frame(), 16)

    def step(self) -> None:
        self.n += 1
        x = (self.n * 7) % (self.size[0] - 80)
        self.canvas.coords(self.box, x, 140, x + 80, 220)
        self.canvas.itemconfigure(self.text, text=str(self.n))
        self.tk.after(self.period_ms, self.step)

    def run(self, until: threading.Event) -> None:
        self.tk.after(1, self.step)

        def poll():
            if until.is_set():
                self.tk.destroy()
            else:
                self.tk.after(50, poll)
        self.tk.after(50, poll)
        self.tk.mainloop()


def mpv_exe() -> str:
    env = os.environ.get("BENCH_MPV")
    if env:
        return env
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), "YuinaVrcTools", "cache", "video_stream", "bin", "mpv.exe")


def window_of(pid: int, timeout_s: float = 10.0) -> int:
    """そのプロセスの見えている最上位の窓。"""
    user32 = ctypes.windll.user32
    proto = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
    limit = time.monotonic() + timeout_s
    while time.monotonic() < limit:
        found = []

        def cb(hwnd, _lp, found=found):
            owner = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
                found.append(hwnd)
            return 1
        user32.EnumWindows(proto(cb), 0)
        if found:
            return found[0]
        time.sleep(0.1)
    return 0


def start_mpv(rate: int, sync: str = "display-resample"):
    """testsrc2 を `rate` fps で出す。既定は画面のリフレッシュに合わせる(display-resample)ので、
    元が画面と同じ速さなら vsync ごとに必ず1枚変わる。`sync="audio"` は mpv の既定の出し方で、
    元のフレーム率でだけ描き替える(24fps の動画を再生している窓と同じ)。"""
    args = [mpv_exe(), "--no-config", "--really-quiet", "--force-window=yes", "--geometry=640x360+40+40",
            "--ontop", "--no-border", "--video-sync=" + sync, "--loop-file=inf",
            "av://lavfi:testsrc2=size=640x360:rate=%d" % rate]
    proc = subprocess.Popen(args)
    hwnd = window_of(proc.pid)
    if not hwnd:
        proc.kill()
        sys.exit("mpv の窓が見つからない")
    time.sleep(1.0)
    return proc, hwnd


def measure(args, hwnd: int, done: threading.Event, out: dict) -> None:
    try:
        if args.cap_fps:
            wgc.max_capture_fps = lambda fps: float(args.cap_fps)   # 上限を変えて比べる
        size = (args.width, args.height)
        if args.monitor:
            target, kind = wgc.list_monitors()[0].handle, wgc.TARGET_MONITOR   # 画面全体(窓は動かし続ける)
        else:
            target, kind = hwnd, wgc.TARGET_WINDOW
        cap = wgc.Capture(target, [wgc.StreamSpec(size[0], size[1], wgc.FMT_NV12)],
                          target_kind=kind, crop_client_area=False, cursor=False, fps=args.fps)
        cap.start()
        time.sleep(1.0)                                     # 落ち着くまで

        # 1) 時刻: 間隔調整を通さずに届いた順に読む
        lat, gaps, last_ts = [], [], None
        t_end = time.monotonic() + 2.0
        while time.monotonic() < t_end:
            frame = cap.read_latest(0, timeout_ms=200)
            if frame is None:
                continue
            lat.append(ms(frame.arrived - frame.ts))
            if last_ts is not None:
                gaps.append(ms(frame.ts - last_ts))
            last_ts = frame.ts
            frame.release()
        out["lat"] = lat
        out["gaps"] = gaps
        refresh = statistics.median([g for g in gaps if g > 1.0]) if gaps else 0.0
        out["refresh"] = refresh
        out["gap_steps"] = {}
        for g in gaps:
            k = int(round(g / refresh)) if refresh else -1
            out["gap_steps"][k] = out["gap_steps"].get(k, 0) + 1

        # 2) 取り込みの速さ
        s0, t0 = cap.stats(), time.monotonic()
        time.sleep(2.0)
        s1, t1 = cap.stats(), time.monotonic()
        out["arrive_fps"] = (s1.arrived - s0.arrived) / (t1 - t0)
        out["render_fps"] = (s1.rendered - s0.rendered) / (t1 - t0)
        out["capped"] = s1.capped - s0.capped
        out["min_update"] = s1.min_update
        out["max_fps"] = cap.max_fps

        # 3) 渡し役と同じ刻みで read_tick
        interval = 1.0 / args.fps
        held = None
        kinds = {"new": 0, "repeat": 0, "closed": 0, "stopped": 0}
        late_max = 0.0
        p0 = cap.stats().pace
        grid = time.monotonic() + interval
        t_end = grid + args.seconds
        while grid < t_end:
            wait = grid - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            late = time.monotonic() - grid
            late_max = max(late_max, late)
            kind, frame = cap.read_tick(late)
            kinds[kind] += 1
            if frame is not None:
                if held is not None:
                    held.release()
                held = frame
            grid += interval
        if held is not None:
            held.release()
        p1 = cap.stats().pace
        out["kinds"] = kinds
        out["late_max"] = late_max * 1000
        out["pace"] = {k: p1[k] - p0[k] for k in ("ticks", "sent", "repeats", "skipped", "forced", "moves", "jumps")}
        out["pace_now"] = {k: p1[k] for k in ("delay_us", "lat_min_us", "lat_max_us", "read_max_us")}
        s2 = cap.stats()
        out["readback_waits"], out["readback_failed"] = s2.readback_waits, s2.readback_failed
        cap.stop()
        cap.close()
    except Exception as e:  # noqa: BLE001
        out["error"] = repr(e)
    finally:
        done.set()


def spread(values: list) -> str:
    if not values:
        return "-"
    v = sorted(values)
    return "min %.2f / p50 %.2f / p99 %.2f / max %.2f" % (
        v[0], statistics.median(v), v[min(len(v) - 1, int(len(v) * 0.99))], v[-1])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fps", type=int, default=60, help="配信フレーム率(目盛り)")
    ap.add_argument("--anim", type=int, default=0, help="窓を描き替える速さ。0 は描けるだけ")
    ap.add_argument("--cap-fps", type=float, default=0, help="取り込みの上限を変える(既定は max(fps,60)x1.5)")
    ap.add_argument("--monitor", action="store_true", help="窓ではなく画面全体を取り込む")
    ap.add_argument("--mpv", type=int, default=0, help="mpv の testsrc2 をこの fps で出して取り込む(Tk の代わり)")
    ap.add_argument("--sync", default="display-resample", help="mpv の --video-sync(audio で元のフレーム率だけ描く)")
    ap.add_argument("--seconds", type=float, default=10)
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    args = ap.parse_args()

    wgc.set_dpi_aware()
    reason = wgc.available()
    if reason:
        sys.exit("WGC: " + reason)
    ctypes.windll.winmm.timeBeginPeriod(1)                  # 渡し役と同じ(rawpipe.timer_resolution)
    done, out = threading.Event(), {}
    if args.mpv:
        proc, hwnd = start_mpv(args.mpv, args.sync)
        try:
            measure(args, hwnd, done, out)
        finally:
            proc.kill()
    else:
        anim = Anim(args.anim)
        threading.Thread(target=measure, args=(args, anim.hwnd, done, out), daemon=True).start()
        anim.run(done)
    ctypes.windll.winmm.timeEndPeriod(1)
    if "error" in out:
        sys.exit(out["error"])

    print("配信 %d fps・取り込みの上限 %.0f fps(%s)" % (
        args.fps, out["max_fps"], "MinUpdateInterval" if out["min_update"] else "自前で捨てる"))
    print("届いた %.1f /秒・変換した %.1f /秒・自前の上限で捨てた %d" % (
        out["arrive_fps"], out["render_fps"], out["capped"]))
    print("WGC の時刻 -> 変換し終えるまで(ms): " + spread(out["lat"]))
    print("WGC の時刻の間隔(ms):              " + spread(out["gaps"]))
    steps = ", ".join("%d枚ぶん %d" % (k, v) for k, v in sorted(out["gap_steps"].items()))
    seq = "".join(str(int(round(g / out["refresh"]))) if out["refresh"] else "?" for g in out["gaps"][:120])
    print("  並び(先頭120): " + seq)
    print("  リフレッシュ %.2f ms の何枚ぶんか: %s" % (out["refresh"], steps))
    p, now = out["pace"], out["pace_now"]
    print("目盛り %d: 新しい絵 %d / 繰り返し %d / 捨てた %d / 保留の上限で出した %d / 選び直し 空き %d・またぎ %d" % (
        p["ticks"], p["sent"], p["repeats"], p["skipped"], p["forced"], p["moves"], p["jumps"]))
    print("遅らせ量 %.1f ms・遅れ %.1f〜%.1f ms・読み戻しの最大 %.1f ms・呼ぶのが遅れた最大 %.1f ms" % (
        now["delay_us"] / 1000, now["lat_min_us"] / 1000, now["lat_max_us"] / 1000,
        now["read_max_us"] / 1000, out["late_max"]))
    print("読み戻しで GPU を待った %d・あきらめた %d" % (out["readback_waits"], out["readback_failed"]))


if __name__ == "__main__":
    main()
