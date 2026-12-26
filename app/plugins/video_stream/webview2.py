"""WebView2 の束縛(doc_v2/standard_plugins/video_stream/behaviour_web.md)。

**Edge を「部品」として自前の窓に載せる。** Edge の窓を借りてはめ込む道(`browser.py`)と違い、
窓の中身がこちらのものになるので、はめ込み・題名の帯・入力のキューの細工が要らない。

- **vtable の番号の定義元である。** 使うメソッドだけを番号どおりに並べ、間は空の枠で埋める
  (番号がずれると別のメソッドを呼ぶことになるので、`WebView2.h` の並びをそのまま写す)。
- **生成も呼び出しも、窓のスレッド(STA・メッセージを回すところ)から行う。**
  別のスレッドから呼ぶと COM が断る。`browser_frame.Frame.invoke()` を通すこと。
- 起動フラグは環境変数 `WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS` で渡す
  (`ICoreWebView2EnvironmentOptions` を自分で実装しなくて済む)。
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from pathlib import Path

HRESULT = ctypes.HRESULT
ole32 = ctypes.windll.ole32
COINIT_APARTMENTTHREADED = 2
MOVE_FOCUS_PROGRAMMATIC = 0
LOADER_REL = Path("native") / "WebView2Loader.dll"
ARGS_ENV = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"

_loader = None
_error = ""


def _comtypes():
    try:
        import comtypes
        return comtypes
    except Exception:  # noqa: BLE001
        return None


def loader_path() -> Path:
    return Path(__file__).resolve().parent / LOADER_REL


def _load():
    """ローダーを読み込む。**同梱の `native\\WebView2Loader.dll` を使う。**"""
    global _loader, _error
    if _loader is not None or _error:
        return _loader
    path = loader_path()
    if not path.is_file():
        _error = "webview2_loader_missing"
        return None
    try:
        _loader = ctypes.WinDLL(str(path))
        _loader.CreateCoreWebView2EnvironmentWithOptions.argtypes = [
            wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p]
        _loader.GetAvailableCoreWebView2BrowserVersionString.argtypes = [
            wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    except OSError as e:  # noqa: BLE001
        _error = repr(e)[:120]
        _loader = None
    return _loader


def _take_string(pointer) -> str:
    """呼ばれた側が確保した文字列を写して、確保を返す。"""
    if not pointer:
        return ""
    try:
        return ctypes.wstring_at(pointer)
    finally:
        ole32.CoTaskMemFree(ctypes.c_void_p(pointer))


def version() -> str:
    """入っている WebView2 ランタイムの版。無ければ空。"""
    lib = _load()
    if lib is None:
        return ""
    out = ctypes.c_void_p()
    if lib.GetAvailableCoreWebView2BrowserVersionString(None, ctypes.byref(out)) != 0:
        return ""
    return _take_string(out.value)


def available() -> str:
    """使えないときだけ理由を返す(画面に出す文言の鍵)。"""
    if _comtypes() is None:
        return "comtypes_missing"
    if _load() is None:
        return _error or "webview2_loader_missing"
    return "" if version() else "webview2_runtime_missing"


# ---------------------------------------------------------------- COM の束縛
_ifaces: dict = {}


def _interfaces() -> dict:
    """使うインターフェースを組み立てる(comtypes は遅れて import する)。"""
    if _ifaces:
        return _ifaces
    from comtypes import COMMETHOD, GUID, IUnknown

    def slots(count: int, start: int = 0) -> list:
        return [COMMETHOD([], HRESULT, "slot{}".format(i)) for i in range(start, start + count)]

    class ICoreWebView2(IUnknown):
        _iid_ = GUID("{76eceacb-0462-4d94-ac83-423a6793775e}")

    class ICoreWebView2Controller(IUnknown):
        _iid_ = GUID("{4d00c0d1-9434-4eb6-8078-8697a560334f}")

    # **画面の拡大率を打ち消すためだけに使う**(behaviour_web.md §3)。
    # Controller → Controller2 → Controller3 と継ぎ足された並びなので、前の 25 個は空の枠で埋める
    class ICoreWebView2Controller3(IUnknown):
        _iid_ = GUID("{f9614724-5d2b-41dc-aef7-73d62b51543b}")
        _methods_ = (
            slots(25)                                                               # 0..24
            + [COMMETHOD([], HRESULT, "get_RasterizationScale",
                         (["out"], ctypes.POINTER(ctypes.c_double), "scale")),     # 25
               COMMETHOD([], HRESULT, "put_RasterizationScale",
                         (["in"], ctypes.c_double, "scale")),                      # 26
               COMMETHOD([], HRESULT, "get_ShouldDetectMonitorScaleChanges",
                         (["out"], ctypes.POINTER(wintypes.BOOL), "v")),           # 27
               COMMETHOD([], HRESULT, "put_ShouldDetectMonitorScaleChanges",
                         (["in"], wintypes.BOOL, "v"))]                             # 28
        )

    class ICoreWebView2Environment(IUnknown):
        _iid_ = GUID("{b96d755e-0319-4e92-a296-23436f46a1fc}")

    class IAddScriptHandler(IUnknown):
        _iid_ = GUID("{b99369f3-9b11-47b5-bc6f-8e7895fcea17}")
        _methods_ = [COMMETHOD([], HRESULT, "Invoke",
                               (["in"], HRESULT, "errorCode"),
                               (["in"], wintypes.LPCWSTR, "result"))]

    class ICdpHandler(IUnknown):
        _iid_ = GUID("{5c4889f0-5ef6-4c5a-952c-d8f1b92d0574}")
        _methods_ = [COMMETHOD([], HRESULT, "Invoke",
                               (["in"], HRESULT, "errorCode"),
                               (["in"], wintypes.LPCWSTR, "result"))]

    class IEnvHandler(IUnknown):
        _iid_ = GUID("{4e8a3389-c9d8-4bd2-b6b5-124fee6cc14d}")
        _methods_ = [COMMETHOD([], HRESULT, "Invoke",
                               (["in"], HRESULT, "errorCode"),
                               (["in"], ctypes.POINTER(ICoreWebView2Environment), "result"))]

    class ICtrlHandler(IUnknown):
        _iid_ = GUID("{6c4819f3-c9b7-4260-8127-c9f5bde7f68c}")
        _methods_ = [COMMETHOD([], HRESULT, "Invoke",
                               (["in"], HRESULT, "errorCode"),
                               (["in"], ctypes.POINTER(ICoreWebView2Controller), "result"))]

    # WebView2.h の並び。**番号がずれると別のメソッドを呼ぶ**ので、間は空の枠で埋める
    ICoreWebView2._methods_ = (
        slots(1)                                                                    # 0 get_Settings
        + [COMMETHOD([], HRESULT, "get_Source", (["out"], ctypes.POINTER(ctypes.c_void_p), "uri")),
           COMMETHOD([], HRESULT, "Navigate", (["in"], wintypes.LPCWSTR, "uri"))]   # 1,2
        + slots(21, 3)                                                              # 3..23
        + [COMMETHOD([], HRESULT, "AddScriptToExecuteOnDocumentCreated",
                     (["in"], wintypes.LPCWSTR, "javaScript"),
                     (["in"], ctypes.POINTER(IUnknown), "handler")),
           COMMETHOD([], HRESULT, "RemoveScriptToExecuteOnDocumentCreated",
                     (["in"], wintypes.LPCWSTR, "id"))]                             # 24,25
        + slots(2, 26)                                                              # 26,27
        + [COMMETHOD([], HRESULT, "Reload")]                                        # 28
        + slots(4, 29)                                                              # 29..32
        + [COMMETHOD([], HRESULT, "CallDevToolsProtocolMethod",
                     (["in"], wintypes.LPCWSTR, "methodName"),
                     (["in"], wintypes.LPCWSTR, "parametersAsJson"),
                     (["in"], ctypes.POINTER(IUnknown), "handler")),
           COMMETHOD([], HRESULT, "get_BrowserProcessId",
                     (["out"], ctypes.POINTER(ctypes.c_uint32), "pid")),
           COMMETHOD([], HRESULT, "get_CanGoBack", (["out"], ctypes.POINTER(wintypes.BOOL), "v")),
           COMMETHOD([], HRESULT, "get_CanGoForward", (["out"], ctypes.POINTER(wintypes.BOOL), "v")),
           COMMETHOD([], HRESULT, "GoBack"),
           COMMETHOD([], HRESULT, "GoForward")]                                     # 33..38
        + slots(1, 39)                                                              # 39
        + [COMMETHOD([], HRESULT, "Stop")]                                          # 40
        + slots(4, 41)                                                              # 41..44
        + [COMMETHOD([], HRESULT, "get_DocumentTitle",
                     (["out"], ctypes.POINTER(ctypes.c_void_p), "title"))]          # 45
    )

    ICoreWebView2Controller._methods_ = (
        slots(1)                                                                    # 0 get_IsVisible
        + [COMMETHOD([], HRESULT, "put_IsVisible", (["in"], wintypes.BOOL, "v")),  # 1
           COMMETHOD([], HRESULT, "get_Bounds", (["out"], ctypes.POINTER(wintypes.RECT), "b")),
           COMMETHOD([], HRESULT, "put_Bounds", (["in"], wintypes.RECT, "b")),
           COMMETHOD([], HRESULT, "get_ZoomFactor", (["out"], ctypes.POINTER(ctypes.c_double), "z")),
           COMMETHOD([], HRESULT, "put_ZoomFactor", (["in"], ctypes.c_double, "z"))]  # 2..5
        + slots(3, 6)                                                               # 6..8
        + [COMMETHOD([], HRESULT, "MoveFocus", (["in"], ctypes.c_int, "reason"))]   # 9
        + slots(11, 10)                                                             # 10..20
        + [COMMETHOD([], HRESULT, "Close"),                                         # 21
           COMMETHOD([], HRESULT, "get_CoreWebView2",
                     (["out"], ctypes.POINTER(ctypes.POINTER(ICoreWebView2)), "w"))]  # 22
    )

    ICoreWebView2Environment._methods_ = [
        COMMETHOD([], HRESULT, "CreateCoreWebView2Controller",
                  (["in"], wintypes.HWND, "parentWindow"),
                  (["in"], ctypes.POINTER(IUnknown), "handler")),
    ]

    _ifaces.update(webview=ICoreWebView2, controller=ICoreWebView2Controller,
                   controller3=ICoreWebView2Controller3,
                   environment=ICoreWebView2Environment, env_handler=IEnvHandler,
                   ctrl_handler=ICtrlHandler, add_script=IAddScriptHandler, cdp=ICdpHandler,
                   unknown=IUnknown)
    return _ifaces


def _handler(interface, on_invoke):
    """`Invoke` を1つだけ持つ COM のコールバックを作る(comtypes)。"""
    from comtypes import COMObject

    class _Handler(COMObject):
        _com_interfaces_ = [interface]

        def Invoke(self, this, *args):               # noqa: N802  COM の名前
            try:
                on_invoke(*args)
            except Exception:  # noqa: BLE001  ここで例外を外へ出すと COM 側が壊れる
                pass
            return 0

    return _Handler()


class WebView:
    """自前の窓に載せた WebView2。**どのメソッドも窓のスレッドから呼ぶこと。**"""

    def __init__(self, on_log=None) -> None:
        self.on_log = on_log
        self.error = ""
        self.ready = False
        self.controller = None
        self.core = None
        self.script_id = ""
        self._keep: list = []                        # COM のコールバックは生かしておく
        self._on_ready = None

    # ---- 生成 ----
    def create(self, hwnd: int, user_data_dir, browser_args: str, on_ready=None) -> bool:
        """環境とコントローラを頼む。**出来上がりは `on_ready()` で知らせる**(すぐには使えない)。"""
        lib = _load()
        if lib is None or _comtypes() is None:
            self.error = available() or "webview2_missing"
            return False
        ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)   # STA(WebView2 の決まり)
        self._on_ready = on_ready
        os.environ[ARGS_ENV] = browser_args          # 起動フラグはここで渡す
        i = _interfaces()
        env_handler = _handler(i["env_handler"], self._environment_ready)
        self._keep.append(env_handler)
        pointer = env_handler.QueryInterface(i["env_handler"])
        self._keep.append(pointer)
        self._hwnd = int(hwnd)
        hr = lib.CreateCoreWebView2EnvironmentWithOptions(
            None, str(user_data_dir), None, ctypes.cast(pointer, ctypes.c_void_p))
        if hr != 0:
            self.error = "webview2_env_failed"
            self._log("CreateCoreWebView2EnvironmentWithOptions 0x{:08X}".format(hr & 0xFFFFFFFF))
            return False
        return True

    def _environment_ready(self, code, result) -> None:
        if code or not result:
            self.error = "webview2_env_failed"
            self._log("environment 0x{:08X}".format(int(code) & 0xFFFFFFFF))
            return
        i = _interfaces()
        environment = ctypes.cast(result, ctypes.POINTER(i["environment"]))
        self._keep.append(environment)
        handler = _handler(i["ctrl_handler"], self._controller_ready)
        self._keep.append(handler)
        pointer = handler.QueryInterface(i["ctrl_handler"])
        self._keep.append(pointer)
        environment.CreateCoreWebView2Controller(
            self._hwnd, ctypes.cast(pointer, ctypes.POINTER(i["unknown"])))

    def _controller_ready(self, code, result) -> None:
        if code or not result:
            self.error = "webview2_view_failed"
            self._log("controller 0x{:08X}".format(int(code) & 0xFFFFFFFF))
            return
        i = _interfaces()
        self.controller = ctypes.cast(result, ctypes.POINTER(i["controller"]))
        self._keep.append(self.controller)
        self.core = self.controller.get_CoreWebView2()
        self.ready = True
        if self._on_ready is not None:
            self._on_ready()

    # ---- 操作 ----
    def set_bounds(self, x: int, y: int, width: int, height: int) -> None:
        if self.controller is not None:
            self.controller.put_Bounds(wintypes.RECT(int(x), int(y), int(x + width), int(y + height)))

    def fix_scale(self) -> None:
        """**画面の拡大率(125% / 150% など)を打ち消し、CSS の 1px を実ピクセルの 1px にする。**
        WebView2 は既定で窓のある画面の拡大率で描くので、枠が 1920x1080 でもページからは
        1280x720(150% のとき)に見える。拡大率の変化も追わせない(behaviour_web.md §3)。"""
        if self.controller is None:
            return
        try:
            c3 = self.controller.QueryInterface(_interfaces()["controller3"])
            c3.put_ShouldDetectMonitorScaleChanges(False)
            c3.put_RasterizationScale(1.0)
            self._keep.append(c3)
        except Exception as e:  # noqa: BLE001  古いランタイム。拡大率がそのまま効く
            self._log("rasterization scale: " + repr(e)[:120])

    def set_visible(self, on: bool) -> None:
        """見えているかを知らせる。**隠した窓の中で作ったときは、窓を出したあとで入れ直さないと
        何も描かない**(behaviour_web.md §2)。"""
        if self.controller is not None:
            self.controller.put_IsVisible(bool(on))

    def set_zoom(self, factor: float) -> None:
        if self.controller is not None:
            self.controller.put_ZoomFactor(float(factor))

    def focus(self) -> None:
        if self.controller is not None:
            self.controller.MoveFocus(MOVE_FOCUS_PROGRAMMATIC)

    def navigate(self, url: str) -> None:
        if self.core is not None and url:
            self.core.Navigate(url)

    def back(self) -> None:
        if self.core is not None and self.core.get_CanGoBack():
            self.core.GoBack()

    def forward(self) -> None:
        if self.core is not None and self.core.get_CanGoForward():
            self.core.GoForward()

    def reload(self) -> None:
        if self.core is not None:
            self.core.Reload()

    def stop(self) -> None:
        if self.core is not None:
            self.core.Stop()

    def add_script(self, javascript: str) -> None:
        """すべてのページへ入れる仕掛け(疑似全画面など)。"""
        if self.core is None:
            return
        i = _interfaces()
        handler = _handler(i["add_script"], lambda code, result: None)
        self._keep.append(handler)
        self.core.AddScriptToExecuteOnDocumentCreated(
            javascript, ctypes.cast(handler.QueryInterface(i["add_script"]),
                                    ctypes.POINTER(i["unknown"])))

    def cdp(self, method: str, params: str = "{}") -> None:
        """CDP をそのまま叩く(Edge を借りる道と同じ仕掛けを使えるようにするため)。"""
        if self.core is None:
            return
        i = _interfaces()
        handler = _handler(i["cdp"], lambda code, result: None)
        self._keep.append(handler)
        self.core.CallDevToolsProtocolMethod(
            method, params, ctypes.cast(handler.QueryInterface(i["cdp"]),
                                        ctypes.POINTER(i["unknown"])))

    def state(self) -> dict:
        """いまのページ。**窓のスレッドから呼ぶこと。**"""
        if self.core is None:
            return {}
        return {"url": _take_string(self.core.get_Source()),
                "title": _take_string(self.core.get_DocumentTitle()),
                "can_back": bool(self.core.get_CanGoBack()),
                "can_forward": bool(self.core.get_CanGoForward())}

    def browser_pid(self) -> int:
        """ブラウザのプロセス(`msedgewebview2.exe`)。音の出力先の振り分けに使う。"""
        try:
            return int(self.core.get_BrowserProcessId()) if self.core is not None else 0
        except Exception:  # noqa: BLE001
            return 0

    def close(self) -> None:
        controller, self.controller = self.controller, None
        self.core, self.ready = None, False
        if controller is not None:
            try:
                controller.Close()
            except Exception:  # noqa: BLE001
                pass
        self._keep.clear()

    def _log(self, text: str) -> None:
        if self.on_log:
            try:
                self.on_log("webview2: " + text)
            except Exception:  # noqa: BLE001
                pass
