"""プレビューの表示役の束縛と、ツールの画面の枠へのはめ込み(doc_v2/standard_plugins/video_stream/behaviour_preview.md)。

webview の中で動く絵を出すと、描画プロセスのメモリが1枚ごとに増えて戻らない(README.md §3.4)。
そこで**表示役の DLL(`native\\vs_preview.dll`)が窓を1つ作って自分で描き**、その窓を本体の窓の
子ウィンドウとしてページの 16:9 の枠へはめ込む。窓・メッセージの処理・Direct3D 11 の描画は
DLL の中の1本のスレッドが行う。ここは `ctypes` で置き場所と絵を渡すだけである。

- 映像は配信サイズの NV12 を受け取る。取り込みの土台からは、変換するたびに VRAM のまま共有テクスチャで届く
  (`sink()` を `wgc.Capture.set_preview_sink()` へ渡す)。共有できなければ取り込みは出ない。
  画像(待機画面・静止画)は、渡し役に置くのと同じ1枚を**変わったときに1回だけ** `vsp_submit_nv12` で渡す
  (`set_image`)。
- 状態表示は 1920x1080 固定の BGRA(アルファを先に掛けたもの)。いまは配信ミュートの印だけを作る
  (`mute_overlay`)。

決定事項: **窓は配信元ごとに作らない。** 受け取る形はどの配信元でも配信サイズの NV12 なので、
**渡すものを差し替えるだけ**にする。作り直すと、配信元を変えるたびに窓が消えて
出来て、そのたびに絵が途切れる。

枠の画面上の位置はページからは分からない。実測(PySide6 6.11 / Qt WebEngine)では
**webview に固有のウィンドウハンドルは無く**(`EnumChildWindows` が1つも返さない)、
`window.screenX / screenY` は**窓の左上**を返す。**そこは本体に聞く。** 本体は webview を
レイアウトに置いた側なので位置を正確に知っており、`ui_geometry`(plugin/03_control_channel/to_plugin.md §1)で
窓のハンドルと webview の左上を送ってくる。こちらはページが知らせる枠の位置を足すだけでよい。

numpy は遅れて import する。
"""

from __future__ import annotations

import ctypes as C
import os
import threading
from ctypes import wintypes

OVERLAY_W, OVERLAY_H = 1920, 1080        # 状態表示の大きさ(vs_preview.h の VSP_OVERLAY_*)
MUTE_LABEL = "MUTE"
MUTE_DIM = 90 / 255.0                    # 絵の上にかける暗幕の濃さ。**薄くかける**(下の絵が見える)
MUTE_TEXT = 0xE8                         # 印の文字の明るさ(灰色)
MUTE_TEXT_HEIGHT = 0.16                  # 文字の高さ(状態表示の高さに対する割合)
MUTE_TEXT_CENTRE = 0.72                  # 文字の中心の高さ(同上)。**下寄りに置く**(下記)
MUTE_FACE = "Yu Gothic UI"               # 無ければ Windows が代わりを選ぶ

OK, DROPPED, ERROR = 0, 1, -1
PATH_NAMES = {0: "", 1: "gpu", 2: "cpu"}
REFUSE_NAMES = {0: "", 1: "no_sharing", 2: "other_gpu", 3: "open_failed", 4: "no_device"}
ERR_GPU_FAILED = 1

user32 = C.windll.user32
gdi32 = C.windll.gdi32
DIB_RGB_COLORS = 0
DT_CENTER, DT_VCENTER, DT_SINGLELINE, DT_NOPREFIX = 0x01, 0x04, 0x20, 0x0800


