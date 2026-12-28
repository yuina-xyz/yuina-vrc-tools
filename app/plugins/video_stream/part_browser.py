"""配信用ブラウザの用意・開閉・操作・お気に入り(doc_v2/standard_plugins/video_stream/behaviour_web.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import threading

import browser as browser_mod
import browser_frame
import browser_wv2
import config as C


class BrowserMixin:
    def make_browser(self):
        """設定で選んだ作り方のブラウザを用意する(behaviour_web.md §1)。

        - `edge`: PC の Microsoft Edge の窓を借りて、自前の窓へはめ込む(`browser.py`)
        - `webview2`: WebView2 を自前の窓に載せる(`browser_wv2.py`)
        """
        module = browser_wv2 if self.cfg["web"]["engine"] == "webview2" else browser_mod
        return module.Browser(self.data_dir, self.launcher.cache_dir,
                              on_log=lambda text: self.launcher.log("info", "browser: " + text),
                              t=self.cat.t, on_ui=self.browser_op)

    def switch_browser(self) -> None:
        """作り方を変えたとき。**開いていれば閉じてから入れ替える。** 開いている途中なら済むのを待つ。"""
        with self.browser_lock:
            self.route("web", 0, "")
            self.browser.close()
            self.browser = self.make_browser()

    def open_browser(self, show: bool = True) -> bool:
        """配信用ブラウザを開く。開いていれば、`show` のときだけ前面に出す。

        **開いている途中に呼ばれたら、もう1つは開かずにそれが済むのを待つ**(behaviour_web.md §2)。
        """
        with self.browser_lock:
            return self._open_browser_locked(show)

    def open_browser_later(self) -> None:
        """画面のボタンから開く。**開き終わるまで待たずに返し**、途中は `browser.opening` で知らせる。

        開いている途中に押されたときは何もしない(連打で Edge が2つ起動しないように)。
        """
        if not self.browser_lock.acquire(blocking=False):
            return

        def run() -> None:
            try:
                self._open_browser_locked(True)
            except Exception as e:  # noqa: BLE001
                self.launcher.log("warn", "browser: open: {!r}".format(e))
            finally:
                self.browser_opening = False
                self.browser_lock.release()
        self.browser_opening = True                  # 次の `/api/live` から「起動中」になる
        threading.Thread(target=run, name="browser-open", daemon=True).start()

    def _open_browser_locked(self, show: bool) -> bool:
        if self.browser.running():
            if show:
                self.browser.send("show")
            return True
        self.browser_opening = True
        try:
            return self.browser.open(self.cfg["web"])
        finally:
            self.browser_opening = False

    def browser_op(self, op: str, **fields) -> None:
        """配信用ブラウザのツールバーから届いた操作(behaviour_web.md §6・§7)。

        **設定を触るもの(ホーム・拡大率・お気に入り)もここで引き受ける。**
        ブラウザの窓のスレッドとは別のスレッドから呼ばれる。
        """
        web = self.cfg["web"]
        if op == "navigate":
            self.api_browser(None, {"op": "navigate", "url": fields.get("url", "")})
        elif op == "home":
            self.browser.send("navigate", url=web["home_url"])
        elif op == "zoom":
            zoom = browser_frame.next_zoom(float(web["zoom"]), int(fields.get("direction", 1)))
            if zoom != web["zoom"]:
                web["zoom"] = zoom
                self.save_config()
                self.browser.web["zoom"] = zoom
                self.browser.apply_page()
        elif op == "fav_add":
            self.add_favourite(self.browser.state.get("url", ""), self.browser.state.get("title", ""))
        elif op == "close":
            self.api_browser(None, {"op": "close"})
        else:
            self.browser.send(op, **fields)

    def add_favourite(self, url: str, title: str) -> bool:
        """お気に入りへ1件足す。**同じアドレスがあれば足さない**(behaviour_web.md §7)。"""
        url = str(url or "").strip()
        if not url or url.startswith(("about:", "data:")):
            return False
        items = list(self.cfg["web"]["favourites"])
        if any(item["url"].lower() == url.lower() for item in items):
            return False
        items.append({"title": str(title or "").strip() or url, "url": url})
        self.cfg["web"]["favourites"] = C.favourites(items)
        self.save_config()
        self.browser.web["favourites"] = self.cfg["web"]["favourites"]
        if self.browser.frame is not None:
            self.browser.frame.set_favourites(self.cfg["web"]["favourites"])
        return True

    def api_browser(self, _q, body: dict) -> dict:
        op = str(body.get("op", ""))
        if op in ("open", "show"):
            # 開き終わるまで待たない。結果は `/api/live` の `browser` で分かる
            self.open_browser_later()
            return {"ok": True}
        if op == "close":
            if self.browser_opening:
                return {"ok": False, "error": "browser_opening"}   # 開いている途中は閉じない
            self.route("web", 0, "")                      # 終わる前に出力先を既定へ戻す
            self.browser.close()
            return {"ok": True}
        if op == "navigate":
            url = str(body.get("url", "")).strip()
            if not self.browser.running():
                self.open_browser_later()                # 開くときはホームから(behaviour_web.md §2)
            elif url:
                self.browser.send("navigate", url=url)
            return {"ok": True}
        if op == "fav_add":
            added = self.add_favourite(str(body.get("url", "")) or self.browser.state.get("url", ""),
                                       str(body.get("title", "")) or self.browser.state.get("title", ""))
            return {"ok": added, "favourites": self.cfg["web"]["favourites"]}
        if op in ("back", "forward", "reload", "stop", "clear_data"):
            self.browser.send(op)
            return {"ok": True}
        return {"ok": False, "error": "unknown op"}
