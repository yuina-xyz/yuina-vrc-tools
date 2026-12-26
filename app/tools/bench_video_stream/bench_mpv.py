"""mpv に描かせた窓を WGC で取り込めるかを測る(doc_v2/standard_plugins/video_stream/README.md §4)。

  mpv(見えない所に置いた窓・復号と描画は mpv)-> WGC -> 取り込みの土台(面積平均・NV12)-> ここで受け取る

測るもの:
  hide    隠し方ごとに、絵が届くか・何 fps 届くか・中身が黒くないか・mpv が描画を落としていないか
  seek    シーク・一時停止・再開を頼んでから、取り込んだ絵が変わる(止まる・動き出す)までの時間
  sync    音(mpv.exe のプロセスループバック)と絵(WGC)が Python に届く時刻の差
  camera  mpv に DirectShow のカメラを開かせ、最初の1枚までの時間と fps

    $env:BENCH_MPV = "C:\\tools\\mpv\\mpv.exe"
    $env:BENCH_FFMPEG = "...\\ffmpeg.exe"          # 試験用の動画を作るのに使う(1回だけ)
    python bench_mpv.py hide --seconds 5
    python bench_mpv.py seek --hide offscreen --trials 10
    python bench_mpv.py sync --hide offscreen --seconds 20
    python bench_mpv.py camera --camera "HD Webcam" --hide offscreen --seconds 10

mpv へ渡したい引数は `--mpv-arg=--audio-device=wasapi/{...}` のように足す(何回でも)。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "video_stream"
sys.path.insert(0, str(PLUGIN))

import wgc  # noqa: E402

MARK = "yuina-bench-mpv"
HIDES = ("visible", "offscreen", "far", "bottom", "transparent", "cloak", "minimized")
Y_MID = 125                                   # limited range の黒(16)と白(235)の間

user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
HWND = wintypes.HWND
user32.SetWindowPos.argtypes = [HWND, HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
user32.GetWindowLongPtrW.argtypes = [HWND, ctypes.c_int]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetWindowLongPtrW.argtypes = [HWND, ctypes.c_int, ctypes.c_ssize_t]
user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.SetLayeredWindowAttributes.argtypes = [HWND, wintypes.DWORD, wintypes.BYTE, wintypes.DWORD]
user32.ShowWindow.argtypes = [HWND, ctypes.c_int]
user32.IsWindowVisible.argtypes = [HWND]
user32.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetClassNameW.argtypes = [HWND, wintypes.LPWSTR, ctypes.c_int]
dwmapi.DwmSetWindowAttribute.argtypes = [HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
_WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, HWND, wintypes.LPARAM)

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x20
WS_EX_TOOLWINDOW = 0x80
WS_EX_LAYERED = 0x80000
WS_EX_APPWINDOW = 0x40000
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x1, 0x2, 0x4, 0x10, 0x20
HWND_TOP, HWND_BOTTOM = 0, 1
SW_HIDE, SW_SHOWNOACTIVATE, SW_SHOWMINNOACTIVE = 0, 4, 7
LWA_ALPHA = 0x2
DWMWA_CLOAK = 13
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN = 76, 77, 78


def tool(env: str, name: str, given: str) -> str:
    return given or os.environ.get(env, name)


# ---- 試験用の動画 ----

def media(ffmpeg: str, kind: str, size: tuple) -> str:
    """試験用の動画を作って返す。作ったものは %TEMP% に残して使い回す。"""
    w, h = size
    out = Path(tempfile.gettempdir()) / "bench_mpv" / ("%s_%dx%d.mp4" % (kind, w, h))
    if out.exists():
        return str(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    s = "s=%dx%d:r=60" % (w, h)
    if kind == "motion":       # 絶えず動く絵(隠し方ごとの fps を見る)
        inputs = ["-f", "lavfi", "-i", "testsrc2=%s:d=10" % s]
        graph = []
    elif kind == "seek":       # 0〜10秒は暗く、10〜20秒は明るい。隅の小窓は絶えず動く
        inputs = ["-f", "lavfi", "-i", "color=c=0x303030:%s:d=10" % s,
                  "-f", "lavfi", "-i", "color=c=0xD0D0D0:%s:d=10" % s,
                  "-f", "lavfi", "-i", "testsrc2=s=192x108:r=60:d=20"]
        graph = ["-filter_complex", "[0][1]concat=n=2:v=1[bg];[bg][2]overlay=16:16"]
    elif kind == "sync":       # 毎秒の頭 100ms だけ、画面を白くして 1kHz を鳴らす
        inputs = ["-f", "lavfi", "-i",
                  "color=c=black:%s:d=20,drawbox=c=white:t=fill:enable='lt(mod(t,1),0.1)'" % s,
                  "-f", "lavfi", "-i",
                  "aevalsrc=exprs='if(lt(mod(t,1),0.1),0.5*sin(2*PI*1000*t),0)':s=48000:d=20"]
        graph = ["-ac", "2", "-c:a", "aac", "-b:a", "192k"]
    else:
        raise ValueError(kind)
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs, *graph,
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "60", str(out)]
    print("試験用の動画を作ります:", out)
    subprocess.run(args, check=True)
    return str(out)


# ---- mpv ----

class Ipc:
    """mpv の JSON IPC(名前付きパイプ)。同期ハンドルは読みと書きが直列になるので、
    コマンド用とイベント用で接続を分ける。"""

    def __init__(self, name: str, timeout_s: float = 10.0) -> None:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                self._f = open(name, "r+b", buffering=0)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        self._buf = b""
        self._id = 0

    def line(self) -> dict:
        while b"\n" not in self._buf:
            chunk = self._f.read(65536)
            if not chunk:
                raise EOFError("mpv closed the pipe")
            self._buf += chunk
        raw, self._buf = self._buf.split(b"\n", 1)
        return json.loads(raw)

    def command(self, *args) -> dict:
        self._id += 1
        rid = self._id
        self._f.write(json.dumps({"command": list(args), "request_id": rid}).encode("utf-8") + b"\n")
        while True:
            msg = self.line()
            if msg.get("request_id") == rid:
                return msg

    def get(self, prop: str):
        msg = self.command("get_property", prop)
        return msg.get("data") if msg.get("error") == "success" else None

    def close(self) -> None:
        try:
            self._f.close()
        except OSError:
            pass


class Mpv:
    def __init__(self, exe: str, source: str, size: tuple, extra: list, loop: bool = True) -> None:
        self.pipe = r"\\.\pipe\bench_mpv_%d" % os.getpid()
        args = [exe, source, "--force-window=immediate", "--border=no", "--title=" + MARK,
                "--geometry=%dx%d+100+100" % size, "--keepaspect-window=no", "--hidpi-window-scale=no",
                "--no-osc", "--osd-level=0", "--no-input-default-bindings", "--input-vo-keyboard=no",
                "--cursor-autohide=always", "--taskbar-progress=no", "--snap-window=no",
                "--hwdec=auto-safe", "--keep-open=yes", "--idle=yes", "--msg-level=all=warn",
                "--input-ipc-server=" + self.pipe]
        if loop:
            args.append("--loop-file=inf")
        args += extra
        self.started = time.perf_counter()
        self.proc = subprocess.Popen(args, stdin=subprocess.DEVNULL)
        self.cmd = Ipc(self.pipe)
        self.cmd.command("disable_event", "all")
        self.events: list = []                  # (時刻, イベント)
        self._ev = Ipc(self.pipe)
        threading.Thread(target=self._read_events, daemon=True).start()
        self.hwnd = self._find_window()
        self.window_at = time.perf_counter()

    def _read_events(self) -> None:
        try:
            while True:
                msg = self._ev.line()
                if "event" in msg:
                    self.events.append((time.perf_counter(), msg))
        except (EOFError, OSError, ValueError):
            pass

    def _find_window(self, timeout_s: float = 10.0) -> int:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            found = []

            def cb(hwnd, _lp, found=found):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == self.proc.pid and user32.IsWindowVisible(hwnd):
                    name = ctypes.create_unicode_buffer(64)
                    user32.GetClassNameW(hwnd, name, 64)
                    if name.value == "mpv":
                        found.append(hwnd)
                return 1

            user32.EnumWindows(_WNDENUMPROC(cb), 0)
            if found:
                return int(found[0])
            time.sleep(0.05)
        raise RuntimeError("mpv の窓が見つかりません")

    def event_after(self, name: str, since: float):
        for t, msg in list(self.events):
            if t >= since and msg.get("event") == name:
                return t, msg
        return None

    def close(self) -> None:
        try:
            self.cmd.command("quit")
        except (EOFError, OSError, ValueError):
            pass
        self.cmd.close()
        self._ev.close()
        try:
            self.proc.wait(3)
        except subprocess.TimeoutExpired:
            self.proc.kill()


# ---- 窓の隠し方 ----

def exstyle(hwnd: int, add: int = 0, remove: int = 0) -> None:
    cur = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, (cur | add) & ~remove)
    user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)


def to_toolwindow(hwnd: int) -> None:
    """タスクバーから外す。出したままでは反映されないので、一度隠して出し直す。"""
    user32.ShowWindow(hwnd, SW_HIDE)
    exstyle(hwnd, add=WS_EX_TOOLWINDOW, remove=WS_EX_APPWINDOW)
    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)


def cloak(hwnd: int, on: bool) -> int:
    val = ctypes.c_int(1 if on else 0)
    return dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_CLOAK, ctypes.byref(val), ctypes.sizeof(val)) & 0xFFFFFFFF


def place(hwnd: int, size: tuple, how: str) -> str:
    """隠し方を1つ当てる。前の隠し方は先に戻す。うまく当たらなかったときは理由を返す。"""
    w, h = size
    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
    cloak(hwnd, False)
    exstyle(hwnd, remove=WS_EX_LAYERED | WS_EX_TRANSPARENT)
    user32.SetWindowPos(hwnd, HWND_TOP, 100, 100, w, h, SWP_NOACTIVATE)
    note = ""
    if how == "offscreen":     # 仮想画面の右の外
        x = user32.GetSystemMetrics(SM_XVIRTUALSCREEN) + user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) + 100
        y = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        user32.SetWindowPos(hwnd, None, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
    elif how == "far":         # Edge の起動と同じ -32000(最小化した窓の置き場と同じ座標)
        user32.SetWindowPos(hwnd, None, -32000, -32000, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
    elif how == "bottom":      # 画面の上に置いたまま、いちばん奥へ。何かに覆われていないと見える
        user32.SetWindowPos(hwnd, HWND_BOTTOM, 100, 100, w, h, SWP_NOACTIVATE)
    elif how == "transparent":  # ほぼ透明(1/255)にし、クリックも素通しにする
        exstyle(hwnd, add=WS_EX_LAYERED | WS_EX_TRANSPARENT)
        if not user32.SetLayeredWindowAttributes(hwnd, 0, 1, LWA_ALPHA):
            note = "SetLayeredWindowAttributes failed (%d)" % ctypes.get_last_error()
    elif how == "cloak":
        hr = cloak(hwnd, True)
        if hr:
            note = "DWMWA_CLOAK failed 0x%08X(別プロセスの窓には効かない)" % hr
    elif how == "minimized":
        user32.ShowWindow(hwnd, SW_SHOWMINNOACTIVE)
    return note


# ---- 取り込み ----

class Reader:
    """取り込んだ絵を受け取り続け、(受け取った時刻, Y の平均)を並べる。"""

    def __init__(self, hwnd: int, size: tuple, fps: int) -> None:
        import numpy as np
        self._np = np
        self.samples: list = []
        self.cap = wgc.Capture(hwnd, [wgc.StreamSpec(size[0], size[1], wgc.FMT_NV12)],
                               target_kind=wgc.TARGET_WINDOW, fps=fps, cursor=False)
        self.cap.start()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        np = self._np
        while not self._stop.is_set():
            frame = self.cap.read_latest(0, timeout_ms=200)
            if frame is None:
                continue
            with frame:
                y = np.frombuffer(frame.buffer(), np.uint8, count=frame.stride * frame.height)
                mean = float(y[::61].mean())
            self.samples.append((time.perf_counter(), mean))

    def between(self, t0: float, t1: float) -> list:
        return [s for s in list(self.samples) if t0 <= s[0] < t1]

    def wait_for(self, since: float, test, timeout_s: float = 5.0):
        """since 以降に test(Y の平均) が真になった最初の1枚の時刻。来なければ None。"""
        deadline = time.perf_counter() + timeout_s
        seen = 0
        while time.perf_counter() < deadline:
            samples = list(self.samples)
            for t, y in samples[seen:]:
                if t >= since and test(y):
                    return t
            seen = len(samples)
            time.sleep(0.002)
        return None

    def close(self) -> None:
        self._stop.set()
        self._thread.join(1.0)
        self.cap.stop()
        self.cap.close()


def ms(v) -> str:
    return "  --  " if v is None else "%6.0f" % (v * 1000)


def spread(values: list) -> str:
    if not values:
        return "(値なし)"
    return "中央 %.0fms / 最小 %.0fms / 最大 %.0fms(%d回)" % (
        statistics.median(values) * 1000, min(values) * 1000, max(values) * 1000, len(values))


# ---- 測るもの ----

def run_hide(args, mpv_exe: str, size: tuple) -> None:
    source = args.file or media(tool("BENCH_FFMPEG", "ffmpeg", ""), "motion", size)
    player = Mpv(mpv_exe, source, size, args.mpv_arg)
    reader = None
    try:
        if args.toolwindow:
            to_toolwindow(player.hwnd)
        reader = Reader(player.hwnd, size, args.fps)
        print("mpv の窓 0x%X / 出力 %dx%d / %dfps / %.0f秒ずつ" % (player.hwnd, size[0], size[1], args.fps, args.seconds))
        print("\n%-12s %8s %8s %8s %8s %10s  %s" % ("隠し方", "届いた", "描いた", "Yの平均", "mpv落とし", "mpv表示fps", "備考"))
        for how in (args.hide.split(",") if args.hide else HIDES):
            note = place(player.hwnd, size, how)
            time.sleep(1.0)                      # 当てた直後の揺れを外す
            drop0 = player.cmd.get("frame-drop-count") or 0
            st0 = reader.cap.stats()
            t0 = time.perf_counter()
            time.sleep(args.seconds)
            t1 = time.perf_counter()
            st1 = reader.cap.stats()
            drop1 = player.cmd.get("frame-drop-count") or 0
            got = reader.between(t0, t1)
            dur = t1 - t0
            ymean = statistics.mean(y for _, y in got) if got else float("nan")
            print("%-12s %7.1f %8.1f %8.1f %8d %10s  %s" % (
                how, len(got) / dur, (st1.rendered - st0.rendered) / dur, ymean, drop1 - drop0,
                player.cmd.get("estimated-display-fps") or "-", note))
        print("\n届いた = Python が受け取った fps。Y の平均が 16 前後なら黒い絵しか来ていない。")
    finally:
        if reader:
            reader.close()
        player.close()


def run_seek(args, mpv_exe: str, size: tuple) -> None:
    source = media(tool("BENCH_FFMPEG", "ffmpeg", ""), "seek", size)
    player = Mpv(mpv_exe, source, size, args.mpv_arg + ["--start=2"])
    reader = None
    bright, dark = (lambda y: y >= Y_MID), (lambda y: y < Y_MID)
    try:
        if args.toolwindow:
            to_toolwindow(player.hwnd)
        note = place(player.hwnd, size, args.hide)
        reader = Reader(player.hwnd, size, args.fps)
        if not reader.wait_for(0, dark, 5.0):
            print("絵が届きません(隠し方: %s %s)" % (args.hide, note))
            return
        seek_play, seek_restart, seek_pause = [], [], []
        pause_frames, resume = [], []
        for _ in range(args.trials):
            for pos, want in ((12, bright), (2, dark)):
                t0 = time.perf_counter()
                player.cmd.command("seek", pos, "absolute")
                hit = reader.wait_for(t0, want)
                ev = player.event_after("playback-restart", t0)
                seek_play.append(hit - t0 if hit else None)
                seek_restart.append(ev[0] - t0 if ev else None)
                time.sleep(0.5)
            # 一時停止: 止めたあとに何枚来るか・止めたままシークしたとき・再開したとき
            player.cmd.command("set_property", "pause", True)
            t0 = time.perf_counter()
            time.sleep(1.0)
            pause_frames.append(len(reader.between(t0 + 0.2, t0 + 1.0)))
            t0 = time.perf_counter()
            player.cmd.command("seek", 12, "absolute")
            hit = reader.wait_for(t0, bright, 3.0)
            seek_pause.append(hit - t0 if hit else None)
            t0 = time.perf_counter()
            player.cmd.command("set_property", "pause", False)
            time.sleep(0.05)
            hit = reader.wait_for(t0 + 0.05, lambda _y: True, 3.0)
            resume.append(hit - t0 if hit else None)
            player.cmd.command("seek", 2, "absolute")
            reader.wait_for(time.perf_counter(), dark, 3.0)
            time.sleep(0.5)

        def ok(values):
            return [v for v in values if v is not None]

        print("隠し方: %s %s / %d回" % (args.hide, note, args.trials))
        print("シーク(再生中)→ 取り込んだ絵が変わるまで : %s" % spread(ok(seek_play)))
        print("シーク(再生中)→ mpv の playback-restart  : %s" % spread(ok(seek_restart)))
        print("シーク(一時停止中)→ 絵が変わるまで        : %s  来なかった %d回"
              % (spread(ok(seek_pause)), seek_pause.count(None)))
        print("再開 → 次の1枚が届くまで                  : %s  来なかった %d回"
              % (spread(ok(resume)), resume.count(None)))
        print("一時停止中(0.2〜1秒)に届いた枚数           : %s" % pause_frames)
        print("\n比べる相手: いまの作りは FFmpeg を入れ直すので 0.3〜1秒(behaviour_source.md §3.1)。")
    finally:
        if reader:
            reader.close()
        player.close()


def run_sync(args, mpv_exe: str, size: tuple) -> None:
    import numpy as np
    import appaudio
    reason = appaudio.supported()
    if reason:
        print("アプリの音を取り込めません:", reason)
        return
    source = media(tool("BENCH_FFMPEG", "ffmpeg", ""), "sync", size)
    player = Mpv(mpv_exe, source, size, args.mpv_arg)
    reader = None
    peaks: list = []                              # (10ms の終わりの時刻, 振幅の最大)
    chunk = 480

    def on_block(raw: bytes, frames: int) -> None:
        end = time.perf_counter()
        pcm = np.frombuffer(raw, np.float32).reshape(-1, 2)
        for i in range(0, len(pcm), chunk):
            part = pcm[i:i + chunk]
            if len(part):
                peaks.append((end - (len(pcm) - (i + len(part))) / 48000.0, float(np.abs(part).max())))

    try:
        if args.toolwindow:
            to_toolwindow(player.hwnd)
        note = place(player.hwnd, size, args.hide)
        reader = Reader(player.hwnd, size, args.fps)
        cap = appaudio.Capture(lambda: appaudio.pid_of_window(player.hwnd), on_block=on_block)
        t0 = time.perf_counter()
        time.sleep(args.seconds)
        t1 = time.perf_counter()
        error, detail = cap.error, cap.detail
        cap.close()
        # しきい値は最大の振幅に対する割合で決める。mpv の音量(3乗の曲線)で大きさが変わるため
        top = max((v for _, v in peaks), default=0.0)
        audio_on, loud = [], False
        for t, v in peaks:
            if not loud and v > top * 0.5:
                audio_on.append(t)
            loud = v > top * 0.1 if loud else v > top * 0.5
        if error or top == 0.0:
            print("音が取れていません: %r %s(最大の振幅 %.3f)" % (error, detail, top))
        frames = reader.between(t0, t1)
        video_on = [t for (tp, yp), (t, y) in zip(frames, frames[1:], strict=False) if yp < Y_MID <= y]
        pairs = []
        for v in video_on:
            near = [a for a in audio_on if abs(v - a) < 0.5]
            if near:
                pairs.append(v - min(near, key=lambda a: abs(v - a)))
        print("隠し方: %s %s / 絵の立ち上がり %d回・音の立ち上がり %d回・組 %d"
              % (args.hide, note, len(video_on), len([a for a in audio_on if t0 <= a < t1]), len(pairs)))
        print("絵 − 音(正なら絵が遅れて届く): %s" % spread(pairs))
        print("\n絵の側は WGC のステージング2枚ぶんを含む。音の側はブロックの届いた時刻から戻して数える。")
    finally:
        if reader:
            reader.close()
        player.close()


def run_camera(args, mpv_exe: str, size: tuple) -> None:
    if not args.camera:
        print("--camera にカメラの名前(DirectShow の一覧の名前)を渡してください")
        return
    lavf = ["--demuxer-lavf-o=" + args.camera_opts] if args.camera_opts else []
    fast = ["--profile=low-latency", "--untimed"] if args.low_latency else []
    extra = [*fast, *lavf, *args.mpv_arg]
    player = Mpv(mpv_exe, "av://dshow:video=" + args.camera, size, extra, loop=False)
    reader = None
    try:
        if args.toolwindow:
            to_toolwindow(player.hwnd)
        note = place(player.hwnd, size, args.hide)
        reader = Reader(player.hwnd, size, args.fps)
        opened = None
        deadline = time.perf_counter() + 10.0
        while time.perf_counter() < deadline and opened is None:
            opened = player.event_after("playback-restart", player.started)
            ended = player.event_after("end-file", player.started)
            if ended and opened is None:
                print("カメラを開けませんでした:", ended[1])
                return
            time.sleep(0.02)
        if opened is None:
            print("10秒待ってもカメラの絵が始まりません")
            return
        first = reader.wait_for(opened[0], lambda _y: True, 5.0)
        t0 = time.perf_counter()
        time.sleep(args.seconds)
        got = reader.between(t0, time.perf_counter())
        print("隠し方: %s %s / 低遅延: %s" % (args.hide, note, "入" if args.low_latency else "切"))
        print("起動 → 窓                : %sms" % ms(player.window_at - player.started))
        print("起動 → カメラの絵が始まる  : %sms" % ms(opened[0] - player.started))
        print("起動 → 最初の1枚が届く     : %sms" % ms(first - player.started if first else None))
        print("届いた fps               : %.1f" % (len(got) / args.seconds))
        print("mpv の入力 fps           : %s / 大きさ %s" % (
            player.cmd.get("estimated-vf-fps"), (player.cmd.get("video-params") or {}).get("w")))
        print("\n比べる相手: いまの作りは OpenCV(Media Foundation → DirectShow)で最初の1枚を最大4秒待つ"
              "(behaviour_source.md §2)。")
    finally:
        if reader:
            reader.close()
        player.close()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("hide", "seek", "sync", "camera"))
    ap.add_argument("--mpv", default="", help="mpv.exe(省略時は $env:BENCH_MPV か PATH)")
    ap.add_argument("--hide", default="", help="隠し方(%s)。hide ではカンマ区切りで複数" % "/".join(HIDES))
    ap.add_argument("--size", default="1920x1080", help="mpv の窓と取り込みの出力の大きさ")
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--seconds", type=float, default=5.0)
    ap.add_argument("--trials", type=int, default=10)
    ap.add_argument("--file", default="", help="hide で使う動画(省略時は試験用の動く絵)")
    ap.add_argument("--camera", default="")
    ap.add_argument("--camera-opts", default="", help="例: video_size=1280x720,framerate=30,vcodec=mjpeg")
    ap.add_argument("--no-low-latency", dest="low_latency", action="store_false",
                    help="camera で --profile=low-latency --untimed を付けない")
    ap.add_argument("--no-toolwindow", dest="toolwindow", action="store_false",
                    help="タスクバーから外さない")
    ap.add_argument("--mpv-arg", action="append", default=[])
    args = ap.parse_args()
    if args.what != "hide" and not args.hide:
        args.hide = "offscreen"
    for how in args.hide.split(",") if args.hide else ():
        if how not in HIDES:
            ap.error("隠し方が違います: %s" % how)

    wgc.set_dpi_aware()
    reason = wgc.available()
    if reason:
        print("取り込みが使えません:", reason)
        return 1
    w, h = (int(v) & ~1 for v in args.size.lower().split("x", 1))
    mpv_exe = tool("BENCH_MPV", "mpv", args.mpv)
    {"hide": run_hide, "seek": run_seek, "sync": run_sync, "camera": run_camera}[args.what](
        args, mpv_exe, (w, h))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