# ---- 表示役の DLL ----
class _Stats(C.Structure):
    """vs_preview.h の `vsp_stats`。**並びを変えたら両方を直す。**"""
    _fields_ = [
        ("path", C.c_int32), ("gpu_refused", C.c_int32),
        ("gpu_frames", C.c_int64), ("cpu_frames", C.c_int64),
        ("presents", C.c_int64), ("presents_new", C.c_int64),
        ("drop_stale", C.c_int64), ("drop_limit", C.c_int64), ("drop_busy", C.c_int64),
        ("lock_timeouts", C.c_int64),
        ("lock_wait_avg_ms", C.c_double), ("lock_wait_max_ms", C.c_double),
        ("present_max_ms", C.c_double),
        ("frame_w", C.c_int32), ("frame_h", C.c_int32),
        ("window_w", C.c_int32), ("window_h", C.c_int32),
        ("overlay_on", C.c_int32), ("_pad", C.c_int32),
        ("overlay_uploads", C.c_int64), ("device_resets", C.c_int64), ("frame_resets", C.c_int64),
    ]


_lib = None
_lib_lock = threading.Lock()


def dll_path() -> str:
    env = os.environ.get("VS_PREVIEW_DLL")
    if env:
        return env
    here = os.path.dirname(os.path.abspath(__file__))
    # 配るのは native\vs_preview.dll。native\build\ は手元で建て直した直後のもの
    for rel in (("native", "vs_preview.dll"), ("native", "build", "vs_preview.dll")):
        path = os.path.join(here, *rel)
        if os.path.exists(path):
            return path
    return os.path.join(here, "native", "vs_preview.dll")


def lib():
    """DLL を1度だけ読み込む。読めなければ OSError。"""
    global _lib
    with _lib_lock:
        if _lib is not None:
            return _lib
        d = C.CDLL(dll_path())
        ptr, i32, u64 = C.c_void_p, C.c_int32, C.c_uint64
        sig = [
            ("vsp_create", ptr, [C.c_char_p, i32]),
            ("vsp_destroy", None, [ptr]),
            ("vsp_attach", None, [ptr, u64]),
            ("vsp_place", None, [ptr] + [i32] * 8),
            ("vsp_show", None, [ptr, i32]),
            ("vsp_hwnd", u64, [ptr]),
            ("vsp_submit_nv12", i32, [ptr, ptr, i32, i32, i32]),
            ("vsp_gpu_sink", ptr, [ptr]),
            ("vsp_clear_frame", None, [ptr]),
            ("vsp_set_overlay", None, [ptr, ptr, i32]),
            ("vsp_update_overlay", None, [ptr, ptr, i32, i32, i32, i32, i32]),
            ("vsp_clear_overlay", None, [ptr]),
            ("vsp_get_stats", None, [ptr, C.POINTER(_Stats)]),
            ("vsp_reset_stats", None, [ptr]),
            ("vsp_adapter_name", i32, [ptr, C.c_char_p, i32]),
            ("vsp_error", i32, [ptr, C.c_char_p, i32]),
        ]
        for name, restype, argtypes in sig:
            fn = getattr(d, name)
            fn.restype = restype
            fn.argtypes = argtypes
        _lib = d
        return d


def _address(data):
    """bytes / memoryview / numpy の先頭の番地と、呼び終わるまで持っておく入れ物。**複製しない。**"""
    import numpy as np
    view = np.frombuffer(data, dtype=np.uint8)
    return view.ctypes.data, view


# ---- 状態表示の絵(いまは配信ミュートの印だけ) ----
class _BitmapInfoHeader(C.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", C.c_long), ("biHeight", C.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", C.c_long), ("biYPelsPerMeter", C.c_long),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class _BitmapInfo(C.Structure):
    _fields_ = [("bmiHeader", _BitmapInfoHeader), ("bmiColors", wintypes.DWORD * 3)]


_gdi_ready = False


