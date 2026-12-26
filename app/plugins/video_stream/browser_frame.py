"""配信用ブラウザの入れ物の窓(doc_v2/standard_plugins/video_stream/behaviour_web.md §1)。

**この窓が、上に自前のツールバーを、下に Edge の窓をはめ込んで持つ。**
配信に乗るのは、この窓のクライアント領域のうち**ページの部分だけ**である(同 §4)。

- ツールバーは Win32 の標準コントロール(ボタン・入力欄・ポップアップメニュー)で作る。
  **メニューは別の最上位の窓なので、開いたまま配信しても映らない。**
- Edge の窓はスタイルを子窓に変えて `SetParent` で入れ、`SetWindowRgn` で
  アプリ窓が自分で描く題名の帯と左右の余白を落とす(behaviour_web.md §4)。
- **ツールバーを Edge の子窓に重ねない。** 重ねると Edge のほうが手前に描かれて隠れる。
- キーは `AttachThreadInput` で繋いでからでないとページへ届かない(behaviour_web.md §5)。
- 窓の作りかえは `ctypes` で行い、pywin32 を使わない(理由は `player.py` の `attach()`)。

ツールバーから出る操作は `on_op(op, **fields)` に渡すだけで、CDP はここでは叩かない。
**窓のスレッドを止めないため**である(Edge と入力のキューを繋いでいるので、ここで待つと両方止まる)。
"""

from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
kernel32 = ctypes.windll.kernel32

WS_CHILD, WS_POPUP, WS_VISIBLE = 0x40000000, 0x80000000, 0x10000000
WS_CAPTION, WS_THICKFRAME, WS_SYSMENU, WS_MINIMIZEBOX = 0x00C00000, 0x00040000, 0x00080000, 0x00020000
WS_CLIPCHILDREN, WS_CLIPSIBLINGS, WS_TABSTOP, WS_OVERLAPPED = 0x02000000, 0x04000000, 0x00010000, 0
WS_EX_CLIENTEDGE = 0x00000200
ES_AUTOHSCROLL, ES_LEFT = 0x0080, 0x0000
BS_PUSHBUTTON, SS_CENTERIMAGE, SS_CENTER = 0x0000, 0x0200, 0x0001
GWL_STYLE = -16
SW_SHOW, SW_RESTORE = 5, 9
SWP_NOACTIVATE, SWP_NOZORDER, SWP_FRAMECHANGED, SWP_NOMOVE = 0x0010, 0x0004, 0x0020, 0x0002
WM_DESTROY, WM_CLOSE, WM_COMMAND, WM_SETFONT, WM_ACTIVATE = 0x0002, 0x0010, 0x0111, 0x0030, 0x0006
WM_KEYDOWN, WM_DPICHANGED, WM_PARENTNOTIFY = 0x0100, 0x02E0, 0x0210
WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN = 0x0201, 0x0204, 0x0207
WM_FOCUS_PAGE = 0x8000 + 1               # 自前の報せ: ページへフォーカスを渡す(窓のスレッドで行う)
WM_INVOKE = 0x8000 + 2                   # 自前の報せ: 預かった処理を窓のスレッドで行う
VK_RETURN, VK_ESCAPE = 0x0D, 0x1B
TPM_RETURNCMD, TPM_NONOTIFY, TPM_LEFTALIGN = 0x0100, 0x0080, 0x0000
MF_STRING = 0x0000
DEFAULT_CHARSET, CLEARTYPE_QUALITY = 1, 5
FW_NORMAL, VARIABLE_PITCH = 400, 2

CLASS_NAME = "YuinaVideoStreamBrowserFrame"
FONT_FACE = "Yu Gothic UI"               # アドレス欄。無ければ Windows が代わりを選ぶ
SYMBOL_FACE = "Segoe UI Symbol"          # 記号のボタン。矢印・家・星が揃っている
BASE_DPI = 96
BAR_HEIGHT = 40                          # ツールバーの高さ(96dpi のとき)
BAR_PAD, BAR_GAP, CTRL_HEIGHT = 6, 4, 28
# **ボタンの幅は決め打ちにする。** 文字(記号)が変わっても並びが動かないようにするため
SYMBOL_WIDTH, STEP_WIDTH, ZOOM_WIDTH, FAV_ADD_WIDTH = 34, 26, 56, 80
ZOOM_STEPS = (0.25, 0.33, 0.5, 0.67, 0.75, 0.9, 1.0, 1.1, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0, 4.0, 5.0)

