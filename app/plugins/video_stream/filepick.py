"""ファイル・フォルダを開くダイアログ(doc_v2/standard_plugins/video_stream/behaviour_source.md §2.1)。

Windows の `IFileOpenDialog` を ctypes で直に呼ぶ。COM は STA が要るので、ダイアログ専用のスレッドを作って出す。
vtable の番号は shobjidl_core.h の並び(IUnknown の3つ → IModalWindow::Show → IFileDialog)。
"""

from __future__ import annotations

import ctypes
import os
import threading
import uuid
from ctypes import wintypes

HRESULT = ctypes.c_long
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
GA_ROOT = 2
FOS_PICKFOLDERS = 0x20
FOS_FORCEFILESYSTEM = 0x40
FOS_PATHMUSTEXIST = 0x800
FOS_FILEMUSTEXIST = 0x1000
SIGDN_FILESYSPATH = 0x80058000

# vtable の番号
_RELEASE = 2
_SHOW = 3
_SET_FILE_TYPES = 4
_SET_OPTIONS = 9
_GET_OPTIONS = 10
_SET_FOLDER = 12
_SET_TITLE = 17
_GET_RESULT = 20
_ITEM_GET_DISPLAY_NAME = 5


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(text: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


class _FILTERSPEC(ctypes.Structure):
    _fields_ = [("pszName", wintypes.LPCWSTR), ("pszSpec", wintypes.LPCWSTR)]


CLSID_FileOpenDialog = _guid("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7")
IID_IFileOpenDialog = _guid("D57C7288-D4AD-4768-BE02-9D969532D960")
IID_IShellItem = _guid("43826D1E-E718-42EE-BC55-A1E261C37BFE")

_lock = threading.Lock()                             # 同時に出すダイアログは1つだけ


def _method(ptr: int, index: int, *argtypes):
    """COM のメソッドを vtable の番号で呼べる形にする。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(HRESULT, ctypes.c_void_p, *argtypes)(vtbl[index])
    return lambda *args: fn(ptr, *args)


def _release(ptr: int) -> None:
    if ptr:
        vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[_RELEASE])(ptr)


def owner_of(hwnd: int) -> int:
    """持ち主にする窓。webview の窓から最上位の窓(本体の窓)をたどる。"""
    if not hwnd:
        return 0
    user32 = ctypes.WinDLL("user32")
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    return int(user32.GetAncestor(hwnd, GA_ROOT) or 0)


def _show(owner: int, folders: bool, title: str, start: str, filters: list) -> str:
    ole32 = ctypes.WinDLL("ole32")
    shell32 = ctypes.WinDLL("shell32")
    ole32.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
    shell32.SHCreateItemFromParsingName.argtypes = (wintypes.LPCWSTR, ctypes.c_void_p,
                                                    ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p))
    shell32.SHCreateItemFromParsingName.restype = HRESULT
    inited = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED) >= 0
    dlg = ctypes.c_void_p()
    try:
        if ole32.CoCreateInstance(ctypes.byref(CLSID_FileOpenDialog), None, CLSCTX_INPROC_SERVER,
                                  ctypes.byref(IID_IFileOpenDialog), ctypes.byref(dlg)) < 0 or not dlg.value:
            return ""
        ptr = dlg.value
        opts = wintypes.DWORD()
        _method(ptr, _GET_OPTIONS, ctypes.POINTER(wintypes.DWORD))(ctypes.byref(opts))
        flags = opts.value | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST
        flags |= FOS_PICKFOLDERS if folders else FOS_FILEMUSTEXIST
        _method(ptr, _SET_OPTIONS, wintypes.DWORD)(flags)
        _method(ptr, _SET_TITLE, wintypes.LPCWSTR)(title)
        if not folders and filters:
            specs = (_FILTERSPEC * len(filters))(*[_FILTERSPEC(name, spec) for name, spec in filters])
            _method(ptr, _SET_FILE_TYPES, wintypes.UINT, ctypes.POINTER(_FILTERSPEC))(len(filters), specs)
        if start and os.path.isdir(start):
            item = ctypes.c_void_p()
            if shell32.SHCreateItemFromParsingName(start, None, ctypes.byref(IID_IShellItem),
                                                   ctypes.byref(item)) >= 0 and item.value:
                _method(ptr, _SET_FOLDER, ctypes.c_void_p)(item.value)
                _release(item.value)
        if _method(ptr, _SHOW, wintypes.HWND)(owner or None) < 0:
            return ""                                # 閉じた・選ばなかった
        item = ctypes.c_void_p()
        if _method(ptr, _GET_RESULT, ctypes.POINTER(ctypes.c_void_p))(ctypes.byref(item)) < 0 or not item.value:
            return ""
        try:
            name = ctypes.c_void_p()
            if _method(item.value, _ITEM_GET_DISPLAY_NAME, ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))(
                    SIGDN_FILESYSPATH, ctypes.byref(name)) < 0 or not name.value:
                return ""
            try:
                return ctypes.wstring_at(name.value)
            finally:
                ole32.CoTaskMemFree(name.value)
        finally:
            _release(item.value)
    finally:
        _release(dlg.value)
        if inited:
            ole32.CoUninitialize()


def pick(owner: int, folders: bool, title: str, start: str = "", filters: list | None = None) -> dict:
    """ダイアログを出し、閉じるまで待つ。返すのは `{"ok", "path", "error"}`。

    - `folders`: フォルダを選ぶ。偽ならファイル
    - `filters`: [(表示名, "*.mp4;*.mkv"), …]。ファイルのときだけ使う
    - 選ばずに閉じたら `path` が空。ほかのダイアログを出している間は `error: busy`
    """
    if not _lock.acquire(blocking=False):
        return {"ok": False, "path": "", "error": "busy"}
    try:
        box: dict = {"path": "", "error": ""}

        def run() -> None:
            try:
                box["path"] = _show(owner, folders, title, start, filters or [])
            except OSError as e:
                box["error"] = repr(e)

        th = threading.Thread(target=run, name="file-dialog", daemon=True)
        th.start()
        th.join()
        return {"ok": not box["error"], "path": box["path"], "error": box["error"]}
    finally:
        _lock.release()