def _declare_gdi() -> None:
    """**戻り値の型も宣言する。** 宣言しないとハンドルが32ビットに切られる。"""
    global _gdi_ready
    if _gdi_ready:
        return
    ptr, uint, dword, integer = C.c_void_p, C.c_uint, wintypes.DWORD, C.c_int
    gdi32.CreateCompatibleDC.restype, gdi32.CreateCompatibleDC.argtypes = ptr, [ptr]
    gdi32.CreateDIBSection.restype = ptr
    gdi32.CreateDIBSection.argtypes = [ptr, ptr, uint, ptr, ptr, dword]
    gdi32.SelectObject.restype, gdi32.SelectObject.argtypes = ptr, [ptr, ptr]
    gdi32.DeleteObject.argtypes = [ptr]
    gdi32.DeleteDC.argtypes = [ptr]
    gdi32.CreateSolidBrush.restype, gdi32.CreateSolidBrush.argtypes = ptr, [dword]
    gdi32.CreateFontW.restype = ptr
    gdi32.CreateFontW.argtypes = [integer] * 8 + [dword] * 5 + [wintypes.LPCWSTR]
    gdi32.SetBkMode.argtypes = [ptr, integer]
    gdi32.SetTextColor.argtypes = [ptr, dword]
    user32.FillRect.argtypes = [ptr, ptr, ptr]
    user32.DrawTextW.argtypes = [ptr, wintypes.LPCWSTR, integer, ptr, uint]
    _gdi_ready = True


