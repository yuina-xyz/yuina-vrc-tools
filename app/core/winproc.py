"""Windows 固有の処理: 多重起動防止・Job Object・プロセスツリーの終了(doc_v2/core/01_architecture.md §5, §6)。"""

from __future__ import annotations

import ctypes
import subprocess

import psutil
import win32api
import win32con
import win32event
import win32gui
import win32job
import winerror

from . import DEV

MUTEX_NAME = r"Global\YuinaVrcTools_SingleInstance"      # 通常版と開発用で共通。同時に動かさない
APP_ID = "yuina.YuinaVrcTools.Dev" if DEV else "yuina.YuinaVrcTools"          # installer\\setup.iss のショートカットと同じにする
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000


class SingleInstance:
    def __init__(self) -> None:
        self.handle = win32event.CreateMutex(None, False, MUTEX_NAME)
        self.already_running = win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS

    def release(self) -> None:
        if self.handle:
            win32api.CloseHandle(self.handle)
            self.handle = None


def set_app_id() -> None:
    """タスクバーで Python ではなくこのアプリとして扱わせる(アイコンと、ピン留めしたときの起動先)。"""
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)


def window_exists(title: str) -> bool:
    return bool(win32gui.FindWindow(None, title))


def tell(title: str, text: str) -> None:
    """本体の画面を作る前に、1つだけ伝える。"""
    win32gui.MessageBox(0, text, title, win32con.MB_OK | win32con.MB_ICONINFORMATION | win32con.MB_SETFOREGROUND)


def bring_existing_to_front(title: str) -> bool:
    hwnd = win32gui.FindWindow(None, title)
    if not hwnd:
        return False
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except win32gui.error:
        return False
    return True


class KillOnCloseJob:
    """本体が終了するとハンドルが閉じられ、OS が所属プロセスを全て終了させる。"""

    def __init__(self) -> None:
        self.handle = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(self.handle, win32job.JobObjectExtendedLimitInformation, info)

    def spawn(self, argv: list[str], env: dict, cwd: str) -> subprocess.Popen:
        """中断状態で起動し、Job Object へ割り当ててから再開する。

        venv の Scripts\\python.exe は実インタプリタを子プロセスとして起動するランチャーなので、
        割り当てより先に子が生まれないよう中断状態で起動する(子は Job を継承する)。
        """
        proc = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW)
        try:
            win32job.AssignProcessToJobObject(self.handle, int(proc._handle))
        finally:
            psutil.Process(proc.pid).resume()
        return proc


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        root = psutil.Process(proc.pid)
        children = root.children(recursive=True)
    except psutil.Error:
        children = []
    for p in children:
        try:
            p.kill()
        except psutil.Error:
            pass
    try:
        proc.kill()
    except OSError:
        pass
