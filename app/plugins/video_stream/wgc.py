"""画面・ウィンドウ・Web 画面の取り込み(doc_v2/standard_plugins/video_stream/behaviour_capture.md)。

Windows.Graphics.Capture で VRAM に受け取り、**届いたフレームを全部**、切り出し・面積平均での拡大縮小・
はめ込み・BT.709 の NV12 変換まで GPU 上のシェーダで済ませる土台(`native\\wgc_pipe.dll`)を `ctypes` で呼ぶ。

- `ctypes` なのは、`CDLL` が呼び出しのたびに GIL を解放するため。読み戻しがネイティブ側で
  待っても他のスレッドは動き続ける。Python 側にビルドも要らない。
- 取り込みのフレーム率の上限は `MinUpdateInterval` で `max(配信fps, 60) x 1.5` にする(`max_capture_fps`)。
- **配信の目盛りごとに `read_tick()` で1枚を求める。** どれを出すかは土台の間隔調整が WGC の時刻で決め、
  選んだ1枚だけを読み戻す(behaviour_pacing.md)。新しい絵が無ければ "repeat" が返る。
- フレームはリングスロットへのポインタとして渡る。**複製しない**ので、
  受け取った `Frame` は次を受け取ったら `release()` する。
- 出力(`StreamSpec`)は作るときにまとめて宣言する。どの出力も取り込んだ絵から直に縮める。
  **配信で宣言するのは配信用の NV12 の1本だけ**で、プレビューへは同じ NV12 を VRAM のまま
  共有テクスチャで渡す(`set_preview_sink`・behaviour_preview.md §1.2)。
- 取り込み対象は `set_target()` で差し替えられる(実測 14〜31ms)。出力の大きさ・画素形式・
  受け渡し先は変わらないので、ffmpeg も表示役も作り直さなくてよい(behaviour_capture.md §7)。
"""

from __future__ import annotations

import ctypes as C
import os
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field

MAX_STREAMS = 8

FMT_NV12 = 0
FMT_BGRA = 1
FORMAT_NAMES = {FMT_NV12: "nv12", FMT_BGRA: "bgra"}

TARGET_MONITOR = 0
TARGET_WINDOW = 1

# はめ込み方(DLL の `fit`)。配信は「内側に収めて余白」だけを使う(behaviour_capture.md §4)
FIT_PAD = 0
FIT_STRETCH = 2

RANGE_LIMITED = 0
RANGE_FULL = 1

# 表示役へどう渡しているか(`wgcp_set_preview_sink` の戻り値)
PREVIEW_NONE = 0                         # 渡していない。共有できない環境ではプレビューに取り込みは出ない
PREVIEW_GPU = 1                          # 共有テクスチャ。VRAM から出さない

OK = 0
TIMEOUT = 1
STOPPED = 2
CLOSED = 3
REPEAT = 4                               # read_tick: この目盛りに新しい絵は無い
ERROR = -1

# 取り込みのフレーム率の上限(behaviour_capture.md §3)。**最低ではなく最大である**
PREVIEW_FPS = 60                         # 配信していなくても、プレビューにはこの速さまで出す
HEADROOM = 1.5                           # 上限をぎりぎりにすると、少し早く来た1枚が1回分待たされる


def max_capture_fps(fps: int) -> float:
    """取り込みの上限。配信フレーム率とプレビューの速さの大きいほうに余裕を掛ける。
    60fps の配信なら 90、30fps なら 90、120fps なら 180。"""
    return max(int(fps or 0), PREVIEW_FPS) * HEADROOM


# ---------------------------------------------------------------- 構造体

class _StreamDesc(C.Structure):
    _fields_ = [("width", C.c_int32), ("height", C.c_int32),
                ("format", C.c_int32), ("ring_slots", C.c_int32),
                ("fps", C.c_int32), ("_pad", C.c_int32)]


