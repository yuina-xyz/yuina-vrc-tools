"""Windows へのキー送信と送り先ウィンドウの判定(doc_v2/standard_plugins/key_output/behaviour.md §2・§7)。

キーは SendInput でスキャンコードとして送る(DirectInput / RawInput を読むゲームにも届きやすいため)。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)

# ---- キー名 -> 仮想キーコード ----
VK: dict[str, int] = {}
VK.update({chr(c): c for c in range(ord("A"), ord("Z") + 1)})
VK.update({str(d): 0x30 + d for d in range(10)})
VK.update({f"F{n}": 0x6F + n for n in range(1, 25)})
VK.update({f"NUM{d}": 0x60 + d for d in range(10)})
VK.update({
    "SPACE": 0x20, "ENTER": 0x0D, "TAB": 0x09, "ESC": 0x1B, "BACKSPACE": 0x08,
    "SHIFT": 0x10, "CTRL": 0x11, "ALT": 0x12, "LSHIFT": 0xA0, "RSHIFT": 0xA1,
    "LCTRL": 0xA2, "RCTRL": 0xA3, "LALT": 0xA4, "RALT": 0xA5,
    "UP": 0x26, "DOWN": 0x28, "LEFT": 0x25, "RIGHT": 0x27,
    "INSERT": 0x2D, "DELETE": 0x2E, "HOME": 0x24, "END": 0x23, "PAGEUP": 0x21, "PAGEDOWN": 0x22,
    "CAPSLOCK": 0x14, "PAUSE": 0x13,
    "NUMMULTIPLY": 0x6A, "NUMADD": 0x6B, "NUMSUBTRACT": 0x6D, "NUMDECIMAL": 0x6E, "NUMDIVIDE": 0x6F,
    "MINUS": 0xBD, "EQUALS": 0xBB, "COMMA": 0xBC, "PERIOD": 0xBE, "SLASH": 0xBF, "SEMICOLON": 0xBA,
    "QUOTE": 0xDE, "BACKQUOTE": 0xC0, "LBRACKET": 0xDB, "RBRACKET": 0xDD, "BACKSLASH": 0xDC,
})
MODIFIERS = ("CTRL", "SHIFT", "ALT", "LCTRL", "RCTRL", "LSHIFT", "RSHIFT", "LALT", "RALT")
# 拡張キー(スキャンコードに E0 が付くもの)
EXTENDED = {"RCTRL", "RALT", "UP", "DOWN", "LEFT", "RIGHT", "INSERT", "DELETE", "HOME", "END",
            "PAGEUP", "PAGEDOWN", "NUMDIVIDE"}


def parse_combo(text: str) -> list[str] | None:
    """`CTRL+SHIFT+A` を ["CTRL", "SHIFT", "A"] にする。修飾キーが先・通常キーは最後の1つだけ。"""
    parts = [p.strip().upper() for p in str(text).split("+")]
    if not parts or any(p not in VK for p in parts) or len(set(parts)) != len(parts):
        return None
    if any(p not in MODIFIERS for p in parts[:-1]):
        return None
    return parts


def valid_key(text: str) -> bool:
    return parse_combo(text) is not None


# ---- SendInput ----
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008
MAPVK_VK_TO_VSC = 0


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("padding", ctypes.c_byte * 32)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)


def _event(name: str, up: bool) -> INPUT:
    scan = user32.MapVirtualKeyW(VK[name], MAPVK_VK_TO_VSC)
    flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if up else 0) | (KEYEVENTF_EXTENDEDKEY if name in EXTENDED else 0)
    return INPUT(type=INPUT_KEYBOARD, u=_INPUTUNION(ki=KEYBDINPUT(wVk=0, wScan=scan, dwFlags=flags)))


def send_combo(parts: list[str], down: bool) -> bool:
    """押すときは修飾キーから、離すときは逆順に送る。"""
    order = parts if down else list(reversed(parts))
    events = (INPUT * len(order))(*(_event(p, not down) for p in order))
    return user32.SendInput(len(order), events, ctypes.sizeof(INPUT)) == len(order)


# ---- ウィンドウ ----
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.IsWindowVisible.argtypes = (wintypes.HWND,)
user32.IsIconic.argtypes = (wintypes.HWND,)
user32.ShowWindow.argtypes = (wintypes.HWND, ctypes.c_int)
user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
SW_RESTORE = 9
_names: dict[int, str] = {}


def _pid_of(hwnd) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _title_of(hwnd) -> str:
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def process_name(pid: int) -> str:
    name = _names.get(pid)
    if name is None:
        try:
            import psutil
            name = psutil.Process(pid).name()
        except Exception:  # noqa: BLE001  終了済み・権限不足
            name = ""
        if len(_names) > 512:
            _names.clear()
        _names[pid] = name
    return name


def matches(hwnd, process: str, title: str) -> bool:
    if not hwnd:
        return False
    if process_name(_pid_of(hwnd)).lower() != process.lower():
        return False
    return not title or title.lower() in _title_of(hwnd).lower()


def foreground_matches(process: str, title: str) -> bool:
    return matches(user32.GetForegroundWindow(), process, title)


def list_windows() -> list[dict]:
    """タイトルを持つ可視のトップレベルウィンドウ。"""
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            title = _title_of(hwnd)
            if title:
                found.append({"process": process_name(_pid_of(hwnd)), "title": title})
        return True

    user32.EnumWindows(enum, 0)
    return sorted((w for w in found if w["process"]), key=lambda w: (w["process"].lower(), w["title"].lower()))


def activate(process: str, title: str) -> bool:
    """一致する最初のウィンドウを前面にする。Windows に拒否された場合は False。"""
    target = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def enum(hwnd, _):
        if user32.IsWindowVisible(hwnd) and matches(hwnd, process, title):
            target.append(hwnd)
            return False
        return True

    user32.EnumWindows(enum, 0)
    if not target:
        return False
    if user32.IsIconic(target[0]):
        user32.ShowWindow(target[0], SW_RESTORE)
    user32.SetForegroundWindow(target[0])
    return foreground_matches(process, title)
