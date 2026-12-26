"""アプリケーション音声キャプチャ(doc_v2/standard_plugins/video_stream/behaviour_audio.md §3)。

**指定したプロセス(とその直接の子)が鳴らしている音だけを WASAPI から取り込む。**
OBS Studio の「アプリケーション音声キャプチャ」と同じ Windows の標準 API
(`ActivateAudioInterfaceAsync` の仮想デバイス `VAD\\Process_Loopback`)を使う。
フックも DLL の注入も仮想オーディオドライバも要らない。

    ウィンドウ(HWND)─> PID ─> IAudioClient(プロセスループバック)─> float32 の PCM

決定事項: **PID ではなくウィンドウハンドルを預かる。** 対象のアプリを起動し直しても、
同じウィンドウを指し直せば取り込みが続く。対象が終わってもストリームはエラーにならず
無音が流れ続けるので、毎回 `IsWindow()` とプロセスの終了を確かめて、切れたら入り直す。

制限は [`README.md`](../../../../doc_v2/standard_plugins/video_stream/README.md) §3.2。
Windows 10 2004(ビルド 19041)より前では使えない。
"""

from __future__ import annotations

import sys

if not hasattr(sys, "coinit_flags"):
    sys.coinit_flags = 0                    # COINIT_MULTITHREADED。comtypes の import より先に決める

import ctypes
import threading
from ctypes import wintypes

MIN_BUILD = 19041                           # Windows 10 2004。これより前は起動そのものが失敗する
VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK = "VAD\\Process_Loopback"
AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK = 1
PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE = 0
PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE = 1
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_STREAMFLAGS_EVENTCALLBACK = 0x00040000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2
WAVE_FORMAT_EXTENSIBLE = 0xFFFE
KSAUDIO_SPEAKER_STEREO = 0x3
VT_BLOB = 65
WAIT_OBJECT_0 = 0
SYNCHRONIZE = 0x00100000
BUFFER_TIME_100NS = 5 * 10_000_000          # 5秒。OBS と同じ
RECONNECT_S = 3.0                           # 対象が消えてから探し直すまで。OBS と同じ

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_avrt = ctypes.WinDLL("avrt")
_mmdevapi = ctypes.WinDLL("Mmdevapi")


def _comtypes():
    """comtypes は遅れて読み込む。入っていない環境では、この module を使う側が無音へ落とす。"""
    try:
        import comtypes
        return comtypes
    except Exception:  # noqa: BLE001  cffi・COM の読み込み失敗も含めて拾う
        return None


def supported() -> str:
    """使えないときだけ理由を返す。空なら使える。"""
    if sys.platform != "win32":
        return "app_audio_platform"
    if sys.getwindowsversion().build < MIN_BUILD:        # noqa: E501
        return "app_audio_old_windows"
    if _comtypes() is None:
        return "app_audio_comtypes_missing"
    return ""


class _ProcessLoopbackParams(ctypes.Structure):
    _fields_ = [("TargetProcessId", wintypes.DWORD), ("ProcessLoopbackMode", ctypes.c_int)]


class _ActivationParams(ctypes.Structure):
    _fields_ = [("ActivationType", ctypes.c_int), ("ProcessLoopbackParams", _ProcessLoopbackParams)]


class _Blob(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.ULONG), ("pBlobData", ctypes.c_void_p)]


class _PropVariantBlob(ctypes.Structure):
    """VT_BLOB だけを入れる PROPVARIANT(x64 で 24バイト)。"""
    _fields_ = [("vt", wintypes.USHORT), ("r1", wintypes.WORD), ("r2", wintypes.WORD),
                ("r3", wintypes.WORD), ("blob", _Blob)]


class _WaveFormatEx(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("wFormatTag", wintypes.WORD), ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD), ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD), ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD)]