class _Config(C.Structure):
    _fields_ = [
        ("target_kind", C.c_int32),
        ("target", C.c_uint64),
        ("capture_cursor", C.c_int32),
        ("draw_border", C.c_int32),
        ("fit", C.c_int32),
        ("crop_client_area", C.c_int32),
        ("src_rect", C.c_int32 * 4),
        ("min_update_interval_ns", C.c_int64),
        ("color_range", C.c_int32),
        ("num_streams", C.c_int32),
        ("streams", _StreamDesc * MAX_STREAMS),
    ]


class _Frame(C.Structure):
    _fields_ = [
        ("data", C.c_void_p), ("size", C.c_int32),
        ("width", C.c_int32), ("height", C.c_int32), ("stride", C.c_int32),
        ("format", C.c_int32), ("slot", C.c_int32),
        ("frame_index", C.c_int64), ("ts", C.c_int64), ("arrived", C.c_int64),
    ]


_PER_STREAM = ("ticks", "sent", "repeats", "skipped", "forced", "moves", "jumps",
               "delay_us", "lat_min_us", "lat_max_us", "read_max_us", "restamped",
               "smoothed", "step_us")


class _Stats(C.Structure):
    """wgc_pipe.h の `wgcp_stats`。**並びを変えたら両方を直す。**"""
    _fields_ = [
        ("frames_arrived", C.c_int64),
        ("frames_rendered", C.c_int64),
        ("frames_capped", C.c_int64),
        ("readback_waits", C.c_int64),
        ("readback_failed", C.c_int64),
        ("src_width", C.c_int32), ("src_height", C.c_int32),
        ("min_update", C.c_int32), ("preview_mode", C.c_int32),
        ("preview_shared", C.c_int64), ("preview_busy", C.c_int64),
    ] + [(name, C.c_int64 * MAX_STREAMS) for name in _PER_STREAM]


# ---------------------------------------------------------------- DLL

_lib = None
_lib_error = ""
_lib_lock = threading.Lock()


def dll_path() -> str:
    env = os.environ.get("VS_WGC_PIPE_DLL")
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    # 配るのは native\wgc_pipe.dll。native\build\ は手元で建て直した直後のもの
    for rel in (("native", "wgc_pipe.dll"), ("native", "build", "wgc_pipe.dll")):
        path = os.path.join(here, *rel)
        if os.path.exists(path):
            return path
    return os.path.join(here, "native", "wgc_pipe.dll")


def lib():
    """DLL を1度だけ読み込む。読めなければ OSError。"""
    global _lib
    with _lib_lock:
        if _lib is not None:
            return _lib
        d = C.CDLL(dll_path())
        sig = [
            ("wgcp_set_dpi_aware", C.c_int32, []),
            ("wgcp_is_supported", C.c_int32, []),
            ("wgcp_create", C.c_void_p, [C.POINTER(_Config), C.c_char_p, C.c_int32]),
            ("wgcp_start", C.c_int32, [C.c_void_p, C.c_char_p, C.c_int32]),
            ("wgcp_read_tick", C.c_int32, [C.c_void_p, C.c_int32, C.c_int64, C.POINTER(_Frame)]),
            ("wgcp_read_latest", C.c_int32, [C.c_void_p, C.c_int32, C.c_int32, C.POINTER(_Frame)]),
            ("wgcp_release", None, [C.c_void_p, C.c_int32, C.c_int32]),
            ("wgcp_set_target", C.c_int32, [C.c_void_p, C.c_int32, C.c_uint64, C.c_char_p, C.c_int32]),
            ("wgcp_set_src_rect", None, [C.c_void_p, C.c_int32, C.c_int32, C.c_int32, C.c_int32]),
            ("wgcp_source_closed", C.c_int32, [C.c_void_p]),
            ("wgcp_get_stats", None, [C.c_void_p, C.POINTER(_Stats)]),
            ("wgcp_stop", None, [C.c_void_p]),
            ("wgcp_destroy", None, [C.c_void_p]),
            ("wgcp_adapter_name", C.c_int32, [C.c_void_p, C.c_char_p, C.c_int32]),
            ("wgcp_set_preview_sink", C.c_int32, [C.c_void_p, C.c_void_p, C.c_char_p, C.c_int32]),
        ]
        for name, restype, argtypes in sig:
            fn = getattr(d, name)
            fn.restype = restype
            fn.argtypes = argtypes
        _lib = d
        return d