def mute_overlay(width: int, height: int, label: str) -> bytes:
    """配信ミュートの印を**1枚の絵として作る**(アルファを先に掛けた BGRA)。

    暗幕(一様な黒)と文字を1枚にまとめるので、表示役は状態表示として重ねるだけでよい。
    文字は GDI で1回だけ描く。`messages` の `preview.mute_badge` がそのまま効く。

    **文字はいつも下寄りに置く**(`MUTE_TEXT_CENTRE`)。待機画面の絵には中央に文字が入っているので、
    中央へ置くと重なって両方とも読めなくなる(behaviour_preview.md §1.5)。
    """
    import numpy as np
    _declare_gdi()
    w, h = max(1, int(width)), max(1, int(height))
    info = _BitmapInfo()
    info.bmiHeader.biSize = C.sizeof(_BitmapInfoHeader)
    info.bmiHeader.biWidth = w
    info.bmiHeader.biHeight = -h                     # 負の高さで上から下の並びにする
    info.bmiHeader.biPlanes = 1
    info.bmiHeader.biBitCount = 32
    bits = C.c_void_p()
    dc = gdi32.CreateCompatibleDC(None)
    bitmap = gdi32.CreateDIBSection(dc, C.byref(info), DIB_RGB_COLORS,
                                    C.byref(bits), None, 0) if dc else None
    mask = None
    if dc and bitmap and bits:
        old = gdi32.SelectObject(dc, bitmap)
        brush = gdi32.CreateSolidBrush(0x000000)
        whole = wintypes.RECT(0, 0, w, h)
        user32.FillRect(dc, C.byref(whole), brush)
        gdi32.DeleteObject(brush)
        font = gdi32.CreateFontW(-max(12, int(h * MUTE_TEXT_HEIGHT)), 0, 0, 0, 700, 0, 0, 0,
                                 1, 0, 0, 4, 0, MUTE_FACE)   # DEFAULT_CHARSET・ANTIALIASED_QUALITY
        old_font = gdi32.SelectObject(dc, font)
        gdi32.SetBkMode(dc, 1)                       # TRANSPARENT
        gdi32.SetTextColor(dc, 0xFFFFFF)             # 白で描いて、その濃さを文字の覆いとして読む
        # DT_VCENTER は矩形の中心に置くので、中心が MUTE_TEXT_CENTRE に来る矩形を渡す
        top = int(2 * MUTE_TEXT_CENTRE * h) - h
        box = wintypes.RECT(0, top, w, h)
        user32.DrawTextW(dc, label or MUTE_LABEL, -1, C.byref(box),
                         DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        gdi32.SelectObject(dc, old_font)
        gdi32.DeleteObject(font)
        mask = np.frombuffer(C.string_at(bits, w * h * 4), dtype=np.uint8)
        mask = mask.reshape(h, w, 4)[:, :, 0].astype(np.float32) / 255.0
        gdi32.SelectObject(dc, old)
    if bitmap:
        gdi32.DeleteObject(bitmap)
    if dc:
        gdi32.DeleteDC(dc)
    if mask is None:
        mask = np.zeros((h, w), dtype=np.float32)    # 文字を描けなくても暗幕だけは出す
    # 文字(明るい灰色・覆い mask)を暗幕(黒・濃さ MUTE_DIM)の上に重ねた1枚にする。
    # 色は**アルファを先に掛けた**値で入れる
    out = np.empty((h, w, 4), dtype=np.uint8)
    out[:, :, 0] = out[:, :, 1] = out[:, :, 2] = np.clip(MUTE_TEXT * mask, 0, 255).astype(np.uint8)
    out[:, :, 3] = np.clip((mask + MUTE_DIM * (1.0 - mask)) * 255.0, 0, 255).astype(np.uint8)
    return out.tobytes()


class Player:
    """プレビューの窓1つ。**窓も描画も DLL の中にあり、ここは渡すだけである。**

    出し方は**ページの枠へのはめ込み(本体の窓の子)だけ**である。**枠の大きさが変わっても、
    配信元が変わっても作り直さない。**
    """

    def __init__(self, mute_label: str = MUTE_LABEL) -> None:
        self.mute_label = mute_label or MUTE_LABEL
        self.muted = False                         # 配信ミュート中の印を重ねるか
        self.parent = 0
        self.shown = None
        self.placed = None
        self.error = ""
        self.reason = ""                           # 描けなかったときの中身(ログ用)
        self._ctx = None
        self._image = None                         # 渡す画像(配信サイズの NV12)。None なら取り込みの土台から
        self._image_size = (0, 0)
        self._image_sent = False                   # いまの画像を DLL が受け取ったか
        self._image_resets = 0                     # 渡したときのデバイスの作り直し回数(作り直したら渡し直す)
        self._image_gpu = 0                        # 渡したときに GPU の入口から届いていた枚数(割り込まれたら渡し直す)
        self._lock = threading.Lock()
        self._overlay = b""
        self._overlay_label = ""

    # ---- 出し入れ ----
    def alive(self) -> bool:
        return self._ctx is not None

    def start(self) -> bool:
        self.stop()
        self.error = ""
        try:
            d = lib()
        except OSError as e:
            self.error, self.reason = "player_dll_missing", repr(e)[:200]
            return False
        err = C.create_string_buffer(256)
        ctx = d.vsp_create(err, len(err))
        if not ctx:
            self.error, self.reason = "player_window_missing", err.value.decode("utf-8", "replace")
            return False
        self._ctx = C.c_void_p(ctx)
        self._image_sent = False
        self._apply_mute()
        return True

    def stop(self) -> None:
        """窓を閉じる。**取り込みの土台から先に切り離しておくこと**(`sink()`)。"""
        with self._lock:
            ctx, self._ctx = self._ctx, None
        self.parent, self.placed, self.shown = 0, None, None
        if ctx:
            lib().vsp_destroy(ctx)

    def sink(self) -> int:
        """取り込みの土台へ渡す知らせ口(`vsp_gpu_sink`)。"""
        return int(lib().vsp_gpu_sink(self._ctx) or 0) if self._ctx else 0

    def set_image(self, data, size: tuple) -> None:
        """画像(待機画面・静止画)を渡す。None なら何もしない(取り込みの土台から共有テクスチャで届く)。

        **渡すのは変わったときの1回だけ**で、表示役はその1枚を描き続ける。DLL が1秒 60枚の上限で
        受け取らなかったとき・デバイスを作り直したとき・渡したあとに取り込みの絵が届いた(表示役は後から来たほうを
        描くので上書きされた)ときは、次に呼ばれたときに渡し直す。
        渡した直後は前の絵が出たままになり、新しい絵が届いたところで入れ替わる(黒を挟まない)。"""
        size = (int(size[0]), int(size[1]))
        with self._lock:
            if data is None or not self._ctx:
                self._image = None
                return
            if len(data) != size[0] * size[1] * 3 // 2:
                return                                   # 大きさが合わない1枚は渡さない(はみ出して落ちる)
            if data is not self._image or size != self._image_size:
                self._image, self._image_size, self._image_sent = data, size, False
            d = lib()
            s = _Stats()
            d.vsp_get_stats(self._ctx, C.byref(s))
            if self._image_sent and s.device_resets == self._image_resets and s.gpu_frames == self._image_gpu:
                return
            addr, keep = _address(data)
            self._image_sent = d.vsp_submit_nv12(self._ctx, addr, size[0], size[1], size[0]) == OK
            self._image_resets, self._image_gpu = s.device_resets, s.gpu_frames
            del keep

    # ---- 状態表示(配信ミュートの印) ----
    def set_muted(self, muted: bool) -> None:
        """配信ミュート中は、**この窓の中で**絵の上に薄い暗幕と短い文字を重ねる。

        プレビューは本体の窓の子であるこの窓にしか出ないので、ページ側の要素は窓の裏に隠れる。
        重ねられるのはここだけである(behaviour_preview.md §1.5)。"""
        muted = bool(muted)
        if muted == self.muted:
            return
        self.muted = muted
        self._apply_mute()

    def _apply_mute(self) -> None:
        if not self._ctx:
            return
        if not self.muted:
            lib().vsp_clear_overlay(self._ctx)
            return
        # **作るのは文言が変わったときだけ。** 大きさは固定なので、窓の大きさには関わらない
        if self._overlay_label != self.mute_label or not self._overlay:
            self._overlay = mute_overlay(OVERLAY_W, OVERLAY_H, self.mute_label)
            self._overlay_label = self.mute_label
        addr, keep = _address(self._overlay)
        lib().vsp_set_overlay(self._ctx, addr, OVERLAY_W * 4)
        del keep

    # ---- はめ込み ----
    def attach(self, parent: int) -> None:
        """本体の窓の子にする。**別プロセスの窓の子にしても、窓の処理はこちらのものである。**"""
        if self.parent == parent or not self._ctx:
            return
        lib().vsp_attach(self._ctx, int(parent))
        self.parent, self.placed, self.shown = parent, None, None

    def place(self, rect: tuple, clip: tuple) -> None:
        """rect / clip は親のクライアント座標(実ピクセル)の (左, 上, 右, 下)。clip の外は切り取る。

        大きさが変わっても窓は作り直さない。DLL が次に描くときに `ResizeBuffers` で合わせる。"""
        left, top, right, bottom = rect
        cl, ct = max(left, clip[0]), max(top, clip[1])
        cr, cb = min(right, clip[2]), min(bottom, clip[3])
        if cr <= cl or cb <= ct or not self._ctx:
            self.hide()
            return
        placed = (rect, (cl, ct, cr, cb))
        if placed != self.placed:
            lib().vsp_place(self._ctx, left, top, right, bottom, cl, ct, cr, cb)
            self.placed = placed
        self.show()

    def show(self) -> None:
        if self.shown is not True and self._ctx:
            lib().vsp_show(self._ctx, 1)
            self.shown = True

    def hide(self) -> None:
        if self.shown is not False and self._ctx:
            lib().vsp_show(self._ctx, 0)
            self.shown = False

    # ---- 動作状況 ----
    def check(self) -> str:
        """描けなくなっていれば `player_gpu_failed`。中身は `reason` に入る。"""
        if not self._ctx:
            return self.error
        buf = C.create_string_buffer(256)
        if lib().vsp_error(self._ctx, buf, len(buf)) == ERR_GPU_FAILED:
            self.error, self.reason = "player_gpu_failed", buf.value.decode("utf-8", "replace")
        return self.error

    def stats(self) -> dict:
        """表示役が数える値をすべて(behaviour_preview.md §3)。"""
        if not self._ctx:
            return {}
        s = _Stats()
        d = lib()
        d.vsp_get_stats(self._ctx, C.byref(s))
        name = C.create_string_buffer(256)
        d.vsp_adapter_name(self._ctx, name, len(name))
        return {
            "path": PATH_NAMES.get(s.path, ""), "refused": REFUSE_NAMES.get(s.gpu_refused, ""),
            "adapter": name.value.decode("utf-8", "replace"),
            "gpu_frames": s.gpu_frames, "cpu_frames": s.cpu_frames,
            "presents": s.presents, "presents_new": s.presents_new,
            "drop_stale": s.drop_stale, "drop_limit": s.drop_limit, "drop_busy": s.drop_busy,
            "lock_timeouts": s.lock_timeouts,
            "lock_wait_avg_ms": round(s.lock_wait_avg_ms, 3), "lock_wait_max_ms": round(s.lock_wait_max_ms, 3),
            "present_max_ms": round(s.present_max_ms, 3),
            "frame": [s.frame_w, s.frame_h], "window": [s.window_w, s.window_h],
            "overlay_on": bool(s.overlay_on), "overlay_uploads": s.overlay_uploads,
            "device_resets": s.device_resets, "frame_resets": s.frame_resets,
        }

    def reset_stats(self) -> None:
        """数える値を0から数え直す(動作状況のリセット・ui_status.md §3)。最大と平均も戻る。"""
        if self._ctx:
            with self._lock:
                lib().vsp_reset_stats(self._ctx)
                self._image_gpu = 0                # 数え直した。割り込まれたと読まない


class Embedder:
    """本体が知らせる webview の位置と、ページが知らせる枠の位置から、表示役の置き場所を決める。

    **webview の左上は本体だけが知っている。** 本体が `ui_geometry` で窓のハンドルと左上を送って
    くるので(モジュールの説明)、こちらはページの枠の位置を足すだけでよい。ポップアウトで別の窓へ
    移ったときも、本体が新しいハンドルを送ってくる。
    """

    def __init__(self) -> None:
        self.parent = 0
        self.origin = None               # webview の左上(親のクライアント座標・実ピクセル)
        self.size = None                 # webview の大きさ(実ピクセル)

    def ready(self) -> bool:
        return bool(self.parent and self.origin)

    def set_window(self, hwnd: int, origin, size) -> bool:
        """本体からの `ui_geometry` を覚える。**変わったときだけ True** を返す。"""
        parent = int(hwnd)
        spot = (int(origin[0]), int(origin[1]))
        extent = (int(size[0]), int(size[1]))
        if (parent, spot, extent) == (self.parent, self.origin, self.size):
            return False
        self.parent, self.origin, self.size = parent, spot, extent
        return True

    def geometry(self, report: dict) -> tuple:
        """(枠, 切り取り) を親のクライアント座標で。

        ページの座標は CSS ピクセルなので、ページの `devicePixelRatio` で実ピクセルにする。
        この値は**表示スケール(S/M/L)のズーム倍率を含む**ので、本体が送る左上には掛けない。
        """
        dpr = float(report.get("dpr") or 1.0)
        ox, oy = self.origin
        r, c = report["rect"], report.get("clip") or {}

        def box(left, top, right, bottom):
            return (round(ox + left * dpr), round(oy + top * dpr), round(ox + right * dpr), round(oy + bottom * dpr))

        rect = box(r["left"], r["top"], r["left"] + r["width"], r["top"] + r["height"])
        clip = box(c.get("left", r["left"]), c.get("top", r["top"]),
                   c.get("right", r["left"] + r["width"]), c.get("bottom", r["top"] + r["height"]))
        # webview の外へははみ出させない。ページの知らせは本体の知らせより遅れて届くので、
        # 大きさを変えている間は古い枠の位置が来る
        width, height = self.size
        clip = (max(clip[0], ox), max(clip[1], oy), min(clip[2], ox + width), min(clip[3], oy + height))
        return rect, clip
