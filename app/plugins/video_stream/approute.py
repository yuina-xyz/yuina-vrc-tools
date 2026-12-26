"""アプリごとの音の出力先の振り分け(doc_v2/standard_plugins/video_stream/behaviour_audio.md §5)。

**配信するアプリの音だけを、聞かないオーディオデバイスへ流す。**
Windows の「設定 > システム > サウンド > 音量ミキサー」でアプリごとに出力先を選べるのと同じもので、
非公開の WinRT クラス `Windows.Media.Internal.AudioPolicyConfig` を `comtypes` から呼ぶ。

**アプリ側をミュートするとアプリ音声キャプチャも無音になる**(プロセスループバックは
アプリ音量を掛けた後の音を取るため)。デバイス側の操作はキャプチャに効かないので、
「取り込みながらスピーカーからは鳴らさない」には出力先を分けるしかない。

注意: **この設定は実行ファイル単位で Windows に残る。** 渡すのは PID だが、同じ exe の
別のプロセスにも、次に起動したときにも効く。配信元を変えたとき・ブラウザを閉じたとき・
このツールを終わるときに必ず `reset()` で戻す(`main.py`)。
非公開 API なので、Windows の更新で IID が変わると使えなくなる(そのときは理由を画面に出す)。
"""

from __future__ import annotations

import sys

if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = 0                    # COINIT_MULTITHREADED。comtypes の import より先に決める

import ctypes
from ctypes import wintypes

FLOW_RENDER = 0
ROLE_CONSOLE, ROLE_MULTIMEDIA = 0, 1        # eConsole / eMultimedia

# MMDevice の ID({0.0.0.00000000}.{guid})を、この API が求める形へ包む前後
_PREFIX = "\\\\?\\SWD#MMDEVAPI#"
_SUFFIX_RENDER = "#{e6327cad-dcec-4949-ae8a-991e976a79d2}"       # DEVINTERFACE_AUDIO_RENDER
_IIDS = ("{ab3d4648-e242-459f-b02f-541c70306324}",               # Windows 10 21H2 以降 / Windows 11
         "{2a59116d-6c4f-45e0-a74f-707e3fef9258}")               # Windows 10 1803〜21H1

_combase = ctypes.WinDLL("combase")
_factory = None
_error = ""


def _comtypes():
    try:
        import comtypes
        return comtypes
    except Exception:  # noqa: BLE001
        return None


def _bind() -> None:
    from comtypes import GUID, HRESULT
    _combase.WindowsCreateString.argtypes = [wintypes.LPCWSTR, ctypes.c_uint32,
                                             ctypes.POINTER(ctypes.c_void_p)]
    _combase.WindowsCreateString.restype = HRESULT
    _combase.WindowsDeleteString.argtypes = [ctypes.c_void_p]
    _combase.WindowsGetStringRawBuffer.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    _combase.WindowsGetStringRawBuffer.restype = wintypes.LPCWSTR
    _combase.RoGetActivationFactory.argtypes = [ctypes.c_void_p, ctypes.POINTER(GUID),
                                                ctypes.POINTER(ctypes.c_void_p)]
    _combase.RoGetActivationFactory.restype = HRESULT


def _hstring(text):
    handle = ctypes.c_void_p()
    if text is not None:
        _combase.WindowsCreateString(text, len(text), ctypes.byref(handle))
    return handle


def _interface(iid: str):
    """`IAudioPolicyConfigFactory`。IInspectable の3つと、使わない19個の後ろに目的の3つが並ぶ。"""
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown
    unused = [COMMETHOD([], HRESULT, "_unused{}".format(i)) for i in range(3 + 19)]

    class IAudioPolicyConfigFactory(IUnknown):
        _iid_ = GUID(iid)
        _methods_ = unused + [
            COMMETHOD([], HRESULT, "SetPersistedDefaultAudioEndpoint",
                      (["in"], wintypes.UINT, "processId"), (["in"], ctypes.c_int, "flow"),
                      (["in"], ctypes.c_int, "role"), (["in"], ctypes.c_void_p, "deviceId")),
            COMMETHOD([], HRESULT, "GetPersistedDefaultAudioEndpoint",
                      (["in"], wintypes.UINT, "processId"), (["in"], ctypes.c_int, "flow"),
                      (["in"], ctypes.c_int, "role"),
                      (["out"], ctypes.POINTER(ctypes.c_void_p), "deviceId")),
            COMMETHOD([], HRESULT, "ClearAllPersistedApplicationDefaultEndpoints"),
        ]

    return IAudioPolicyConfigFactory