def available() -> str:
    """使えるなら ""、使えないなら理由。起動時に1回だけ確かめる(behaviour.md §4)。"""
    global _lib_error
    try:
        if not lib().wgcp_is_supported():
            return "wgc_unsupported"
    except OSError as e:
        _lib_error = repr(e)[:200]
        return "wgc_dll_missing: " + _lib_error
    except Exception as e:  # noqa: BLE001
        _lib_error = repr(e)[:200]
        return "wgc_dll_error: " + _lib_error
    return ""


def set_dpi_aware() -> bool:
    """**プロセスの最初に呼ぶ。** これが無いと、拡大率 250% の画面では論理 1920x1080 の窓が
    物理 4804x2702 で返り、H.264 の NVENC の上限(4096)を超えて落ちる(measurements.md §7)。"""
    try:
        return lib().wgcp_set_dpi_aware() == OK
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------- 取り込み

class CaptureError(RuntimeError):
    pass


# 閉じた取り込みは、すぐには壊さない。リングスロットへのポインタを掴んだままの書き手が
# 名前付きパイプで止まっていることがあり、解放済みの領域へ書くと落ちる。
# 書き手を待つ上限(rawpipe.WRITER_JOIN_S)より長く置いてから壊す。
GRAVE_S = 5.0
_graveyard: list = []
_grave_lock = threading.Lock()


def _bury(ctx) -> None:
    now = time.monotonic()
    with _grave_lock:
        _graveyard.append((now, ctx))
        keep = []
        for at, old in _graveyard:
            if now - at >= GRAVE_S:
                lib().wgcp_destroy(old)
            else:
                keep.append((at, old))
        _graveyard[:] = keep


@dataclass
class StreamSpec:
    width: int
    height: int
    format: int = FMT_NV12
    ring_slots: int = 3
    name: str = ""

    @property
    def frame_bytes(self) -> int:
        if self.format == FMT_NV12:
            return self.width * self.height * 3 // 2
        return self.width * self.height * 4

    @property
    def pix(self) -> str:
        return FORMAT_NAMES[self.format]


class Frame:
    """リングスロットを借りているだけの1枚。**書き終えたらすぐ `release()` する。**"""

    __slots__ = ("_cap", "_stream", "_slot", "_released",
                 "ptr", "size", "width", "height", "stride", "format", "frame_index", "ts", "arrived")

    def __init__(self, cap: "Capture", stream: int, cf: _Frame) -> None:
        self._cap = cap
        self._stream = stream
        self._slot = cf.slot
        self._released = False
        self.ptr = cf.data
        self.size = cf.size
        self.width = cf.width
        self.height = cf.height
        self.stride = cf.stride
        self.format = cf.format
        self.frame_index = cf.frame_index
        self.ts = cf.ts                           # WGC の時刻(QPC の値)
        self.arrived = cf.arrived                 # 変換し終えた時刻(QPC の値)

    def buffer(self) -> memoryview:
        """複製しない memoryview。そのままパイプへ書ける。"""
        return memoryview((C.c_char * self.size).from_address(self.ptr))

    def release(self) -> None:
        if not self._released:
            self._released = True
            self._cap._release(self._stream, self._slot)

    def __enter__(self) -> "Frame":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


@dataclass
class Stats:
    """土台の数える値。出力ごとの値(間隔調整)は1本目のもの。"""
    arrived: int = 0                             # WGC から届いた
    rendered: int = 0                            # 変換した(届いたものから上限で捨てた分を除く)
    capped: int = 0                              # 自前の上限で捨てた(MinUpdateInterval が無い Windows)
    readback_waits: int = 0                      # 読み戻しで GPU を待った回数
    readback_failed: int = 0                     # 読み戻しをあきらめた回数
    src_width: int = 0
    src_height: int = 0
    min_update: bool = False                     # 上限を MinUpdateInterval でかけているか
    preview_mode: int = PREVIEW_NONE
    preview_shared: int = 0
    preview_busy: int = 0
    pace: dict = field(default_factory=dict)     # 間隔調整(1本目)。_PER_STREAM の名前で


