"""mpv に動画ファイルとカメラを描かせる(doc_v2/standard_plugins/video_stream/behaviour_source.md)。

    mpv.exe(枠なしの窓・画面の外)──> 取り込みの土台(WGC・窓・切り出しなし)──> 渡し役 / 表示役
       └ JSON IPC(名前付きパイプ): 再生・一時停止・位置・長さ

**窓は動画(カメラ)の表示サイズちょうどで、仮想画面の右の外に置く。** 配信サイズか画面1枚より大きいときだけ、
縦横比を保ってそこへ収める(その分は mpv が縮める)。それ以外の縮小とはめ込みは取り込みのシェーダが行う
(behaviour_source.md §1.1)。大きさは mpv に決めさせず(画面より大きいと縮めてしまう)、
`video-reconfig` のたびに外から合わせる。
画面の外でも WGC は 60fps で絵を出す(measurements.md §12.1)。最小化すると絵が来ないので、
最小化はしない。タスクバーにも出さない。
操作はコマンド用とイベント用の2本の接続で行う(同期のパイプは読みと書きが直列になるため)。
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from ctypes import wintypes
from pathlib import Path

MPV_REL = Path("bin") / "mpv.exe"
CREATE_NO_WINDOW = 0x08000000
WINDOW_WAIT_S = 10.0
LOG_KEEP = 200
TITLE = "yuina-video-stream-mpv"

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_HWND = wintypes.HWND
_user32.SetWindowPos.argtypes = [_HWND, _HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_uint]
_user32.GetWindowLongPtrW.argtypes = [_HWND, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [_HWND, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.ShowWindow.argtypes = [_HWND, ctypes.c_int]
_user32.IsWindow.argtypes = [_HWND]
_user32.MonitorFromWindow.argtypes = [_HWND, wintypes.DWORD]
_user32.MonitorFromWindow.restype = wintypes.HMONITOR
_user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
_user32.IsWindowVisible.argtypes = [_HWND]
_user32.GetWindowThreadProcessId.argtypes = [_HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.GetClassNameW.argtypes = [_HWND, wintypes.LPWSTR, ctypes.c_int]
_WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_int, _HWND, wintypes.LPARAM)
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x80, 0x40000
SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x4, 0x10, 0x20
SW_HIDE, SW_SHOWNOACTIVATE = 0, 4
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN = 76, 77, 78
MONITOR_DEFAULTTONEAREST = 2
FIRST_SIZE = (640, 360)                   # 動画の大きさが分かるまでの窓
HWDEC = {"auto": "auto-safe", "gpu": "auto", "cpu": "no"}


def _outside() -> tuple:
    """仮想画面(全部の画面を合わせた範囲)の右の外。"""
    x = _user32.GetSystemMetrics(SM_XVIRTUALSCREEN) + _user32.GetSystemMetrics(SM_CXVIRTUALSCREEN) + 100
    return x, _user32.GetSystemMetrics(SM_YVIRTUALSCREEN)


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


def _monitor_size(hwnd: int) -> tuple:
    """窓にいちばん近い画面の大きさ(実ピクセル)。窓は画面の外にあるので、仮想画面の右端の画面になる。"""
    mon = _user32.MonitorFromWindow(_HWND(hwnd), MONITOR_DEFAULTTONEAREST)
    info = _MonitorInfo()
    info.cbSize = ctypes.sizeof(info)
    if not mon or not _user32.GetMonitorInfoW(mon, ctypes.byref(info)):
        return 0, 0
    r = info.rcMonitor
    return r.right - r.left, r.bottom - r.top


def window_size(video_w: int, video_h: int, *limits) -> tuple:
    """動画の表示サイズに合わせた窓の大きさ。`limits`(配信サイズ・画面1枚の大きさ)のどれかを超えるときだけ、
    縦横比を保って全部の内側へ収める(その分は mpv が縮める・behaviour_source.md §1.1)。
    **配信サイズより大きく描いても、シェーダが縮めて捨てるだけ**なので、mpv の描画と取り込みを払わない。
    画面1枚より大きい窓は作れない(measurements.md §12.5)。0 の上限は無いものとして扱う。"""
    w, h = max(2, int(video_w)), max(2, int(video_h))
    mw = min([int(x[0]) for x in limits if int(x[0]) > 0] or [0])
    mh = min([int(x[1]) for x in limits if int(x[1]) > 0] or [0])
    if mw > 0 and mh > 0 and (w > mw or h > mh):
        k = min(mw / w, mh / h)
        w, h = int(w * k), int(h * k)
    return max(2, w & ~1), max(2, h & ~1)


def mpv_path(cache_dir) -> Path | None:
    """本体が取得した mpv。無ければ PATH のものを使う(開発中に手元で動かすため)。"""
    bundled = Path(cache_dir) / MPV_REL
    if bundled.is_file():
        return bundled
    found = shutil.which("mpv.exe")
    return Path(found) if found else None


def camera_url(name: str) -> str:
    return "av://dshow:video=" + name


def camera_options(cam: dict) -> list:
    """カメラに頼む大きさ・フレーム率・入力形式。**頼むだけ**で、出せなければカメラが返したものになる。"""
    lavf = ["video_size=" + cam["size"], "framerate=%d" % cam["fps"]]
    fmt = cam.get("input_format", "auto")
    if fmt == "mjpeg":
        lavf.append("vcodec=mjpeg")
    elif fmt != "auto":
        lavf.append("pixel_format=" + fmt)
    return ["--demuxer-lavf-o=" + ",".join(lavf), "--profile=low-latency", "--untimed"]


class _Pipe:
    def __init__(self, name: str, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                self.f = open(name, "r+b", buffering=0)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        self.buf = b""

    def line(self) -> dict:
        while b"\n" not in self.buf:
            chunk = self.f.read(65536)
            if not chunk:
                raise EOFError("mpv closed the pipe")
            self.buf += chunk
        raw, self.buf = self.buf.split(b"\n", 1)
        return json.loads(raw)

    def write(self, msg: dict) -> None:
        self.f.write(json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n")

    def close(self) -> None:
        try:
            self.f.close()
        except OSError:
            pass


class Mpv:
    """mpv のプロセス1つ。窓は動画の表示サイズで、画面の外に置く。"""

    def __init__(self, exe: str, args: list, limit: tuple = (0, 0)) -> None:
        self.exe = exe
        self.size = FIRST_SIZE
        self.limit = (int(limit[0]), int(limit[1]))     # 配信サイズ。窓はこれを超えない
        self.args = list(args)
        self.pipe_name = r"\\.\pipe\yuina_vs_mpv_%d_%d" % (os.getpid(), id(self))
        self.proc: subprocess.Popen | None = None
        self.hwnd = 0
        self.state = "idle"
        self.error = ""                               # 開けなかった理由(mpv が end-file で返したもの)
        self.command = ""
        self.log: deque = deque(maxlen=LOG_KEEP)
        self.restarted_at = 0.0                       # 最後に絵が出始めた時刻(playback-restart)
        self.video_size = (0, 0)                      # 動画の表示サイズ。video-reconfig で聞いて覚える
        self.hwdec = ""                               # 実際に使っている復号(hwdec-current)。"no" はソフトウェア
        self._cmd: _Pipe | None = None
        self._ev: _Pipe | None = None
        self._lock = threading.Lock()
        self._id = 0

    # ---- 出し入れ ----
    def start(self, source: str) -> bool:
        x, y = _outside()
        # 最初から画面の外に出す。窓を見つけてから動かすだけだと、その間だけ画面に見える
        argv = [self.exe, source, "--force-window=immediate", "--border=no", "--title=" + TITLE,
                "--geometry=+%d+%d" % (x, y), "--auto-window-resize=no", "--keepaspect-window=no",
                "--hidpi-window-scale=no",
                "--no-osc", "--osd-level=0", "--no-input-default-bindings", "--input-vo-keyboard=no",
                "--input-cursor=no", "--cursor-autohide=always", "--taskbar-progress=no",
                "--snap-window=no", "--keep-open=yes", "--idle=yes", "--msg-level=all=warn",
                "--config=no", "--input-ipc-server=" + self.pipe_name, *self.args]
        self.command = subprocess.list2cmdline(argv)
        self.state = "starting"
        try:
            self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW)
            threading.Thread(target=self._read_log, name="mpv-log", daemon=True).start()
            self._cmd = _Pipe(self.pipe_name, WINDOW_WAIT_S)
            self._cmd.write({"command": ["disable_event", "all"]})
            self._ev = _Pipe(self.pipe_name, WINDOW_WAIT_S)
            threading.Thread(target=self._read_events, name="mpv-events", daemon=True).start()
            self.hwnd = self._find_window()
        except (OSError, RuntimeError) as e:
            self._fail("mpv_failed", repr(e))
            self.close()
            return False
        self.hide()
        self.state = "running"
        self._fit_video()                   # 起動の途中で届いた video-reconfig は問い合わせられなかった
        return True

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if self._cmd is not None and proc is not None and proc.poll() is None:
            try:
                with self._lock:
                    self._cmd.write({"command": ["quit"]})
            except OSError:
                pass
        for pipe in (self._cmd, self._ev):
            if pipe is not None:
                pipe.close()
        if proc is not None:
            try:
                proc.wait(3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        if self.state != "error":
            self.state = "stopped"
        self.hwnd = 0

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.state == "running"

    @property
    def pid(self) -> int:
        return self.proc.pid if self.proc is not None else 0

    def log_tail(self, count: int) -> list:
        return list(self.log)[-count:]

    # ---- 窓 ----
    def _find_window(self) -> int:
        deadline = time.monotonic() + WINDOW_WAIT_S
        while time.monotonic() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                raise RuntimeError("mpv exited")
            found = []

            def cb(hwnd, _lp, found=found):
                pid = wintypes.DWORD()
                _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value == self.proc.pid and _user32.IsWindowVisible(hwnd):
                    name = ctypes.create_unicode_buffer(64)
                    _user32.GetClassNameW(hwnd, name, 64)
                    if name.value == "mpv":
                        found.append(int(hwnd))
                return 1

            _user32.EnumWindows(_WNDENUMPROC(cb), 0)
            if found:
                return found[0]
            time.sleep(0.05)
        raise RuntimeError("mpv window not found")

    def hide(self) -> None:
        """タスクバーから外し、いまの大きさ(`size`)で仮想画面の右の外へ置く(measurements.md §12.1)。
        タスクバーの扱いは出したままでは変わらないので、一度隠して出し直す。"""
        hwnd = self.hwnd
        if not hwnd:
            return
        _user32.ShowWindow(hwnd, SW_HIDE)
        style = _user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        _user32.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
        x, y = _outside()
        _user32.SetWindowPos(hwnd, None, x, y, self.size[0], self.size[1],
                             SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)

    def _place(self) -> None:
        """大きさだけを変える。**隠さない**(隠すと、その間 WGC から絵が来ない)。"""
        hwnd = self.hwnd
        if hwnd:
            x, y = _outside()
            _user32.SetWindowPos(hwnd, None, x, y, self.size[0], self.size[1], SWP_NOZORDER | SWP_NOACTIVATE)

    # ---- 操作 ----
    def call(self, *args):
        """コマンドを1つ送って答えを待つ。失敗したら None。"""
        if self._cmd is None or not self.alive():
            return None
        with self._lock:
            self._id += 1
            rid = self._id
            try:
                self._cmd.write({"command": list(args), "request_id": rid})
                while True:
                    msg = self._cmd.line()
                    if msg.get("request_id") == rid:
                        return msg
            except (OSError, EOFError, ValueError):
                return None

    def get(self, prop: str):
        msg = self.call("get_property", prop)
        return msg.get("data") if msg and msg.get("error") == "success" else None

    def set(self, prop: str, value) -> bool:
        msg = self.call("set_property", prop, value)
        return bool(msg and msg.get("error") == "success")

    def load(self, source: str, options: str = "") -> bool:
        """同じ mpv で別のファイルへ移る。`options` は `start=12,pause=yes` の形。"""
        self.error = ""
        msg = self.call("loadfile", source, "replace", -1, options) if options \
            else self.call("loadfile", source, "replace")
        return bool(msg and msg.get("error") == "success")

    def seek(self, to: float) -> bool:
        msg = self.call("seek", float(to), "absolute")
        return bool(msg and msg.get("error") == "success")

    # ---- 中 ----
    def _fail(self, error: str, detail: str = "") -> None:
        self.error, self.state = error, "error"
        if detail:
            self.log.append({"at": time.time(), "level": "error", "text": detail[:400]})

    def _read_events(self) -> None:
        pipe = self._ev
        try:
            while pipe is not None:
                msg = pipe.line()
                event = msg.get("event")
                if event == "video-reconfig":
                    self._fit_video()
                elif event == "playback-restart":
                    self.restarted_at = time.monotonic()
                elif event == "end-file" and msg.get("reason") == "error":
                    # 開けなかった(カメラが無い・他のアプリが使っている・壊れたファイル)
                    self.error = "mpv_open_failed"
                    self.log.append({"at": time.time(), "level": "error",
                                     "text": "end-file: " + str(msg.get("file_error", ""))[:300]})
        except (OSError, EOFError, ValueError):
            pass

    def _fit_video(self) -> None:
        """窓を動画の表示サイズへ合わせる。**このスレッドから IPC で問い合わせない**(イベントの読み手が
        止まると答えも読めない)ので、問い合わせは別のスレッドで行う。"""
        def run() -> None:
            w, h = self.get("dwidth"), self.get("dheight")
            self.hwdec = self.get("hwdec-current") or ""   # 動作状況に出す。毎秒は聞かない
            if not w or not h:
                return
            self.video_size = (int(w), int(h))
            size = window_size(w, h, self.limit, _monitor_size(self.hwnd))
            if size != self.size:
                self.size = size
                self._place()

        threading.Thread(target=run, name="mpv-fit", daemon=True).start()

    def set_limit(self, limit: tuple) -> None:
        """配信サイズが変わったら、窓を合わせ直す。**mpv は起動し直さない。**"""
        limit = (int(limit[0]), int(limit[1]))
        if limit != self.limit:
            self.limit = limit
            if self.alive():
                self._fit_video()

    def _read_log(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        for raw in iter(proc.stderr.readline, b""):
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                level = "error" if "rror" in text else "warn"
                self.log.append({"at": time.time(), "level": level, "text": text[:400]})
