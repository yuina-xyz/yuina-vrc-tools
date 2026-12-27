"""画面の取り込み(doc_v2/standard_plugins/image_share/behaviour_library.md §5)。

取り込む範囲は2つ。どちらも**カウント終了時**のアクティブなウィンドウを基準にする。

    screen  そのウィンドウが載っているモニター1枚ぜんぶ
    window  そのウィンドウ1つ(見た目どおりの大きさ。影の分は含めない)

取り込むのは画面に出ている絵そのものなので、手前に別のウィンドウが重なっていればそれも写る。
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

DWMWA_EXTENDED_FRAME_BOUNDS = 9
MONITOR_DEFAULTTOPRIMARY = 1
SW_MINIMIZE = 6
SW_RESTORE = 9

_dpi_done = False


def _prepare() -> None:
    """モニターごとの拡大率(DPI)をこのプロセスに知らせる。

    知らせないと、Windows が座標と画面の大きさを拡大率で割った値で返すため、
    ウィンドウの位置と取り込んだ画像の位置がずれる。プロセスに1回だけ効く。
    """
    global _dpi_done
    if _dpi_done:
        return
    _dpi_done = True
    try:
        fn = ctypes.windll.user32.SetProcessDpiAwarenessContext     # Windows 10 1703 以降
        fn.argtypes = [ctypes.c_ssize_t]
        if fn(-4):                                                  # PER_MONITOR_AWARE_V2
            return
    except (AttributeError, OSError):
        pass
    try:
        if ctypes.windll.shcore.SetProcessDpiAwareness(2) == 0:     # Windows 8.1 以降
            return
    except (AttributeError, OSError):
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def launcher_window() -> int:
    """本体(このプラグインを起動した親プロセス)の主ウィンドウ。見つからなければ 0。"""
    try:
        import win32gui
        import win32process
    except ImportError:
        return 0
    want, found = os.getppid(), []

    def visit(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.GetParent(hwnd):
                return True
            if win32process.GetWindowThreadProcessId(hwnd)[1] == want and win32gui.GetWindowText(hwnd):
                found.append(hwnd)
        except Exception:  # noqa: BLE001  列挙の途中で閉じたウィンドウ
            pass
        return True

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:  # noqa: BLE001
        return 0
    return found[0] if found else 0


def hide(hwnd: int) -> bool:
    """本体のウィンドウを最小化する。もともと最小化されていたら何もしない(戻すときに勝手に開かないため)。"""
    try:
        import win32gui
        if not hwnd or win32gui.IsIconic(hwnd):
            return False
        win32gui.ShowWindow(hwnd, SW_MINIMIZE)
        return True
    except Exception:  # noqa: BLE001
        return False


def restore(hwnd: int) -> None:
    try:
        import win32gui
        win32gui.ShowWindow(hwnd, SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001  前面へ出せないことがある(最小化は戻っている)
        pass


def _virtual_screen() -> tuple[int, int, int, int]:
    """すべてのモニターを含む範囲(左上は負の値になることがある)。"""
    g = ctypes.windll.user32.GetSystemMetrics
    left, top, width, height = g(76), g(77), g(78), g(79)   # SM_XVIRTUALSCREEN ほか
    return left, top, left + width, top + height


def _window_box(hwnd: int) -> tuple[int, int, int, int] | None:
    """ウィンドウの見た目どおりの範囲。Windows 10 以降は GetWindowRect が影の分まで含むので、
    影を含まない範囲(DWM の拡張フレーム)を先に使う。"""
    rect = wintypes.RECT()
    try:
        ok = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd), ctypes.c_uint(DWMWA_EXTENDED_FRAME_BOUNDS),
            ctypes.byref(rect), ctypes.sizeof(rect)) == 0
    except (AttributeError, OSError):
        ok = False
    if not ok:
        try:
            import win32gui
            rect.left, rect.top, rect.right, rect.bottom = win32gui.GetWindowRect(hwnd)
        except Exception:  # noqa: BLE001
            return None
    return rect.left, rect.top, rect.right, rect.bottom


def _monitor_box(hwnd: int) -> tuple[int, int, int, int] | None:
    """そのウィンドウが載っているモニター1枚の範囲(ウィンドウが無ければ主モニター)。"""
    try:
        import win32api
        monitor = win32api.MonitorFromWindow(hwnd, MONITOR_DEFAULTTOPRIMARY)
        return tuple(win32api.GetMonitorInfo(monitor)["Monitor"])
    except Exception:  # noqa: BLE001
        return None


def _clip(box: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """画面の外へはみ出した分は取り込めないので、すべてのモニターの範囲で切る。"""
    vl, vt, vr, vb = _virtual_screen()
    left, top, right, bottom = max(box[0], vl), max(box[1], vt), min(box[2], vr), min(box[3], vb)
    return (left, top, right, bottom) if right - left >= 1 and bottom - top >= 1 else None


def grab(mode: str):
    """画面を取り込む。戻り値は (PIL.Image, "") か (None, 文言のキー)。"""
    _prepare()
    try:
        from PIL import ImageGrab
    except ImportError:
        return None, "error.capture_failed"
    try:
        import win32gui
        hwnd = win32gui.GetForegroundWindow()
        iconic = bool(hwnd) and win32gui.IsIconic(hwnd)
    except Exception:  # noqa: BLE001
        hwnd, iconic = 0, False
    if mode == "window":
        if not hwnd or iconic:
            return None, "error.capture_no_window"
        box = _window_box(hwnd)
    else:
        box = _monitor_box(0 if iconic else hwnd)
    box = _clip(box) if box else None
    if box is None:
        return None, "error.capture_no_window" if mode == "window" else "error.capture_failed"
    try:
        return ImageGrab.grab(bbox=box, all_screens=True), ""
    except Exception:  # noqa: BLE001  画面を読めない(ロック中など)
        return None, "error.capture_failed"