class Capture:
    """1つの取り込みと、その出力(1〜8本)。"""

    def __init__(self, target: int, streams, *, target_kind: int = TARGET_MONITOR,
                 cursor: bool = True, fit: int = FIT_PAD, crop_client_area: bool = True,
                 src_rect=None, fps: int = 60, color_range: int = RANGE_LIMITED) -> None:
        """`fps` は配信の目盛り(`read_tick` を呼ぶ速さ)。取り込みの上限はそこから決める(`max_capture_fps`)。"""
        if not streams or len(streams) > MAX_STREAMS:
            raise CaptureError("streams must be 1..%d" % MAX_STREAMS)
        self._lib = lib()
        self.streams = list(streams)
        self.target = int(target)
        self.target_kind = int(target_kind)
        self._ctx = None
        self._closed_evt = threading.Event()

        cfg = _Config()
        cfg.target_kind = self.target_kind
        cfg.target = self.target
        cfg.capture_cursor = int(bool(cursor))
        cfg.draw_border = 0
        cfg.fit = int(fit)
        cfg.crop_client_area = int(bool(crop_client_area))
        for i, v in enumerate(src_rect or (0, 0, 0, 0)):
            cfg.src_rect[i] = int(v)
        self.fps = int(fps or 60)
        self.max_fps = max_capture_fps(self.fps)
        cfg.min_update_interval_ns = int(1e9 / self.max_fps)
        cfg.color_range = int(color_range)
        cfg.num_streams = len(self.streams)
        for i, s in enumerate(self.streams):
            cfg.streams[i].width = s.width
            cfg.streams[i].height = s.height
            cfg.streams[i].format = s.format
            cfg.streams[i].ring_slots = s.ring_slots
            cfg.streams[i].fps = self.fps

        err = C.create_string_buffer(512)
        ctx = self._lib.wgcp_create(C.byref(cfg), err, len(err))
        if not ctx:
            raise CaptureError(err.value.decode("utf-8", "replace") or "wgcp_create failed")
        self._ctx = C.c_void_p(ctx)

    # ---- 出し入れ ----
    def start(self) -> None:
        err = C.create_string_buffer(512)
        if self._lib.wgcp_start(self._ctx, err, len(err)) != OK:
            raise CaptureError(err.value.decode("utf-8", "replace") or "wgcp_start failed")

    def stop(self) -> None:
        if self._ctx:
            self._lib.wgcp_stop(self._ctx)

    def close(self) -> None:
        """止めて手放す。**壊すのは少し先**(`_bury`)。"""
        ctx, self._ctx = self._ctx, None
        if ctx:
            self._lib.wgcp_stop(ctx)
            _bury(ctx)

    def __enter__(self) -> "Capture":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- 対象 ----
    def set_target(self, target: int, target_kind=None) -> None:
        """対象だけを差し替える。出力はそのままなので ffmpeg も表示役も作り直さない。"""
        if not self._ctx:
            raise CaptureError("capture is closed")
        kind = self.target_kind if target_kind is None else int(target_kind)
        err = C.create_string_buffer(512)
        if self._lib.wgcp_set_target(self._ctx, kind, int(target), err, len(err)) != OK:
            raise CaptureError(err.value.decode("utf-8", "replace") or "wgcp_set_target failed")
        self.target = int(target)
        self.target_kind = kind
        self._closed_evt.clear()

    def set_src_rect(self, x: int = 0, y: int = 0, w: int = 0, h: int = 0) -> None:
        """切り出す四角を入れ替える(クライアント領域からの相対・実ピクセル)。
        すべて0なら窓・画面の全体。Web 画面は 0.5秒ごとにこれを押し込む。"""
        if self._ctx:
            self._lib.wgcp_set_src_rect(self._ctx, int(x), int(y), int(w), int(h))

    @property
    def source_closed(self) -> bool:
        if not self._ctx:
            return self._closed_evt.is_set()
        if self._lib.wgcp_source_closed(self._ctx):
            self._closed_evt.set()
        return self._closed_evt.is_set()

    # ---- フレーム ----
    def read_tick(self, late_s: float = 0.0, stream: int = 0) -> tuple:
        """配信の目盛り1つぶんの1枚(behaviour_pacing.md)。`late_s` は目盛りの本来の時刻から
        どれだけ遅れて呼んだか。**選ぶのは本来の時刻で行う**ので、呼ぶのが遅れても同じ1枚になる。

        ("new", Frame) / ("repeat", None) / ("closed", None) / ("stopped", None) を返す。
        "new" の Frame は次を受け取ったら `release()` する。ネイティブ側で待つ間 GIL は解放される。"""
        if not self._ctx:
            return "stopped", None
        cf = _Frame()
        rc = self._lib.wgcp_read_tick(self._ctx, int(stream), max(0, int(late_s * 1e9)), C.byref(cf))
        if rc == OK:
            return "new", Frame(self, int(stream), cf)
        if rc == CLOSED:
            self._closed_evt.set()
            return "closed", None
        if rc in (STOPPED, ERROR):
            return "stopped", None
        return "repeat", None

    def read_latest(self, stream: int = 0, timeout_ms: int = 1000):
        """いちばん新しい1枚を、間隔調整を通さずに読む(ベンチ・試験用)。前に返したものより
        新しい絵が来るまで待つ。無ければ None。"""
        if not self._ctx:
            return None
        cf = _Frame()
        rc = self._lib.wgcp_read_latest(self._ctx, int(stream), int(timeout_ms), C.byref(cf))
        if rc == OK:
            return Frame(self, int(stream), cf)
        if rc == CLOSED:
            self._closed_evt.set()
        return None

    def _release(self, stream: int, slot: int) -> None:
        if self._ctx:
            self._lib.wgcp_release(self._ctx, stream, slot)

    # ---- 表示役 ----
    def set_preview_sink(self, sink: int) -> tuple:
        """配信用の NV12(出力の1本目)を、変換するたびに表示役へも渡す。`sink` は `vs_preview.dll` の `vsp_gpu_sink()`。

        0 を渡すと手放す。**戻ったあとは古い知らせ口へ呼び出しが残っていない**ので、
        表示役を壊すのはこれを呼んでからにする。(PREVIEW_*, 共有できなかった理由) を返す。
        共有できなければ PREVIEW_NONE で、**取り込みはプレビューに出ない**(CPU へ落とす道は持たない)。"""
        if not self._ctx:
            return PREVIEW_NONE, ""
        err = C.create_string_buffer(256)
        mode = self._lib.wgcp_set_preview_sink(self._ctx, C.c_void_p(int(sink or 0)), err, len(err))
        return int(mode), err.value.decode("utf-8", "replace")

    # ---- 動作状況 ----
    def stats(self) -> Stats:
        if not self._ctx:
            return Stats()
        cs = _Stats()
        self._lib.wgcp_get_stats(self._ctx, C.byref(cs))
        return Stats(arrived=cs.frames_arrived, rendered=cs.frames_rendered, capped=cs.frames_capped,
                     readback_waits=cs.readback_waits, readback_failed=cs.readback_failed,
                     src_width=cs.src_width, src_height=cs.src_height, min_update=bool(cs.min_update),
                     preview_mode=cs.preview_mode,
                     preview_shared=cs.preview_shared, preview_busy=cs.preview_busy,
                     pace={name: int(getattr(cs, name)[0]) for name in _PER_STREAM})

    @property
    def adapter(self) -> str:
        if not self._ctx:
            return ""
        buf = C.create_string_buffer(256)
        self._lib.wgcp_adapter_name(self._ctx, buf, len(buf))
        return buf.value.decode("utf-8", "replace")


