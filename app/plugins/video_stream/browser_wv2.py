"""配信用ブラウザ(WebView2 版・doc_v2/standard_plugins/video_stream/behaviour_web.md)。

**`browser.py`(Edge の窓を借りてはめ込む道)と同じ口を持つ。** どちらを使うかは設定の
`web.engine` で決め、`main.py` が選ぶ。中身は `webview2.py` の `WebView` である。

こちらの道では、はめ込み・題名の帯の切り落とし・入力のキューを繋ぐ細工が**すべて要らない。**
窓の中身がこちらのものなので、大きさは矩形を渡すだけ、フォーカスは `MoveFocus()` で足りる。

**WebView2 は窓のスレッドからしか触れない**ので、操作はすべて `Frame.invoke()` を通す。
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from pathlib import Path

import browser_frame
import webview2
from browser import SHIM                             # 疑似全画面の仕掛けは Edge の道と同じものを使う

START_TIMEOUT_S = 25.0
POLL_S = 0.5


def browser_args(web: dict) -> str:
    """起動フラグ。**環境変数で渡す**ので、変えるには作り直す(behaviour_web.md §9)。"""
    flags = ["--autoplay-policy=no-user-gesture-required"]
    if not web.get("gpu", True):
        flags += ["--disable-gpu", "--disable-gpu-compositing"]
    if not web.get("video_decode", True):
        flags += ["--disable-accelerated-video-decode"]
    return " ".join(flags)


class Browser:
    """配信用ブラウザ(WebView2)。`browser.Browser` と同じ使い方ができる。"""

    def __init__(self, data_dir: Path, cache_dir: Path, on_log=None, t=None, on_ui=None) -> None:
        self.profile_dir = Path(data_dir) / "webview2"
        self.cache_dir = Path(cache_dir) / "webview2"
        self.on_log = on_log
        self.t = t or (lambda key: key)
        self.on_ui = on_ui
        self.frame: browser_frame.Frame | None = None
        self.view: webview2.WebView | None = None
        self._ops: queue.Queue = queue.Queue()
        self.hwnd = 0                                # 取り込む窓(自前の窓)
        self.child_hwnd = 0                          # この道では子窓を持たない
        self.web: dict = {}
        self.state: dict = {}
        self.error = ""
        self.flags = ""
        self.browser_pid = 0
        self.log: deque = deque(maxlen=50)
        self._ready = threading.Event()
        self._stop = threading.Event()

    # ---- 状態 ----
    def running(self) -> bool:
        return bool(self.frame is not None and self.frame.hwnd and self.view is not None
                    and self.view.ready)

    def pid(self) -> int:
        """ブラウザのプロセス(`msedgewebview2.exe`)。**普段の Edge とは別のアプリである。**"""
        return self.browser_pid

    def info(self) -> dict:
        s = self.state
        return {"running": self.running(), "error": self.error, "hwnd": self.hwnd,
                "url": s.get("url", ""), "title": s.get("title", ""), "rect": s.get("rect", []),
                "inner": s.get("inner", []), "fullscreen": False,
                "visible": bool(self.frame is not None and self.frame.visible()),
                "zoom": float(self.web.get("zoom", 1.0)),
                "flags": self.flags, "log": list(self.log)[-5:]}

    def rect(self) -> dict:
        return self.frame.page_rect_screen() if self.frame is not None else {}

    def page_rect_client(self) -> tuple:
        return self.frame.page_rect_client() if self.frame is not None else ()

    def window_title(self) -> str:
        from probe import window_text
        return window_text(self.hwnd) if self.hwnd else ""

    # ---- 出し入れ ----
    def open(self, web: dict) -> bool:
        if self.running():
            self.send("show")
            return True
        self.close()
        reason = webview2.available()
        if reason:
            self.error = reason
            return False
        self.error, self.state, self.web = "", {}, dict(web)
        self.flags = browser_args(web)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()

        self.frame = browser_frame.Frame(self.t, self._frame_op)
        self.frame.on_note = self._log
        # **準備中は窓を出さない。** ページを載せ終わってから出す(behaviour_web.md §2)
        if not self.frame.open((web.get("width", 1280), web.get("height", 720)),
                               self.t("frame.title"), hidden=True):
            self.frame = None
            self.error = "frame_failed"
            return False
        self.frame.set_favourites(web.get("favourites") or [])
        self.hwnd = self.frame.hwnd

        self.view = webview2.WebView(on_log=self._log)
        self._ready.clear()
        self.frame.invoke(lambda: self.view.create(self.frame.hwnd, self.profile_dir,
                                                   self.flags, self._on_ready))
        if not self._ready.wait(START_TIMEOUT_S) or not self.view.ready:
            self.error = self.view.error or "webview2_timeout"
            self.close()
            return False
        self.frame.show()                            # 準備が済んだので、ここで初めて出す
        # **窓を出したあとで WebView2 に見えていることを知らせる。** 隠した窓の中で作った WebView2 は、
        # 知らせないと窓を出しても何も描かない。フォーカスは見えるようにしてから渡す
        view = self.view
        self.frame.invoke(lambda: (view.set_visible(True), view.focus()))
        self._log("open: {:.0f}ms / {}".format((time.monotonic() - started) * 1000,
                                               webview2.version()))
        self._stop.clear()
        threading.Thread(target=self._poll_loop, name="wv2-poll", daemon=True).start()
        threading.Thread(target=self._op_loop, name="wv2-ops", daemon=True).start()
        return True

    def _on_ready(self) -> None:
        """WebView2 が出来上がった(窓のスレッド)。ここで枠に合わせ、仕掛けを入れて開く。"""
        frame, view = self.frame, self.view
        if frame is None or view is None:
            return
        frame.page_focus = view.focus                # フォーカスは MoveFocus() で渡す
        view.set_visible(False)                      # 準備中は見えていない扱い(窓を出したあとで入れる)
        view.fix_scale()                             # 画面の拡大率を打ち消す(枠の大きさ = ページの大きさ)
        self._fit()
        view.add_script(SHIM)                        # 疑似全画面(behaviour_web.md §8)
        view.set_zoom(float(self.web.get("zoom", 1.0)))
        self.browser_pid = view.browser_pid()
        view.navigate(self.web.get("home_url", "about:blank"))
        view.focus()
        self._ready.set()

    def _fit(self) -> None:
        """ページの場所を枠に合わせる(窓のスレッド)。**矩形を渡すだけで済む。**"""
        frame, view = self.frame, self.view
        if frame is None or view is None:
            return
        x, y, width, height = frame.page_rect_client()
        view.set_bounds(x, y, width, height)

    def close(self) -> None:
        self._stop.set()
        frame, view = self.frame, self.view
        if frame is not None and view is not None and frame.hwnd:
            done = threading.Event()

            def shut():
                view.close()
                done.set()

            frame.invoke(shut)                       # 窓のスレッドで閉じる(COM の決まり)
            done.wait(4.0)
        elif view is not None:
            view.close()
        if frame is not None:
            frame.page_focus = None
            frame.close()
        self.frame, self.view = None, None
        self.hwnd, self.browser_pid = 0, 0
        self.state = {}

    # ---- 操作 ----
    def _frame_op(self, op: str, **fields) -> None:
        self._ops.put((op, fields))

    def _op_loop(self) -> None:
        while not self._stop.is_set():
            try:
                op, fields = self._ops.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self.on_ui is not None:
                    self.on_ui(op, **fields)
                else:
                    self.send(op, **fields)
            except Exception as e:  # noqa: BLE001
                self._log("{}: {!r}".format(op, e))

    def send(self, op: str, **fields) -> None:
        if not self.running():
            return
        frame, view = self.frame, self.view
        if op == "navigate":
            url = str(fields.get("url", "")).strip()
            if url and "://" not in url and not url.startswith(("about:", "data:")):
                url = "https://" + url
            frame.invoke(lambda: view.navigate(url))
        elif op == "back":
            frame.invoke(view.back)
        elif op == "forward":
            frame.invoke(view.forward)
        elif op == "reload":
            frame.invoke(view.reload)
        elif op == "stop":
            frame.invoke(view.stop)
        elif op == "show":
            frame.show()
        elif op == "clear_data":
            frame.invoke(lambda: (view.cdp("Network.clearBrowserCookies"),
                                  view.cdp("Network.clearBrowserCache")))
            self._log("cleared")

    def apply(self, web: dict) -> bool:
        """設定を反映する。起動フラグが変わるときだけ作り直す(戻り値 True)。"""
        if not self.running():
            self.web = dict(web)
            return False
        if browser_args(web) != self.flags:
            self.close()
            self.open(web)
            return True
        self.web = dict(web)
        frame = self.frame
        frame.set_favourites(web.get("favourites") or [])
        page = (int(web.get("width", 1280)), int(web.get("height", 720)))
        if page != frame.page:
            frame.resize(page)
            frame.invoke(self._fit)
        self.apply_page()
        return False

    def apply_page(self) -> None:
        """拡大率。**WebView2 は正式な仕掛けを持っているので、ページを移っても効いたままである。**"""
        frame, view = self.frame, self.view
        if frame is None or view is None:
            return
        frame.invoke(lambda: view.set_zoom(float(self.web.get("zoom", 1.0))))

    # ---- 見張り ----
    def _poll_loop(self) -> None:
        while not self._stop.wait(POLL_S):
            frame, view = self.frame, self.view
            if frame is None or view is None or not frame.hwnd:
                self.error = self.error or "browser_exited"
                return
            frame.invoke(self._poll_once)

    def _poll_once(self) -> None:
        """窓のスレッドで、ページの様子を読んでツールバーへ映す。"""
        frame, view = self.frame, self.view
        if frame is None or view is None or not view.ready:
            return
        page = view.state()
        url = page.get("url", "")
        saved = [str(f.get("url", "")).lower() for f in (self.web.get("favourites") or [])]
        frame.set_state(url, page.get("can_back", False), page.get("can_forward", False),
                        float(self.web.get("zoom", 1.0)), url.lower() in saved)
        frame.set_title(page.get("title") or self.t("frame.title"))
        rect = frame.page_rect_screen()
        self.state = {"url": url, "title": page.get("title", ""),
                      "inner": [frame.page[0], frame.page[1]], "fullscreen": False,
                      "visible": frame.visible(),
                      "rect": [rect["x"], rect["y"], rect["width"], rect["height"]] if rect else []}

    def _log(self, text: str) -> None:
        self.log.append({"at": time.time(), "text": text[:300]})
        if self.on_log:
            try:
                self.on_log(text)
            except Exception:  # noqa: BLE001
                pass