ID_BACK, ID_FORWARD, ID_RELOAD, ID_HOME = 1001, 1002, 1003, 1004
ID_ADDRESS, ID_ZOOM_OUT, ID_ZOOM_TEXT, ID_ZOOM_IN = 1005, 1006, 1007, 1008
ID_FAV_ADD, ID_FAV_LIST = 1009, 1010
# 左から: 戻る・進む・再読込・ホーム・お気に入り一覧 / アドレス / 登録・拡大率(ui_source.md §4)
LEFT_BUTTONS = ("back", "forward", "reload", "home", "fav_list")
ID_FAV_FIRST = 2000                      # ポップアップメニューの項目

_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                              ctypes.c_size_t, ctypes.c_ssize_t)
_frames: dict = {}                       # hwnd -> Frame
_class_ready = False
_class_lock = threading.Lock()


def _declare() -> None:
    ptr, uint, dword, integer = ctypes.c_void_p, ctypes.c_uint, wintypes.DWORD, ctypes.c_int
    user32.CreateWindowExW.restype = ptr
    user32.CreateWindowExW.argtypes = [dword, wintypes.LPCWSTR, wintypes.LPCWSTR, dword,
                                       integer, integer, integer, integer, ptr, ptr, ptr, ptr]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t
    user32.DefWindowProcW.argtypes = [ptr, uint, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.SendMessageW.argtypes = [ptr, uint, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.SetWindowTextW.argtypes = [ptr, wintypes.LPCWSTR]
    user32.GetWindowTextW.argtypes = [ptr, wintypes.LPWSTR, integer]
    user32.GetWindowTextLengthW.argtypes = [ptr]
    user32.SetWindowPos.argtypes = [ptr, ptr, integer, integer, integer, integer, uint]
    user32.SetParent.argtypes, user32.SetParent.restype = [ptr, ptr], ptr
    user32.SetFocus.argtypes, user32.SetFocus.restype = [ptr], ptr
    user32.SetForegroundWindow.argtypes = [ptr]
    user32.GetForegroundWindow.restype = ptr
    user32.BringWindowToTop.argtypes = [ptr]
    user32.EnableWindow.argtypes = [ptr, integer]
    user32.ShowWindow.argtypes = [ptr, integer]
    user32.IsIconic.argtypes = [ptr]
    user32.DestroyWindow.argtypes = [ptr]
    user32.GetClientRect.argtypes = [ptr, ptr]
    user32.GetWindowRect.argtypes = [ptr, ptr]
    user32.ClientToScreen.argtypes = [ptr, ptr]
    user32.GetWindowLongPtrW.argtypes, user32.GetWindowLongPtrW.restype = [ptr, integer], ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [ptr, integer, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowRgn.argtypes = [ptr, ptr, integer]
    user32.GetWindowThreadProcessId.argtypes = [ptr, ptr]
    user32.AttachThreadInput.argtypes = [dword, dword, integer]
    user32.CreatePopupMenu.restype = ptr
    user32.AppendMenuW.argtypes = [ptr, uint, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.TrackPopupMenu.argtypes = [ptr, uint, integer, integer, integer, ptr, ptr]
    user32.DestroyMenu.argtypes = [ptr]
    user32.AdjustWindowRectEx.argtypes = [ptr, dword, integer, dword]
    gdi32.CreateFontW.restype = ptr
    gdi32.CreateFontW.argtypes = [integer] * 8 + [dword] * 5 + [wintypes.LPCWSTR]
    gdi32.DeleteObject.argtypes = [ptr]
    gdi32.CreateRectRgn.restype = ptr
    gdi32.CreateRectRgn.argtypes = [integer] * 4
    gdi32.CreateCompatibleDC.restype, gdi32.CreateCompatibleDC.argtypes = ptr, [ptr]
    gdi32.SelectObject.restype, gdi32.SelectObject.argtypes = ptr, [ptr, ptr]
    gdi32.DeleteDC.argtypes = [ptr]


@_WNDPROC
def _wndproc(hwnd, message, wparam, lparam):
    frame = _frames.get(int(hwnd or 0))
    if frame is not None:
        try:
            handled = frame.on_message(message, wparam, lparam)
        except Exception as e:  # noqa: BLE001  ここで落とすと、そのあと窓が何も受け付けなくなる
            frame.note("on_message {:#06x}: {!r}".format(message, e))
            handled = None
        if handled is not None:
            return handled
    if message == WM_DESTROY:
        _frames.pop(int(hwnd or 0), None)
        user32.PostQuitMessage(0)
        return 0
    return user32.DefWindowProcW(ctypes.c_void_p(hwnd), message, wparam, lparam)


def _ensure_class() -> None:
    global _class_ready
    with _class_lock:
        if _class_ready:
            return
        _declare()

        class _WndClass(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("style", ctypes.c_uint),
                        ("lpfnWndProc", ctypes.c_void_p), ("cbClsExtra", ctypes.c_int),
                        ("cbWndExtra", ctypes.c_int), ("hInstance", ctypes.c_void_p),
                        ("hIcon", ctypes.c_void_p), ("hCursor", ctypes.c_void_p),
                        ("hbrBackground", ctypes.c_void_p), ("lpszMenuName", wintypes.LPCWSTR),
                        ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", ctypes.c_void_p)]

        cls = _WndClass()
        cls.cbSize = ctypes.sizeof(_WndClass)
        cls.lpfnWndProc = ctypes.cast(_wndproc, ctypes.c_void_p)
        cls.hInstance = kernel32.GetModuleHandleW(None)
        cls.hCursor = user32.LoadCursorW(None, ctypes.c_wchar_p(chr(32512)))     # IDC_ARROW
        cls.hbrBackground = ctypes.c_void_p(16)                                  # COLOR_BTNFACE + 1
        cls.lpszClassName = CLASS_NAME
        user32.RegisterClassExW(ctypes.byref(cls))   # 既に登録してあれば失敗するが、そのまま使える
        _class_ready = True


def _dpi_of(hwnd: int) -> int:
    get = getattr(user32, "GetDpiForWindow", None)
    if get is None:
        return BASE_DPI
    get.argtypes, get.restype = [ctypes.c_void_p], ctypes.c_uint
    return int(get(ctypes.c_void_p(hwnd))) or BASE_DPI


def next_zoom(zoom: float, direction: int) -> float:
    """拡大率を1段ずらす(behaviour_web.md §6)。端まで来たらそのまま。"""
    steps = ZOOM_STEPS
    if direction > 0:
        return next((z for z in steps if z > zoom + 0.001), steps[-1])
    return next((z for z in reversed(steps) if z < zoom - 0.001), steps[0])


class Frame:
    """配信用ブラウザの窓。1つだけ作る。"""

    def __init__(self, t, on_op) -> None:
        self.t = t                                   # 文言を引く(i18n。ソースに文字を書かない)
        self.on_op = on_op
        self.hwnd = 0
        self.title = ""
        self.child = 0                               # はめ込んだ Edge の窓
        self.page = (1280, 720)
        self.bar_h = BAR_HEIGHT
        self.dpi = BASE_DPI
        self.font = None
        self.symbol_font = None
        self.ctrl: dict = {}
        self.favourites: list = []
        self.address_typed = False
        self.thread_id = 0
        self.attached = 0                            # 入力のキューを繋いだ相手のスレッド
        self._closing = False                        # こちらから閉じている(×で閉じられたのと区別する)
        self.page_focus = None                       # ページへフォーカスを渡す別のやり方(WebView2)
        self.on_note = None                          # 窓の中の不具合の知らせ先
        self._calls: list = []                       # 窓のスレッドで行う処理
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._hidden = False                         # 作るときに出さない(準備が済んでから show())

    # ---- 出し入れ ----
    def open(self, page: tuple, title: str, hidden: bool = False) -> bool:
        """窓を作る。`hidden` なら出さずに作り、`show()` で初めて出す。

        **準備中の窓は見せない**(behaviour_web.md §2)。ページを載せ終わる前に出すと、
        空の窓や、はめ込む前の Edge がちらつく。
        """
        if self.hwnd:
            return True
        self.page = (int(page[0]), int(page[1]))
        self.title = title
        self._hidden = bool(hidden)
        _ensure_class()
        threading.Thread(target=self._pump, name="browser-frame", daemon=True).start()
        self._ready.wait(5.0)
        return bool(self.hwnd)

    def close(self) -> None:
        self._closing = True
        self.detach_input()
        hwnd, self.hwnd = self.hwnd, 0
        self.child = 0
        if hwnd:
            user32.PostMessageW(ctypes.c_void_p(hwnd), WM_CLOSE, 0, 0)
        self._stop.set()

    def show(self) -> None:
        """窓を前面に出す。

        **いま前面にある窓のスレッドと入力を繋いでから頼む。** Windows は、前面でないプロセスからの
        `SetForegroundWindow` を黙って断る(タスクバーを点滅させるだけになる)。
        """
        if not self.hwnd:
            return
        hwnd = ctypes.c_void_p(self.hwnd)
        foreground = user32.GetForegroundWindow()
        other = (user32.GetWindowThreadProcessId(ctypes.c_void_p(foreground), None)
                 if foreground else 0)
        attached = bool(other and other != self.thread_id
                        and user32.AttachThreadInput(self.thread_id, other, 1))
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            else:
                user32.ShowWindow(hwnd, SW_SHOW)
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            self.focus_page()
        finally:
            if attached:
                user32.AttachThreadInput(self.thread_id, other, 0)

    def visible(self) -> bool:
        return bool(self.hwnd) and not user32.IsIconic(ctypes.c_void_p(self.hwnd))

    def invoke(self, call) -> None:
        """窓のスレッドで行ってもらう。**WebView2 はこのスレッドからしか触れない**(webview2.py)。"""
        if not self.hwnd:
            return
        with self._lock:
            self._calls.append(call)
        user32.PostMessageW(ctypes.c_void_p(self.hwnd), WM_INVOKE, 0, 0)

    def note(self, text: str) -> None:
        """窓の中で起きた不具合を控える(本体のログへ出す)。"""
        if self.on_note is not None:
            try:
                self.on_note(text)
            except Exception:  # noqa: BLE001
                pass

    def _run_calls(self) -> None:
        with self._lock:
            calls, self._calls = self._calls, []
        for call in calls:
            try:
                call()
            except Exception:  # noqa: BLE001  預かった処理の失敗で窓を止めない
                pass

    def _pump(self) -> None:
        """窓を作り、その窓のメッセージを回す。**窓を作ったスレッドが回す**決まりである。"""
        self.thread_id = kernel32.GetCurrentThreadId()
        ctypes.windll.ole32.CoInitializeEx(None, 2)  # STA。WebView2 を載せるときの決まり
        style = WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_CLIPCHILDREN
        hwnd = user32.CreateWindowExW(0, CLASS_NAME, self.title, style,
                                      0x80000000, 0x80000000, 640, 480,     # CW_USEDEFAULT
                                      None, None, kernel32.GetModuleHandleW(None), None)
        if not hwnd:
            self._ready.set()
            return
        self.hwnd = int(hwnd)
        _frames[self.hwnd] = self
        self.dpi = _dpi_of(self.hwnd)
        self._make_controls()
        self.resize(self.page)
        if not self._hidden:
            user32.ShowWindow(ctypes.c_void_p(self.hwnd), SW_SHOW)
        self._ready.set()
        message = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            # **ここで例外を外へ出さない。** 出すと窓のスレッドごと終わり、窓も Edge も消える
            try:
                handled = self._pre_translate(message)
            except Exception:  # noqa: BLE001
                handled = False
            if not handled:
                user32.TranslateMessage(ctypes.byref(message))
                user32.DispatchMessageW(ctypes.byref(message))
        self.hwnd = 0
        self._stop.set()

    def _pre_translate(self, message) -> bool:
        """アドレス欄の Enter と Esc は、ここで拾う(EDIT は親へ渡してくれない)。"""
        if message.message != WM_KEYDOWN or int(message.hWnd or 0) != self.ctrl.get("address", 0):
            return False
        if message.wParam == VK_RETURN:
            self.address_typed = False
            self.on_op("navigate", url=self._address_text())
            self.focus_page()                        # 打ったあとはページで文字を打てる状態へ戻す
            return True
        if message.wParam == VK_ESCAPE:
            self.address_typed = False
            self.focus_page()
            return True
        self.address_typed = True
        return False

    # ---- ツールバー ----
    def _make_controls(self) -> None:
        scale = self.dpi / BASE_DPI
        height = int(-14 * scale)
        self.font = gdi32.CreateFontW(height, 0, 0, 0, FW_NORMAL, 0, 0, 0, DEFAULT_CHARSET,
                                      0, 0, CLEARTYPE_QUALITY, VARIABLE_PITCH, FONT_FACE)
        self.symbol_font = gdi32.CreateFontW(int(-15 * scale), 0, 0, 0, FW_NORMAL, 0, 0, 0,
                                             DEFAULT_CHARSET, 0, 0, CLEARTYPE_QUALITY,
                                             VARIABLE_PITCH, SYMBOL_FACE)
        inst = kernel32.GetModuleHandleW(None)

        def add(cls: str, text: str, ident: int, style: int, ex: int = 0, symbol: bool = False) -> int:
            child = user32.CreateWindowExW(ex, cls, text, WS_CHILD | WS_VISIBLE | style,
                                           0, 0, 10, 10, ctypes.c_void_p(self.hwnd),
                                           ctypes.c_void_p(ident), inst, None)
            font = self.symbol_font if symbol else self.font
            user32.SendMessageW(ctypes.c_void_p(child), WM_SETFONT,
                                ctypes.cast(font, ctypes.c_void_p).value, 1)
            return int(child or 0)

        button = WS_TABSTOP | BS_PUSHBUTTON
        self.ctrl = {
            "back": add("BUTTON", self.t("frame.back"), ID_BACK, button, symbol=True),
            "forward": add("BUTTON", self.t("frame.forward"), ID_FORWARD, button, symbol=True),
            "reload": add("BUTTON", self.t("frame.reload"), ID_RELOAD, button, symbol=True),
            "home": add("BUTTON", self.t("frame.home"), ID_HOME, button, symbol=True),
            "fav_list": add("BUTTON", self.t("frame.fav_list"), ID_FAV_LIST, button, symbol=True),
            "address": add("EDIT", "", ID_ADDRESS, WS_TABSTOP | ES_LEFT | ES_AUTOHSCROLL,
                           WS_EX_CLIENTEDGE),
            # 登録は記号だけにしない。一覧(☆)と見分けがつかなくなる
            "fav_add": add("BUTTON", self.t("frame.fav_add"), ID_FAV_ADD, button),
            "zoom_out": add("BUTTON", self.t("frame.zoom_out"), ID_ZOOM_OUT, button, symbol=True),
            "zoom_text": add("STATIC", "100%", ID_ZOOM_TEXT, SS_CENTER | SS_CENTERIMAGE),
            "zoom_in": add("BUTTON", self.t("frame.zoom_in"), ID_ZOOM_IN, button, symbol=True),
        }

    def _place_bar(self) -> None:
        """ツールバーを並べる(ui_source.md §4)。

        **幅はすべて決め打ちで、中の文字では変えない。** 文字が変わるたびに並べ直すと、
        押した拍子に窓の見た目が動いてしまう。伸び縮みするのはアドレス欄だけである。
        """
        scale = self.dpi / BASE_DPI
        pad, gap = int(BAR_PAD * scale), int(BAR_GAP * scale)
        height = int(CTRL_HEIGHT * scale)
        symbol, step, zoom = (int(SYMBOL_WIDTH * scale), int(STEP_WIDTH * scale),
                              int(ZOOM_WIDTH * scale))
        top = (self.bar_h - height) // 2

        def place(key: str, x: int, w: int) -> None:
            user32.SetWindowPos(ctypes.c_void_p(self.ctrl[key]), None, x, top, w, height,
                                SWP_NOZORDER | SWP_NOACTIVATE)

        left = pad
        for key in LEFT_BUTTONS:
            place(key, left, symbol)
            left += symbol + gap

        right = self.page[0] - pad
        for key, width in (("zoom_in", step), ("zoom_text", zoom), ("zoom_out", step),
                           ("fav_add", int(FAV_ADD_WIDTH * scale))):
            right -= width
            place(key, right, width)
            right -= gap

        place("address", left, max(int(80 * scale), right - left))

    def _window_text(self, hwnd: int) -> str:
        length = user32.GetWindowTextLengthW(ctypes.c_void_p(hwnd))
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, length + 1)
        return buf.value

    def _address_text(self) -> str:
        return self._window_text(self.ctrl.get("address", 0))

    # ---- 大きさ ----
    def resize(self, page: tuple) -> None:
        """クライアント領域を「ツールバー + ページ」の大きさにする(behaviour_web.md §3)。"""
        if not self.hwnd:
            return
        self.page = (int(page[0]), int(page[1]))
        self.bar_h = int(BAR_HEIGHT * self.dpi / BASE_DPI)
        rect = wintypes.RECT(0, 0, self.page[0], self.bar_h + self.page[1])
        style = user32.GetWindowLongPtrW(ctypes.c_void_p(self.hwnd), GWL_STYLE)
        adjust = getattr(user32, "AdjustWindowRectExForDpi", None)
        if adjust is not None:
            adjust.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_int,
                               wintypes.DWORD, ctypes.c_uint]
            adjust(ctypes.byref(rect), ctypes.c_uint32(style & 0xFFFFFFFF), 0, 0, self.dpi)
        else:
            user32.AdjustWindowRectEx(ctypes.byref(rect), ctypes.c_uint32(style & 0xFFFFFFFF), 0, 0)
        user32.SetWindowPos(ctypes.c_void_p(self.hwnd), None, 0, 0,
                            rect.right - rect.left, rect.bottom - rect.top,
                            SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)
        self._place_bar()

    def child_metrics(self, inner: tuple) -> tuple:
        """はめ込んだ Edge の窓で、ページの部分がどこにあり、窓とどれだけ大きさが違うかを測る。

        返すのは `(左, 上, 幅の差, 高さの差)` で、位置は**窓の左上から**の実ピクセルである
        (`SetWindowRgn` が窓の座標で効くため)。Edge の窓は
        「見えない縁(非クライアント領域)」と「クライアント領域の中に自分で描く題名の帯」の
        2つをページの外に持つので、両方を足して測る(behaviour_web.md §4)。

        **この差は窓の大きさを変えても変わらない。** だからページを枠ちょうどにするには、
        欲しい大きさにこの差を足した大きさへ窓を変えればよい。
        """
        if not self.child:
            return (0, 0, 0, 0)
        window, client = wintypes.RECT(), wintypes.RECT()
        origin = wintypes.POINT(0, 0)
        user32.GetWindowRect(ctypes.c_void_p(self.child), ctypes.byref(window))
        user32.GetClientRect(ctypes.c_void_p(self.child), ctypes.byref(client))
        user32.ClientToScreen(ctypes.c_void_p(self.child), ctypes.byref(origin))
        iw, ih = max(1, int(inner[0])), max(1, int(inner[1]))
        client_w, client_h = client.right - client.left, client.bottom - client.top
        side = max(0, (client_w - iw) // 2)              # クライアント領域の中の左右の余白
        strip = max(0, client_h - ih - side)             # 同じく上の帯(下は左右と同じだけとみなす)
        return (origin.x - window.left + side, origin.y - window.top + strip,
                (window.right - window.left) - iw, (window.bottom - window.top) - ih)

    def place_child(self, metrics: tuple, page: tuple) -> None:
        """はめ込んだ Edge の窓を、ページがちょうど枠に収まる大きさと位置にする。

        `metrics` は `child_metrics()` が測った差、`page` は**そうしたいページの大きさ**である。
        ページの部分だけを残すように切り取る(behaviour_web.md §4)。
        """
        if not (self.hwnd and self.child):
            return
        left, top, delta_w, delta_h = (int(v) for v in metrics)
        page_w, page_h = int(page[0]), int(page[1])
        user32.SetWindowPos(ctypes.c_void_p(self.child), None, -left, self.bar_h - top,
                            page_w + delta_w, page_h + delta_h, SWP_NOZORDER | SWP_NOACTIVATE)
        region = gdi32.CreateRectRgn(left, top, left + page_w, top + page_h)
        user32.SetWindowRgn(ctypes.c_void_p(self.child), region, True)

    # ---- はめ込みと入力 ----
    def embed(self, child: int) -> None:
        """Edge の窓を子にして、入力のキューを繋ぐ(behaviour_web.md §4・§5)。"""
        if not (self.hwnd and child):
            return
        style = user32.GetWindowLongPtrW(ctypes.c_void_p(child), GWL_STYLE)
        style = (style & ~(WS_POPUP | WS_CAPTION | WS_THICKFRAME)) | WS_CHILD | WS_CLIPSIBLINGS
        user32.SetWindowLongPtrW(ctypes.c_void_p(child), GWL_STYLE, style)
        user32.SetParent(ctypes.c_void_p(child), ctypes.c_void_p(self.hwnd))
        user32.SetWindowPos(ctypes.c_void_p(child), None, 0, self.bar_h, self.page[0], self.page[1],
                            SWP_FRAMECHANGED | SWP_NOZORDER | SWP_NOACTIVATE)
        self.child = int(child)
        self.attach_input()
        self.focus_page()

    def attach_input(self) -> None:
        if not self.child or self.attached:
            return
        target = user32.GetWindowThreadProcessId(ctypes.c_void_p(self.child), None)
        if target and self.thread_id and user32.AttachThreadInput(self.thread_id, target, 1):
            self.attached = int(target)

    def detach_input(self) -> None:
        if self.attached:
            user32.AttachThreadInput(self.thread_id, self.attached, 0)
            self.attached = 0

    def page_ready(self) -> bool:
        """ページを載せてあるか(Edge をはめ込んだ / WebView2 を載せた)。"""
        return bool(self.child or self.page_focus)

    def focus_page(self) -> None:
        """ページへフォーカスを渡す。

        **`SetFocus` は窓のスレッドから呼ばないと効かない。** 入力のキューを繋いでいるのは
        この窓のスレッドと Edge のスレッドなので、別のスレッドから呼ぶと黙って何も起きない。
        だから報せを投げて、窓のスレッドに行わせる。
        """
        if self.hwnd and self.page_ready():
            user32.PostMessageW(ctypes.c_void_p(self.hwnd), WM_FOCUS_PAGE, 0, 0)

    # ---- 表示の更新(定期的に呼ばれる) ----
    def set_state(self, url: str, can_back: bool, can_forward: bool, zoom: float,
                  registered: bool) -> None:
        if not self.hwnd:
            return
        if url and not self.address_typed and url != self._address_text():
            user32.SetWindowTextW(ctypes.c_void_p(self.ctrl["address"]), url)
        user32.EnableWindow(ctypes.c_void_p(self.ctrl["back"]), 1 if can_back else 0)
        user32.EnableWindow(ctypes.c_void_p(self.ctrl["forward"]), 1 if can_forward else 0)
        text = "{:.0f}%".format(float(zoom) * 100)
        if text != self._window_text(self.ctrl["zoom_text"]):
            user32.SetWindowTextW(ctypes.c_void_p(self.ctrl["zoom_text"]), text)
        # **登録済みかどうかは、押せるかどうかだけで表す。** 文字を変えると幅が変わり、並びが動く
        user32.EnableWindow(ctypes.c_void_p(self.ctrl["fav_add"]), 0 if registered else 1)
        user32.EnableWindow(ctypes.c_void_p(self.ctrl["fav_list"]), 1 if self.favourites else 0)

    def set_title(self, title: str) -> None:
        if self.hwnd and title != self._window_text(self.hwnd):
            user32.SetWindowTextW(ctypes.c_void_p(self.hwnd), title)

    def set_favourites(self, items) -> None:
        self.favourites = [dict(i) for i in (items or [])]

    # ---- 窓のメッセージ ----
    def on_message(self, message: int, wparam: int, lparam: int):
        if message == WM_COMMAND:
            self._on_command(int(wparam) & 0xFFFF)
            return 0
        if message == WM_PARENTNOTIFY:
            self._on_parent_click(int(wparam) & 0xFFFF, lparam)
            return None
        if message == WM_INVOKE:
            self._run_calls()
            return 0
        if message == WM_FOCUS_PAGE:
            if self.page_focus is not None:          # WebView2 は MoveFocus() で渡す
                try:
                    self.page_focus()
                except Exception:  # noqa: BLE001
                    pass
            elif self.child:
                user32.SetFocus(ctypes.c_void_p(self.child))
            return 0
        if message == WM_ACTIVATE:
            if (int(wparam) & 0xFFFF) and self.page_ready():
                self.focus_page()
            return None
        if message == WM_CLOSE:
            if self._closing:
                return None                          # こちらから閉じている。そのまま窓を消す
            self.on_op("close")                      # ×で閉じられた: ブラウザごと閉じてもらう
            return 0
        if message == WM_DPICHANGED:
            self.dpi = (int(wparam) & 0xFFFF) or BASE_DPI
            self.resize(self.page)
            return 0
        return None

    def _on_parent_click(self, event: int, lparam: int) -> None:
        """子窓が押されたときの報せ(`WM_PARENTNOTIFY`)。

        **ページを押したら、アドレス欄に入力中でもフォーカスをページへ移す。**
        移さないと、押した先はページなのに打った文字がアドレス欄に入り続ける。
        ツールバーを押したときは何もしない(アドレス欄で打てなくなる)ので、
        押された場所がページの中かどうかで分ける。
        """
        if event not in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN):
            return
        if not (self.child or self.page_focus):
            return
        y = ctypes.c_short((int(lparam) >> 16) & 0xFFFF).value     # 親のクライアント座標
        if y < self.bar_h:
            return
        self.address_typed = False        # 打ちかけは捨て、アドレス欄は今のページのものに戻す
        if self.page_focus is not None:
            self.page_focus()
        else:
            user32.SetFocus(ctypes.c_void_p(self.child))

    def _on_command(self, ident: int) -> None:
        """ツールバーを押したとき。

        **どの操作のあとも、フォーカスをページへ戻す。** ボタンやアドレス欄がフォーカスを持ったままだと、
        そのあとページで文字を打てない(押した本人には理由が分からない)。
        """
        self._command(ident)
        if ident != ID_ADDRESS:
            self.focus_page()

    def _command(self, ident: int) -> None:
        if ident == ID_BACK:
            self.on_op("back")
        elif ident == ID_FORWARD:
            self.on_op("forward")
        elif ident == ID_RELOAD:
            self.on_op("reload")
        elif ident == ID_HOME:
            self.on_op("home")
        elif ident in (ID_ZOOM_OUT, ID_ZOOM_IN):
            self.on_op("zoom", direction=1 if ident == ID_ZOOM_IN else -1)
        elif ident == ID_FAV_ADD:
            self.on_op("fav_add")
        elif ident == ID_FAV_LIST:
            self._show_favourites()

    def _show_favourites(self) -> None:
        """お気に入りの一覧。**メニューは別の最上位の窓なので配信に乗らない**(behaviour_web.md §10)。"""
        items = list(self.favourites)
        if not items:
            return
        menu = user32.CreatePopupMenu()
        for index, item in enumerate(items):
            user32.AppendMenuW(menu, MF_STRING, ID_FAV_FIRST + index,
                               (item.get("title") or item.get("url", ""))[:120])
        rect = wintypes.RECT()
        user32.GetWindowRect(ctypes.c_void_p(self.ctrl["fav_list"]), ctypes.byref(rect))
        chosen = user32.TrackPopupMenu(menu, TPM_RETURNCMD | TPM_NONOTIFY | TPM_LEFTALIGN,
                                       rect.left, rect.bottom, 0, ctypes.c_void_p(self.hwnd), None)
        user32.DestroyMenu(menu)
        index = int(chosen or 0) - ID_FAV_FIRST
        if 0 <= index < len(items):
            self.address_typed = False
            self.on_op("navigate", url=items[index].get("url", ""))

    # ---- 取り込み ----
    def page_rect_client(self) -> tuple:
        """ページの部分(クライアント座標・実ピクセル)。取り込みの切り出しはこれである。"""
        return (0, self.bar_h, self.page[0], self.page[1])

    def page_rect_screen(self) -> dict:
        if not self.hwnd:
            return {}
        point = wintypes.POINT(0, self.bar_h)
        user32.ClientToScreen(ctypes.c_void_p(self.hwnd), ctypes.byref(point))
        return {"x": point.x, "y": point.y, "width": self.page[0], "height": self.page[1]}