# ---------------------------------------------------------------- 一覧

user32 = C.WinDLL("user32", use_last_error=True)
dwmapi = C.WinDLL("dwmapi", use_last_error=True)

DWMWA_CLOAKED = 14
DWMWA_EXTENDED_FRAME_BOUNDS = 9
MONITORINFOF_PRIMARY = 1


class RECT(C.Structure):
    _fields_ = [("left", C.c_long), ("top", C.c_long), ("right", C.c_long), ("bottom", C.c_long)]


class _MonitorInfoExW(C.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT),
                ("dwFlags", wintypes.DWORD), ("szDevice", wintypes.WCHAR * 32)]


_MONITORENUMPROC = C.WINFUNCTYPE(C.c_int, C.c_void_p, C.c_void_p, C.POINTER(RECT), C.c_void_p)
_WNDENUMPROC = C.WINFUNCTYPE(C.c_int, C.c_void_p, C.c_void_p)


@dataclass
class MonitorInfo:
    index: int
    handle: int
    device: str
    width: int
    height: int
    left: int
    top: int
    primary: bool


@dataclass
class WindowInfo:
    handle: int
    title: str
    cls: str
    width: int
    height: int


def list_monitors() -> list:
    out = []

    def cb(hmon, _hdc, _rect, _data):
        mi = _MonitorInfoExW()
        mi.cbSize = C.sizeof(_MonitorInfoExW)
        if user32.GetMonitorInfoW(C.c_void_p(hmon), C.byref(mi)):
            r = mi.rcMonitor
            out.append(MonitorInfo(index=len(out), handle=hmon, device=mi.szDevice,
                                   width=r.right - r.left, height=r.bottom - r.top,
                                   left=r.left, top=r.top,
                                   primary=bool(mi.dwFlags & MONITORINFOF_PRIMARY)))
        return 1

    user32.EnumDisplayMonitors(None, None, _MONITORENUMPROC(cb), 0)
    return out


