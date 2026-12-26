"""動作状況の別窓(doc_v2/standard_plugins/video_stream/ui_status.md §5)。

プラグインの画面と同じページを `?popup=status` で、Edge のアプリ窓(`--app`)として開く。
**配信用ブラウザとは別のプロファイルで開く**ので、配信用ブラウザ(behaviour_web.md §2)とは関わらない。
開いている間にもう一度頼まれたら、2つ目は開かず、今の窓を手前に出す。
"""

from __future__ import annotations

import ctypes
import subprocess
from pathlib import Path

import browser as browser_mod

SIZE = (560, 900)                        # 開いたときの窓の大きさ(論理ピクセル)
SW_RESTORE = 9
HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOSIZE, SWP_NOMOVE, SWP_SHOWWINDOW = 0x0001, 0x0002, 0x0040


class StatusWindow:
    def __init__(self, profile_dir: Path) -> None:
        self.profile_dir = profile_dir
        self.proc: subprocess.Popen | None = None

    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def open(self, url: str) -> str:
        """開く。開いていれば手前に出す。開けなかったときは理由(`edge_missing` / `failed`)を返す。"""
        if self.alive():
            self.raise_window()
            return ""
        edge = browser_mod.find_edge()
        if edge is None:
            return "edge_missing"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        args = [str(edge), "--app=" + url,
                "--user-data-dir=" + str(self.profile_dir),
                "--window-size={},{}".format(*SIZE),
                "--no-first-run", "--no-default-browser-check", "--disable-sync",
                "--disable-features=msEdgeSidebarV2,msHubApps,msWelcomePage,Translate"]
        try:
            self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.proc = None
            return "failed"
        return ""

    def raise_window(self) -> None:
        """今の窓を手前に出す。

        **前面にするのではなく、重なりの順を上げるだけにする。** 押したのは本体の画面(別のプロセス)なので、
        Windows は `SetForegroundWindow` を断る。いちど最前面にしてすぐ戻すと、他の窓の手前に来る。"""
        user32 = ctypes.windll.user32
        pid = self.proc.pid if self.proc else 0
        found = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def visit(hwnd, _arg):
            owner = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(ctypes.c_void_p(hwnd), ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
                found.append(hwnd)
            return True
        user32.EnumWindows(visit, None)
        flags = SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
        for hwnd in found:
            handle = ctypes.c_void_p(hwnd)
            if user32.IsIconic(handle):
                user32.ShowWindow(handle, SW_RESTORE)
            user32.SetWindowPos(handle, ctypes.c_void_p(HWND_TOPMOST), 0, 0, 0, 0, flags)
            user32.SetWindowPos(handle, ctypes.c_void_p(HWND_NOTOPMOST), 0, 0, 0, 0, flags)

    def close(self) -> None:
        """プラグインが終わるときに閉じる(窓だけが残らないようにする)。"""
        proc, self.proc = self.proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            proc.kill()