def _get_factory():
    """非公開 API の入り口。取れなければ理由を残して None を返す(以後は作り直さない)。"""
    global _factory, _error
    if _factory is not None or _error:
        return _factory
    comtypes = _comtypes()
    if comtypes is None:
        _error = "route_comtypes_missing"
        return None
    try:
        _bind()
        name = _hstring("Windows.Media.Internal.AudioPolicyConfig")
        try:
            for iid in _IIDS:
                # **IID は1つずつ試す。** comtypes は HRESULT が負だと例外を出すので、
                # ここで受け止めないと1つ目で失敗した時点で2つ目を試さずに終わる
                try:
                    iface = _interface(iid)
                    pointer = ctypes.c_void_p()
                    _combase.RoGetActivationFactory(name, ctypes.byref(iface._iid_),
                                                    ctypes.byref(pointer))
                except Exception:  # noqa: BLE001  この Windows には無い版の IID
                    continue
                if pointer:
                    _factory = ctypes.cast(pointer, ctypes.POINTER(iface))
                    break
        finally:
            _combase.WindowsDeleteString(name)
    except Exception:  # noqa: BLE001  非公開 API なので、失敗しても止めない
        _factory = None
    if _factory is None and not _error:
        _error = "route_unavailable"
    return _factory


def available() -> str:
    """使えないときだけ理由を返す。空なら使える。"""
    if sys.platform != "win32":
        return "route_unavailable"
    _get_factory()
    return _error


def set_output(pid: int, device_id: str) -> str:
    """`pid` のアプリの音の出力先を変える。`device_id` は `audio.outputs()` が返す ID。空なら既定へ戻す。
    **変えたあと読み戻し、指定どおりになったと確かめられたときだけ空を返す。**
    そうでなければ理由を返す。

    **起動した直後(0.2秒ほど)のプロセスには効かない。** 音声サービスがまだそのプロセスを知らず、
    `E_INVALIDARG` が返る(読み戻しも同じ)。呼ぶ側は確かめられるまで試し直す(`main.route()`)。
    非公開 API なので、Windows の版によっては並びが変わり、いつまでも効かないこともある。"""
    factory = _get_factory()
    if factory is None:
        return _error or "route_unavailable"
    if not pid:
        return "route_no_process"
    handle = _hstring(_PREFIX + device_id + _SUFFIX_RENDER) if device_id else _hstring(None)
    try:
        for role in (ROLE_CONSOLE, ROLE_MULTIMEDIA):
            factory.SetPersistedDefaultAudioEndpoint(int(pid), FLOW_RENDER, role, handle)
    except Exception:  # noqa: BLE001  起動した直後・相手が終わった・非公開 API が変わった
        return "route_failed"
    finally:
        if device_id:
            _combase.WindowsDeleteString(handle)
    found = get_output(pid)
    return "" if found is not None and found.lower() == device_id.lower() else "route_failed"


def get_output(pid: int):
    """`pid` のアプリの出力先。既定なら空、読めなければ None。
    **2つの役割(console / multimedia)が同じデバイスのときだけ**その ID を返す(`set_output` は両方に書く)。"""
    factory = _get_factory()
    if factory is None or not pid:
        return None
    found = set()
    try:
        for role in (ROLE_CONSOLE, ROLE_MULTIMEDIA):
            handle = factory.GetPersistedDefaultAudioEndpoint(int(pid), FLOW_RENDER, role)
            text = ""
            if handle:
                text = _combase.WindowsGetStringRawBuffer(handle, None) or ""
                _combase.WindowsDeleteString(handle)
            found.add(_unwrap(text))
    except Exception:  # noqa: BLE001  起動した直後・相手が終わった
        return None
    return found.pop() if len(found) == 1 else None


def _unwrap(text: str) -> str:
    """この API が返す形(`_PREFIX` + `{0.0.0.00000000}.{guid}` + `_SUFFIX_RENDER`)から MMDevice の ID を取り出す。"""
    if text.upper().startswith(_PREFIX.upper()):
        text = text[len(_PREFIX):]
    if text.lower().endswith(_SUFFIX_RENDER):
        text = text[:-len(_SUFFIX_RENDER)]
    return text


def reset(pid: int) -> str:
    """出力先の指定を外して既定へ戻す。**対象が終わる前に呼ぶ。**
    終わってしまうと PID から exe を引けず、指定が Windows に残る。"""
    return set_output(pid, "")