class _Guid(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class _WaveFormatExtensible(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("Format", _WaveFormatEx), ("wValidBitsPerSample", wintypes.WORD),
                ("dwChannelMask", wintypes.DWORD), ("SubFormat", _Guid)]


SUBTYPE_IEEE_FLOAT = _Guid(0x00000003, 0x0000, 0x0010,
                           (ctypes.c_ubyte * 8)(0x80, 0x00, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71))


_INTERFACES: dict = {}


def _interfaces() -> dict:
    """COM のインターフェイス定義。comtypes が要るので、呼ばれたときに1回だけ作る。"""
    if _INTERFACES:
        return _INTERFACES
    comtypes = _comtypes()
    if comtypes is None:
        raise OSError("comtypes_missing")
    from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

    class IAudioCaptureClient(IUnknown):
        _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetBuffer",
                      (["out"], ctypes.POINTER(ctypes.POINTER(ctypes.c_ubyte)), "ppData"),
                      (["out"], ctypes.POINTER(ctypes.c_uint32), "pNumFramesToRead"),
                      (["out"], ctypes.POINTER(wintypes.DWORD), "pdwFlags"),
                      (["out"], ctypes.POINTER(ctypes.c_uint64), "pu64DevicePosition"),
                      (["out"], ctypes.POINTER(ctypes.c_uint64), "pu64QPCPosition")),
            COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], ctypes.c_uint32, "NumFramesRead")),
            COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], ctypes.POINTER(ctypes.c_uint32))),
        ]

    class IAudioClient(IUnknown):
        _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Initialize",
                      (["in"], ctypes.c_int, "ShareMode"), (["in"], wintypes.DWORD, "StreamFlags"),
                      (["in"], ctypes.c_longlong, "hnsBufferDuration"),
                      (["in"], ctypes.c_longlong, "hnsPeriodicity"),
                      (["in"], ctypes.c_void_p, "pFormat"), (["in"], ctypes.c_void_p, "AudioSessionGuid")),
            COMMETHOD([], HRESULT, "GetBufferSize", (["out"], ctypes.POINTER(ctypes.c_uint32))),
            COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], ctypes.POINTER(ctypes.c_longlong))),
            COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], ctypes.POINTER(ctypes.c_uint32))),
            COMMETHOD([], HRESULT, "IsFormatSupported",
                      (["in"], ctypes.c_int), (["in"], ctypes.c_void_p), (["in"], ctypes.c_void_p)),
            COMMETHOD([], HRESULT, "GetMixFormat", (["out"], ctypes.POINTER(ctypes.c_void_p))),
            COMMETHOD([], HRESULT, "GetDevicePeriod",
                      (["out"], ctypes.POINTER(ctypes.c_longlong)),
                      (["out"], ctypes.POINTER(ctypes.c_longlong))),
            COMMETHOD([], HRESULT, "Start"),
            COMMETHOD([], HRESULT, "Stop"),
            COMMETHOD([], HRESULT, "Reset"),
            COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wintypes.HANDLE, "eventHandle")),
            COMMETHOD([], HRESULT, "GetService",
                      (["in"], ctypes.POINTER(GUID), "riid"),
                      (["out"], ctypes.POINTER(ctypes.POINTER(IUnknown)), "ppv")),
        ]

    class IActivateAudioInterfaceAsyncOperation(IUnknown):
        _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetActivateResult",
                      (["out"], ctypes.POINTER(HRESULT), "activateResult"),
                      (["out"], ctypes.POINTER(ctypes.POINTER(IUnknown)), "activatedInterface")),
        ]

    class IActivateAudioInterfaceCompletionHandler(IUnknown):
        _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
        _methods_ = [
            COMMETHOD([], HRESULT, "ActivateCompleted",
                      (["in"], ctypes.POINTER(IActivateAudioInterfaceAsyncOperation), "activateOperation")),
        ]

    class IAgileObject(IUnknown):
        """メソッドの無い目印。**完了ハンドラがこれを実装していないと**
        `ActivateAudioInterfaceAsync` が `E_ILLEGAL_METHOD_CALL` を返す。"""
        _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
        _methods_ = []

    class Handler(comtypes.COMObject):
        _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

        def __init__(self) -> None:
            super().__init__()
            self.done = threading.Event()
            self.hr = 0
            self.client = None

        def ActivateCompleted(self, this, op) -> int:   # noqa: N802  COM の名前
            try:
                hr, unknown = op.GetActivateResult()
                self.hr = hr
                if hr >= 0:
                    self.client = unknown.QueryInterface(IAudioClient)
            except comtypes.COMError as e:
                self.hr = e.hresult
            finally:
                self.done.set()
            return 0

    activate = _mmdevapi.ActivateAudioInterfaceAsync
    activate.restype = HRESULT
    activate.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(GUID), ctypes.c_void_p,
                         ctypes.POINTER(IActivateAudioInterfaceCompletionHandler),
                         ctypes.POINTER(ctypes.POINTER(IActivateAudioInterfaceAsyncOperation))]
    _INTERFACES.update({"comtypes": comtypes, "IAudioClient": IAudioClient,
                        "IAudioCaptureClient": IAudioCaptureClient, "IAgileObject": IAgileObject,
                        "IHandler": IActivateAudioInterfaceCompletionHandler,
                        "IOperation": IActivateAudioInterfaceAsyncOperation,
                        "Handler": Handler, "activate": activate})
    return _INTERFACES


