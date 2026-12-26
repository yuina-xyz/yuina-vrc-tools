"""配信用ブラウザ(Microsoft Edge)の操作(doc_v2/standard_plugins/video_stream/behaviour_web.md)。

Edge を**このツール専用のプロファイル**・アプリ窓で起動し、**自前の窓(`browser_frame.py`)へ
はめ込んで**、Chrome DevTools Protocol(CDP)で操作する。

- 取り込むのは自前の窓で、その中のページの部分だけを切り出す(同 §4)。
- 中身(ページの表示領域)の大きさを、実ピクセルで指定どおりに保つ
  (`--force-device-scale-factor=1` で画面の拡大率を打ち消し、はめ込んだ窓を詰めて合わせる)。
- ページの全画面の要求は、枠の中の「疑似全画面」に差し替える(配信する範囲を変えない)。
- ハードウェア支援の切り替えは Edge の起動フラグなので、開き直して反映する。
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

import browser_frame

CREATE_NO_WINDOW = 0x08000000
MARKER = "yuina-video-stream"                  # 起動直後のページの題名。この題名の窓と CDP のページを探す
START_TIMEOUT_S = 25.0
OFFSCREEN = -32000                             # はめ込む前の Edge の窓を置く位置(どの画面にも映らない)
POLL_S = 0.5
EDGE_PATHS = (r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
              r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
              r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe")

# ページへ入れる小さな仕掛け。全画面の要求を枠の中に留め、ページの拡大率を切り替える
SHIM = r"""(() => {
  if (window.__vs) return;
  const vs = window.__vs = {zoom: 1, fs: null};
  // **疑似全画面の間は拡大を外す。** ページ全体の zoom は全画面にした要素の 100vw / 100vh も拡大するので、
  // 要素が表示領域からはみ出してスクロールバーが残る。戻したらかけ直す
  const apply = () => {
    const root = document.documentElement;
    if (!root) return;
    if (vs.zoom !== 1 && !vs.fs) root.style.zoom = String(vs.zoom); else root.style.removeProperty('zoom');
  };
  vs.set = (zoom) => { vs.zoom = Number(zoom) || 1; apply(); };
  const fire = (el) => {
    el.dispatchEvent(new Event('fullscreenchange', {bubbles: true}));
    el.dispatchEvent(new Event('webkitfullscreenchange', {bubbles: true}));
  };
  // 全画面にした要素の後ろに敷く黒い下地。要素そのものの背景は変えない(変えると中身が消える)。
  // **要素と同じ親に、要素の直前へ入れる。** body へ足すと、要素が祖先の重なり文脈に閉じ込められている
  // ページ(YouTube など)では下地が要素の上に来てしまい、画面が真っ黒になる
  const backdrop = document.createElement('div');
  backdrop.style.cssText = 'position:fixed;inset:0;background:#000;z-index:2147483646;';
  // 祖先が transform / filter / contain などを持つと、要素は fixed でも表示領域いっぱいに広がれない。
  // 全画面の間だけ打ち消し、戻すときに元へ返す
  const ESCAPE = ';transform:none!important;filter:none!important;backdrop-filter:none!important;' +
    'perspective:none!important;contain:none!important;content-visibility:visible!important;' +
    'will-change:auto!important;clip-path:none!important;mask:none!important;overflow:visible!important;' +
    'opacity:1!important;';
  const escape = (el) => {
    const kept = [];
    for (let p = el.parentElement; p && p !== document.documentElement; p = p.parentElement) {
      kept.push([p, p.getAttribute('style')]);
      p.style.cssText += ESCAPE;
    }
    return kept;
  };
  const restore = (kept) => {
    for (const [p, css] of kept) { if (css === null) p.removeAttribute('style'); else p.setAttribute('style', css); }
  };
  // 全画面の間はページのスクロールバーを出さない。<html> の overflow だけを差し替え、戻すときに元へ返す
  const lock = () => {
    const root = document.documentElement;
    const kept = [root.style.getPropertyValue('overflow'), root.style.getPropertyPriority('overflow')];
    root.style.setProperty('overflow', 'hidden', 'important');
    return kept;
  };
  const unlock = ([value, priority]) => {
    const root = document.documentElement;
    if (value) root.style.setProperty('overflow', value, priority); else root.style.removeProperty('overflow');
  };
  const leave = () => {
    if (!vs.fs) return Promise.resolve();
    const {el, css, kept, overflow} = vs.fs; vs.fs = null;
    backdrop.remove();
    restore(kept);
    unlock(overflow);
    apply();
    if (css === null) el.removeAttribute('style'); else el.setAttribute('style', css);
    fire(el);
    return Promise.resolve();
  };
  const enter = (el) => {
    if (vs.fs && vs.fs.el !== el) leave();
    if (!vs.fs) vs.fs = {el, css: el.getAttribute('style'), kept: escape(el), overflow: lock()};
    apply();
    el.style.cssText += ';position:fixed!important;inset:0!important;width:100vw!important;height:100vh!important;' +
      'max-width:none!important;max-height:none!important;margin:0!important;transform:none!important;' +
      'z-index:2147483647!important;object-fit:contain;';
    // <html> そのものを全画面にされたときは、下地を入れる先が無いので背景で黒くする
    if (el.parentElement) el.parentElement.insertBefore(backdrop, el);
    else el.style.cssText += ';background:#000!important;';
    fire(el);
    return Promise.resolve();
  };
  const current = () => (vs.fs ? vs.fs.el : null);
  for (const name of ['fullscreenElement', 'webkitFullscreenElement', 'webkitCurrentFullScreenElement']) {
    Object.defineProperty(document, name, {configurable: true, get: current});
  }
  for (const name of ['fullscreenEnabled', 'webkitFullscreenEnabled']) {
    Object.defineProperty(document, name, {configurable: true, get: () => true});
  }
  Object.defineProperty(document, 'webkitIsFullScreen', {configurable: true, get: () => !!vs.fs});
  const request = function () { return enter(this); };
  Element.prototype.requestFullscreen = request;
  Element.prototype.webkitRequestFullscreen = request;
  Element.prototype.webkitRequestFullScreen = request;
  document.exitFullscreen = leave;
  document.webkitExitFullscreen = leave;
  document.webkitCancelFullScreen = leave;
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && vs.fs) leave(); }, true);
})();"""

# 状態を読む式。**読むついでに拡大率をかけ直す**ので、ページを移っても拡大が戻らない
STATE_JS = ("(z => {{ if (window.__vs) window.__vs.set(z);"
            " return JSON.stringify([location.href, document.title, innerWidth, innerHeight,"
            " !!(window.__vs && window.__vs.fs)]); }})({zoom})")


def find_edge() -> Path | None:
    for raw in EDGE_PATHS:
        path = Path(os.path.expandvars(raw))
        if path.is_file():
            return path
    return None


def chromium_flags(web: dict) -> list:
    """ハードウェア支援の入り切り。Edge の起動フラグなので、変えるには開き直す。"""
    flags = ["--autoplay-policy=no-user-gesture-required"]
    if not web.get("gpu", True):
        # GPU で描くのをやめる。取り込んだ中身が黒くなる環境で効くことがある
        flags += ["--disable-gpu", "--disable-gpu-compositing"]
    if not web.get("video_decode", True):
        flags += ["--disable-accelerated-video-decode"]
    return flags


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http_json(url: str, timeout: float = 2.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class Cdp:
    """1つのページへの CDP 接続。呼び出しは直列にし、応答の id で突き合わせる(イベントは読み捨てる)。"""

    def __init__(self, ws_url: str) -> None:
        import websocket                      # websocket-client。遅れて import する(無くても他の配信元は動く)
        self.ws = websocket.create_connection(ws_url, timeout=5, suppress_origin=True)
        self.lock = threading.Lock()
        self.next_id = 0

    def call(self, method: str, **params) -> dict:
        with self.lock:
            self.next_id += 1
            mid = self.next_id
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
            while True:
                msg = json.loads(self.ws.recv())
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise RuntimeError(msg["error"].get("message", "cdp error"))
                    return msg.get("result", {})

    def state(self, zoom: float):
        """ページの状態を読み、あわせて拡大率をかけ直す。"""
        return self.evaluate(STATE_JS.format(zoom=float(zoom)))

    def evaluate(self, expression: str):
        r = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=False)
        return r.get("result", {}).get("value")

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:  # noqa: BLE001
            pass


class Browser:
    def __init__(self, data_dir: Path, cache_dir: Path, on_log=None, t=None, on_ui=None) -> None:
        self.profile_dir = Path(data_dir) / "edge"
        self.cache_dir = Path(cache_dir) / "edge"
        self.on_log = on_log
        self.t = t or (lambda key: key)            # ツールバーの文言(i18n)
        self.on_ui = on_ui                         # ツールバーからの操作を main.py へ渡す
        self.frame: browser_frame.Frame | None = None
        self._ops: queue.Queue = queue.Queue()
        self.proc: subprocess.Popen | None = None
        self.cdp: Cdp | None = None
        self.port = 0
        self.target_id = ""
        self.zoom_script = ""                      # 新しいページへ拡大率をかける仕掛けの番号
        self.hwnd = 0                              # 取り込む窓(自前の窓)
        self.child_hwnd = 0                        # はめ込んだ Edge の窓
        self.web: dict = {}
        self.state: dict = {}
        self.error = ""
        self.flags = ""
        self.log: deque = deque(maxlen=50)
        self._marks: list = []                     # 開くまでの内訳(どこで待っているかを知るため)
        self._mark_at = 0.0
        self._stop = threading.Event()

    def _mark(self, name: str) -> None:
        """開くまでにかかった時間を、段ごとに控える。**遅いときにどこで待っているかが分かる。**"""
        now = time.monotonic()
        self._marks.append((name, now - self._mark_at))
        self._mark_at = now

    # ---- 状態 ----
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.cdp is not None

    def pid(self) -> int:
        """ブラウザのプロセス。アプリ音声の出力先の振り分けに使う(approute.py)。"""
        proc = self.proc
        return proc.pid if proc is not None and proc.poll() is None else 0

    def info(self) -> dict:
        s = self.state
        return {"running": self.running(), "error": self.error, "hwnd": self.hwnd,
                "url": s.get("url", ""), "title": s.get("title", ""), "rect": s.get("rect", []),
                "inner": s.get("inner", []), "fullscreen": bool(s.get("fullscreen")),
                "zoom": float(self.web.get("zoom", 1.0)),
                "visible": bool(s.get("visible", True)),
                "flags": self.flags, "log": list(self.log)[-5:]}

    def rect(self) -> dict:
        """ページの表示領域の位置と大きさ(実ピクセル)。取り込みの範囲に使う。"""
        r = self.state.get("rect") or []
        if len(r) == 4 and r[2] > 0 and r[3] > 0:
            return {"x": r[0], "y": r[1], "width": r[2], "height": r[3]}
        return {}

    def _frame_op(self, op: str, **fields) -> None:
        """ツールバーからの操作。**窓のスレッドで CDP を叩かない**(behaviour_web.md §5)ので、
        ここでは渡すだけにして、別のスレッドで処理する。"""
        self._ops.put((op, fields))

    def _op_loop(self) -> None:
        while not self._stop.is_set():
            try:
                op, fields = self._ops.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if self.on_ui is not None:
                    self.on_ui(op, **fields)       # 設定を触るもの(ホーム・拡大率・お気に入り)を含む
                else:
                    self.send(op, **fields)
            except Exception as e:                 # noqa: BLE001
                self._log("{}: {!r}".format(op, e))

    def window_title(self) -> str:
        from probe import window_text           # Unicode で読む(win32gui は ANSI で化ける)
        return window_text(self.hwnd) if self.hwnd else ""

    # ---- 起動・停止 ----
    def open(self, web: dict) -> bool:
        if self.running():
            self.send("show")
            return True
        self._marks, self._mark_at = [], time.monotonic()
        self.close()
        self._mark("close")
        edge = find_edge()
        if edge is None:
            self.error = "edge_missing"
            return False
        try:
            import websocket  # noqa: F401
        except ImportError:
            self.error = "websocket_missing"
            return False
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.error, self.state, self.hwnd, self.web = "", {}, 0, dict(web)
        # **入れ物の窓を先に作る。** Edge はこの窓の子として入る(behaviour_web.md §4)
        self.frame = browser_frame.Frame(self.t, self._frame_op)
        self.frame.on_note = self._log
        # **準備中は窓を出さない。** ページを載せ終わってから出す(behaviour_web.md §2)
        if not self.frame.open((web.get("width", 1280), web.get("height", 720)), self.t("frame.title"),
                               hidden=True):
            self.frame = None
            self.error = "frame_failed"
            return False
        self.frame.set_favourites(web.get("favourites") or [])
        self.hwnd = self.frame.hwnd
        self._mark("frame")
        self.port = _free_port()
        flags = chromium_flags(web)
        self.flags = " ".join(flags)
        start = "data:text/html,<title>{}</title><body style='background:%23000'></body>".format(MARKER)
        args = [str(edge), "--app=" + start,
                "--user-data-dir=" + str(self.profile_dir), "--disk-cache-dir=" + str(self.cache_dir),
                "--remote-debugging-port={}".format(self.port),
                "--force-device-scale-factor=1",              # CSS の 1px を実ピクセルの 1px にする
                # はめ込むまでの Edge の窓は画面の外に出す(準備中の窓を見せない・behaviour_web.md §2)
                "--window-position={},{}".format(OFFSCREEN, OFFSCREEN),
                "--window-size={},{}".format(web.get("width", 1280), web.get("height", 720)),
                "--no-first-run", "--no-default-browser-check", "--disable-sync",
                "--disable-features=msEdgeSidebarV2,msHubApps,msWelcomePage", *flags]
        try:
            self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            self.error = repr(e)[:200]
            return False
        self._mark("spawn")
        try:
            self._attach(web)
        except Exception as e:  # noqa: BLE001
            self._log("open: {!r}".format(e))
            self.error = self.error or "cdp_failed"
            self.close()
            return False
        self.frame.show()                            # 準備が済んだので、ここで初めて出す
        self._mark("show")
        self._log("open: " + " / ".join("{} {:.0f}ms".format(n, s * 1000) for n, s in self._marks))
        self._stop.clear()
        threading.Thread(target=self._poll_loop, name="edge-poll", daemon=True).start()
        threading.Thread(target=self._op_loop, name="edge-ops", daemon=True).start()
        return True

    def _attach(self, web: dict) -> None:
        deadline = time.monotonic() + START_TIMEOUT_S
        page = None
        while time.monotonic() < deadline and page is None:
            if self.proc.poll() is not None:
                self.error = "browser_exited"
                raise RuntimeError("edge exited")
            try:
                pages = [t for t in _http_json("http://127.0.0.1:{}/json/list".format(self.port))
                         if t.get("type") == "page"]
                page = next((t for t in pages if t.get("title") == MARKER), None)
            except OSError:
                pass
            if page is None:
                time.sleep(0.25)
        if page is None:
            self.error = "browser_timeout"
            raise RuntimeError("no page")
        # 初回起動の案内など、こちらのページ以外は閉じる(専用プロファイルなので他に開いているものは無い)
        for t in pages:
            if t["id"] != page["id"]:
                try:
                    urllib.request.urlopen("http://127.0.0.1:{}/json/close/{}".format(self.port, t["id"]), timeout=2)
                except OSError:
                    pass
        self._mark("cdp")
        self.target_id = page["id"]
        self.cdp = Cdp(page["webSocketDebuggerUrl"])
        self.child_hwnd = self._find_hwnd()
        self._mark("window")
        self.cdp.call("Page.enable")
        self.cdp.call("Page.addScriptToEvaluateOnNewDocument", source=SHIM)
        self.cdp.evaluate(SHIM)
        if not self.child_hwnd:
            self.error = "window_missing"
            raise RuntimeError("no window")
        self.frame.embed(self.child_hwnd)            # 自前の窓へはめ込む
        self.fit_size()
        self._mark("fit")
        self.apply_page()                            # 拡大率を、これから開くページにも効かせる
        # **開くときはいつもホームである**(閉じて開き直したときも同じ・behaviour_web.md §2)
        self.navigate(web.get("home_url", "about:blank"))
        self._mark("navigate")

    def _find_hwnd(self) -> int:
        """この Edge の窓(題名が目印のもの)。取り込み範囲はこの窓から実ピクセルで取る。"""
        try:
            import win32gui
            import win32process
        except ImportError:
            return 0
        found = []

        def visit(hwnd, _arg):
            if win32gui.IsWindowVisible(hwnd) and MARKER in win32gui.GetWindowText(hwnd):
                if win32process.GetWindowThreadProcessId(hwnd)[1] == self.proc.pid:
                    found.append(hwnd)
        for _ in range(20):
            win32gui.EnumWindows(visit, None)
            if found:
                return int(found[0])
            time.sleep(0.2)
        return 0

    def close(self) -> None:
        self._stop.set()
        if self.cdp is not None:
            if not self.web.get("keep_cookies", True):
                try:
                    self.cdp.call("Network.clearBrowserCookies")
                except Exception:  # noqa: BLE001
                    pass
            try:
                self.cdp.call("Browser.close")
            except Exception:  # noqa: BLE001
                pass
            self.cdp.close()
            self.cdp = None
        proc = self.proc
        if proc is not None:
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True,
                               creationflags=CREATE_NO_WINDOW)
        self.proc = None
        frame, self.frame = self.frame, None
        if frame is not None:
            frame.close()
        self.hwnd = self.child_hwnd = 0
        self.state = {}

    # ---- 操作 ----
    def navigate(self, url: str) -> None:
        url = str(url or "").strip()
        if url and "://" not in url and not url.startswith(("about:", "data:")):
            url = "https://" + url
        if url:
            self.cdp.call("Page.navigate", url=url)

    def send(self, op: str, **fields) -> None:
        if not self.running():
            return
        try:
            self._send(op, fields)
        except Exception as e:  # noqa: BLE001
            self._log("{}: {!r}".format(op, e))

    def _send(self, op: str, fields: dict) -> None:
        c = self.cdp
        if op == "navigate":
            self.navigate(fields.get("url", ""))
        elif op in ("back", "forward"):
            h = c.call("Page.getNavigationHistory")
            index = h["currentIndex"] + (-1 if op == "back" else 1)
            if 0 <= index < len(h["entries"]):
                c.call("Page.navigateToHistoryEntry", entryId=h["entries"][index]["id"])
        elif op == "reload":
            c.call("Page.reload")
        elif op == "stop":
            c.call("Page.stopLoading")
        elif op == "show":
            if self.frame is not None:
                self.frame.show()
        elif op == "clear_data":
            c.call("Network.clearBrowserCookies")
            c.call("Network.clearBrowserCache")
            self._log("cleared")
        self.apply_page()

    def apply(self, web: dict) -> bool:
        """設定を反映する。起動フラグが変わるときだけ開き直す(戻り値 True)。"""
        if not self.running():
            self.web = dict(web)
            return False
        if " ".join(chromium_flags(web)) != self.flags:
            self.close()
            self.open(web)
            return True
        self.web = dict(web)
        if self.frame is not None:
            self.frame.set_favourites(web.get("favourites") or [])
            page = (int(web.get("width", 1280)), int(web.get("height", 720)))
            if page != self.frame.page:
                self.frame.resize(page)              # 枠を変えても窓は作り直さない
        self.fit_size()
        self.apply_page()
        return False

    def apply_page(self) -> None:
        """拡大率を、いまのページと**これから開くページの両方**に効かせる(behaviour_web.md §9)。

        新しいページに最初から効かせるため、`Page.addScriptToEvaluateOnNewDocument` に入れ直す。
        入れっぱなしにすると値の違うものが積み上がるので、前のものを外してから足す。
        """
        if self.cdp is None:
            return
        source = "window.__vs && window.__vs.set({})".format(float(self.web.get("zoom", 1.0)))
        try:
            self.cdp.evaluate(source)
            if self.zoom_script:
                self.cdp.call("Page.removeScriptToEvaluateOnNewDocument", identifier=self.zoom_script)
            self.zoom_script = self.cdp.call("Page.addScriptToEvaluateOnNewDocument",
                                             source=source).get("identifier", "")
        except Exception:  # noqa: BLE001
            pass

    def fit_size(self) -> None:
        """ページの表示領域が枠の大きさちょうどになるまで、はめ込んだ窓を詰める(behaviour_web.md §4)。

        そのうえで、Edge がクライアント領域の中に自分で描く題名の帯と左右の余白を測り、
        **ページの部分だけが見えるように**はめ込み直す(同 §1.1)。
        """
        frame = self.frame
        if self.cdp is None or frame is None or not frame.child:
            return
        want = [int(self.web.get("width", 1280)), int(self.web.get("height", 720))]
        for _ in range(3):
            inner = json.loads(self.cdp.state(self.web.get("zoom", 1.0)) or "[0,0,0,0,false]")[2:4]
            if inner[0] < 1 or inner[1] < 1:
                return
            # ページの外にある縁と帯を測り、そのぶんを足した大きさへ窓を変える(1回で合う)
            frame.place_child(frame.child_metrics(inner), want)
            if inner == want:
                return
            time.sleep(0.2)

    # ---- 見張り ----
    def _poll_loop(self) -> None:
        while not self._stop.wait(POLL_S):
            if self.proc is None or self.proc.poll() is not None:
                self.error = self.error or "browser_exited"
                self.cdp = None
                frame, self.frame = self.frame, None
                if frame is not None:
                    frame.close()                    # 中身が消えた入れ物を残さない
                self.hwnd = self.child_hwnd = 0
                return
            if self.cdp is None:
                return
            try:
                self._poll_once()
            except Exception as e:  # noqa: BLE001  ページの移動中は応答しないことがある
                self._log("poll: {!r}".format(e))

    def _poll_once(self) -> None:
        url, title, iw, ih, fs = json.loads(self.cdp.state(self.web.get("zoom", 1.0))
                                            or '["", "", 0, 0, false]')
        frame = self.frame
        if [iw, ih] != [int(self.web.get("width", 1280)), int(self.web.get("height", 720))]:
            self.fit_size()          # Edge が自分で大きさを変えたとき(本物の全画面など)は はめ込みへ戻す
        if frame is not None:
            history = self.cdp.call("Page.getNavigationHistory")
            index, entries = history.get("currentIndex", 0), history.get("entries", [])
            saved = [str(f.get("url", "")).lower() for f in (self.web.get("favourites") or [])]
            frame.set_state(url, index > 0, index + 1 < len(entries),
                            float(self.web.get("zoom", 1.0)), url.lower() in saved)
            frame.set_title(title or self.t("frame.title"))
        rect = frame.page_rect_screen() if frame is not None else {}
        self.state = {"url": url, "title": title, "inner": [iw, ih], "fullscreen": fs,
                      "visible": bool(frame is not None and frame.visible()),
                      "rect": [rect["x"], rect["y"], rect["width"], rect["height"]] if rect else []}

    def page_rect_client(self) -> tuple:
        """取り込みで切り出す四角(自前の窓のクライアント座標)。ツールバーは入らない。"""
        return self.frame.page_rect_client() if self.frame is not None else ()

    def _log(self, text: str) -> None:
        self.log.append({"at": time.time(), "text": text[:300]})
        if self.on_log:
            try:
                self.on_log(text)
            except Exception:  # noqa: BLE001
                pass