def _is_cloaked(hwnd: int) -> bool:
    val = C.c_int(0)
    hr = dwmapi.DwmGetWindowAttribute(C.c_void_p(hwnd), DWMWA_CLOAKED, C.byref(val), C.sizeof(val))
    return hr == 0 and val.value != 0


def list_windows(min_size: int = 64) -> list:
    """見えていて題名のある最上位の窓を、大きい順に。題名は Unicode で読む(ANSI だと化ける)。"""
    out = []

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(C.c_void_p(hwnd)):
            return 1
        n = user32.GetWindowTextLengthW(C.c_void_p(hwnd))
        if n <= 0:
            return 1
        buf = C.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(C.c_void_p(hwnd), buf, n + 1)
        cls = C.create_unicode_buffer(256)
        user32.GetClassNameW(C.c_void_p(hwnd), cls, 256)
        r = RECT()
        if not user32.GetClientRect(C.c_void_p(hwnd), C.byref(r)):
            return 1
        w, h = r.right - r.left, r.bottom - r.top
        if w < min_size or h < min_size or _is_cloaked(hwnd):
            return 1
        out.append(WindowInfo(handle=hwnd, title=buf.value, cls=cls.value, width=w, height=h))
        return 1

    user32.EnumWindows(_WNDENUMPROC(cb), 0)
    out.sort(key=lambda w: w.width * w.height, reverse=True)
    return out


def find_window(title: str):
    """題名が同じものを先に、無ければいちばん大きい部分一致を返す。"""
    if not title:
        return None
    wins = list_windows()
    for w in wins:
        if w.title == title:
            return w
    low = title.lower()
    for w in wins:
        if low in w.title.lower():
            return w
    return None


def client_rect_on_screen(hwnd: int):
    """窓の中身(クライアント領域)の画面上の四角。実ピクセル。"""
    r = RECT()
    if not user32.GetClientRect(C.c_void_p(hwnd), C.byref(r)):
        return None
    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(C.c_void_p(hwnd), C.byref(pt)):
        return None
    return pt.x, pt.y, r.right - r.left, r.bottom - r.top


def window_size(hwnd: int):
    rect = client_rect_on_screen(hwnd)
    return (rect[2], rect[3]) if rect else None