def _bind_calls() -> None:
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _avrt.AvSetMmThreadCharacteristicsW.restype = wintypes.HANDLE
    _avrt.AvSetMmThreadCharacteristicsW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    _avrt.AvRevertMmThreadCharacteristics.argtypes = [wintypes.HANDLE]
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]


_bind_calls()


def pid_of_window(hwnd: int) -> int:
    """ウィンドウを持っているプロセス。窓が無ければ0。"""
    if not hwnd or not _user32.IsWindow(wintypes.HWND(hwnd)):
        return 0
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def _open_client(pid: int, sample_rate: int, channels: int, include: bool = True):
    """プロセスループバックの `IAudioClient` を作り、`Initialize` まで済ませて返す。"""
    api = _interfaces()
    params = _ActivationParams()
    params.ActivationType = AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK
    params.ProcessLoopbackParams.TargetProcessId = pid
    params.ProcessLoopbackParams.ProcessLoopbackMode = (
        PROCESS_LOOPBACK_MODE_INCLUDE_TARGET_PROCESS_TREE if include
        else PROCESS_LOOPBACK_MODE_EXCLUDE_TARGET_PROCESS_TREE)
    variant = _PropVariantBlob()
    variant.vt = VT_BLOB
    variant.blob.cbSize = ctypes.sizeof(params)
    variant.blob.pBlobData = ctypes.cast(ctypes.pointer(params), ctypes.c_void_p)

    handler = api["Handler"]()
    operation = ctypes.POINTER(api["IOperation"])()
    api["activate"](VIRTUAL_AUDIO_DEVICE_PROCESS_LOOPBACK,
                    ctypes.byref(api["IAudioClient"]._iid_), ctypes.byref(variant),
                    handler.QueryInterface(api["IHandler"]), ctypes.byref(operation))
    handler.done.wait(5.0)
    if handler.client is None:
        raise OSError("activate_failed_0x{:08X}".format(handler.hr & 0xFFFFFFFF))
    client = handler.client

    # **この仮想デバイスは `GetMixFormat` を持たない。** 欲しい形式をこちらから渡し、
    # アプリ側が 44.1kHz でもモノラルでも、変換は Windows に任せる。
    block = channels * 4
    fmt = _WaveFormatExtensible()
    fmt.Format.wFormatTag = WAVE_FORMAT_EXTENSIBLE
    fmt.Format.nChannels = channels
    fmt.Format.nSamplesPerSec = sample_rate
    fmt.Format.nAvgBytesPerSec = sample_rate * block
    fmt.Format.nBlockAlign = block
    fmt.Format.wBitsPerSample = 32
    fmt.Format.cbSize = ctypes.sizeof(_WaveFormatExtensible) - ctypes.sizeof(_WaveFormatEx)
    fmt.wValidBitsPerSample = 32
    fmt.dwChannelMask = KSAUDIO_SPEAKER_STEREO if channels == 2 else 0
    fmt.SubFormat = SUBTYPE_IEEE_FLOAT
    client.Initialize(AUDCLNT_SHAREMODE_SHARED,
                      AUDCLNT_STREAMFLAGS_LOOPBACK | AUDCLNT_STREAMFLAGS_EVENTCALLBACK,
                      BUFFER_TIME_100NS, 0, ctypes.addressof(fmt), None)
    return client


class Capture:
    """指定したプロセス(とその子)の音を取り込み、
    `on_block(float32 の bytes, frames)` を取り込みスレッドから呼ぶ。

    `find_pid` は引数無しで今の対象のプロセス ID を返す callable(ウィンドウなら `pid_of_window`)。
    対象が切り替わったら次の入り直しからそちらを取り込む(配信元を切り替えても付いてくる)。
    """

    def __init__(self, find_pid, sample_rate: int = 48000, channels: int = 2,
                 on_block=None, on_state=None) -> None:
        self.find_pid = find_pid
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.on_block = on_block
        self.on_state = on_state                  # callable(error: str) 取り込めているかが変わったら呼ぶ
        self.error = "app_audio_waiting"
        self.detail = ""
        self.connected = False
        self.pid = 0
        self.closed = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="appaudio", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.closed = True
        self._stop.set()

    def _set_error(self, error: str) -> None:
        if error != self.error:
            self.error = error
            self.connected = not error
            if self.on_state:
                self.on_state(error)

    # ---- 取り込みスレッド ----
    def _loop(self) -> None:
        api = None
        comtypes = _comtypes()
        if comtypes is None:
            self._set_error("app_audio_comtypes_missing")
            return
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        index = wintypes.DWORD(0)
        mmcss = _avrt.AvSetMmThreadCharacteristicsW("Audio", ctypes.byref(index))
        event = _kernel32.CreateEventW(None, False, False, None)
        try:
            api = _interfaces()
        except OSError:
            self._set_error("app_audio_comtypes_missing")
        try:
            while api is not None and not self.closed:
                pid = int(self.find_pid() or 0)
                if not pid:
                    self._set_error("app_audio_no_window")
                else:
                    try:
                        self._session(pid, event, api)
                    except Exception as e:  # noqa: BLE001  COM の失敗も含めて拾い、入り直す
                        self._set_error("app_audio_failed")
                        self.detail = repr(e)[:200]
                self._stop.wait(RECONNECT_S)
        finally:
            self.connected = False
            _kernel32.CloseHandle(event)
            if mmcss:
                _avrt.AvRevertMmThreadCharacteristics(mmcss)
            comtypes.CoUninitialize()

    def _session(self, pid: int, event, api) -> None:
        # **対象が終わってもストリームはエラーにならず、無音が流れ続ける。**
        # 窓とプロセスの両方を毎回確かめて、切れたら抜けて入り直す。
        handle = _kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        client = _open_client(pid, self.sample_rate, self.channels)
        capture = client.GetService(ctypes.byref(api["IAudioCaptureClient"]._iid_)) \
                        .QueryInterface(api["IAudioCaptureClient"])
        client.SetEventHandle(event)
        client.Start()
        self.pid = pid
        self._set_error("")
        try:
            while not self.closed:
                _kernel32.WaitForSingleObject(event, 10)
                if int(self.find_pid() or 0) != pid:
                    return                                   # 対象が変わった・閉じた
                if handle and _kernel32.WaitForSingleObject(handle, 0) == WAIT_OBJECT_0:
                    return                                   # 対象のプロセスが終わった
                if not self._drain(capture, api):
                    return
        finally:
            self.pid = 0
            self._set_error("app_audio_waiting")
            try:
                client.Stop()
            except Exception:  # noqa: BLE001
                pass
            if handle:
                _kernel32.CloseHandle(handle)

    def _drain(self, capture, api) -> bool:
        """溜まっているパケットを全部出す。偽を返したら入り直す。"""
        comtypes = api["comtypes"]
        block = self.channels * 4
        while True:
            try:
                frames_next = capture.GetNextPacketSize()
            except comtypes.COMError:
                return False                                 # デバイスが失われた等
            if not frames_next:
                return True
            data, frames, flags, _position, _qpc = capture.GetBuffer()
            if flags & AUDCLNT_BUFFERFLAGS_SILENT:
                raw = bytes(frames * block)
            else:
                raw = ctypes.string_at(ctypes.cast(data, ctypes.c_void_p), frames * block)
            capture.ReleaseBuffer(frames)
            if self.on_block:
                self.on_block(raw, frames)
