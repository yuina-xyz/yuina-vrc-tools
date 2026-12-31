# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 yuina
"""本体との接続を受け持つ小さな補助モジュール(プラグインごとに同じものを同梱する)。

契約: doc_v2/plugin/02_startup_contract.md, 03_control_channel/, 04_link_channel.md, 11_localization.md
本体のコードは import しない(プラグインは本体から独立したプロセス・venv で動く)。
"""

from __future__ import annotations

import json
import os
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.connection import Client
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE_TAG = "en-GB"


# ---------------------------------------------------------------------------
# 表示言語
# ---------------------------------------------------------------------------
class Catalog:
    """プラグイン自身の文言カタログ。本体と同じ形式(i18n/messages.<tag>.json)。
    folder の親(プラグインのフォルダ)の plugin.toml から、名前と ID も文言として渡す。"""

    def __init__(self, folder: Path, lang: str) -> None:
        self.tables: dict[str, dict] = {}
        for f in folder.glob("messages.*.json"):
            tag = f.name[len("messages."):-len(".json")]
            try:
                self.tables[tag.lower()] = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        try:
            with open(folder.parent / "plugin.toml", "rb") as f:
                self.manifest = tomllib.load(f).get("plugin", {})
        except (OSError, ValueError):
            self.manifest = {}
        try:                                       # 更新履歴。無いプラグインもある
            data = json.loads((folder.parent / "changes.json").read_text(encoding="utf-8"))
            self.changes = [e for e in data if isinstance(e, dict) and "version" in e] if isinstance(data, list) else []
        except (OSError, ValueError):
            self.changes = []
        self.lang = self.requested = BASE_TAG
        self.set_lang(lang)

    def set_lang(self, lang: str) -> None:
        """対応していない言語は en-GB へ落とす。地域なしの en へは落とさない。"""
        self.requested = lang or BASE_TAG
        tag = lang or BASE_TAG
        while tag:
            if tag.lower() in self.tables and tag.lower() != "en":
                self.lang = next(t for t in self.tables if t == tag.lower())
                return
            tag = tag.rpartition("-")[0]
            if tag.lower().endswith("-x"):
                tag = tag[:-2]
        self.lang = BASE_TAG.lower()

    @property
    def tag(self) -> str:
        table = self.tables.get(self.lang, {})
        return table.get("_meta", {}).get("tag", BASE_TAG)

    def t(self, key: str, **params) -> str:
        for tag in (self.lang, BASE_TAG.lower()):
            entry = self.tables.get(tag, {}).get(key)
            if entry and "text" in entry:
                text = entry["text"]
                for k, v in params.items():
                    text = text.replace("{" + k + "}", str(v))
                return text
        return key

    def _pick(self, table: dict, default: str) -> str:
        """言語ごとの文の表から、表示言語のものを選ぶ。無ければ default(en-GB の文)。"""
        names = {k.lower(): v for k, v in table.items() if isinstance(v, str)}
        tag = self.requested
        while tag and tag.lower() != BASE_TAG.lower():
            if tag.lower() in names:
                return names[tag.lower()]
            tag = tag.rpartition("-")[0]
            if tag.lower().endswith("-x"):
                tag = tag[:-2]
        return default

    def plugin_name(self) -> str:
        """plugin.toml の name / name_i18n を表示言語で選ぶ(本体の左ペインと同じ名前になる)。素の name は en-GB。"""
        return self._pick(self.manifest.get("name_i18n", {}), str(self.manifest.get("name", "")))

    def strings(self) -> dict:
        keys = set(self.tables.get(BASE_TAG.lower(), {})) - {"_meta"}
        out = {k: self.t(k) for k in keys}
        # 「使い方・情報」のバージョン情報に出す(plugin/09_webview_ui/views.md §2.1.1)
        out["plugin.name"] = self.plugin_name()
        out["plugin.id"] = str(self.manifest.get("id", ""))
        # 更新履歴。これだけは文字列でなく一覧で、common.js の renderChanges() が描く
        out["plugin.changes"] = [{"version": str(e["version"]), "text": self._pick(e, str(e.get(BASE_TAG, "")))}
                                 for e in self.changes]
        return out


# ---------------------------------------------------------------------------
# 本体との接続
# ---------------------------------------------------------------------------
class Launcher:
    def __init__(self, name: str, version: str) -> None:
        env = os.environ
        self.plugin_id = env.get("LAUNCHER_PLUGIN_ID", "")
        self.plugin_dir = Path(env.get("LAUNCHER_PLUGIN_DIR", Path(__file__).parent))
        self.data_dir = Path(env.get("LAUNCHER_DATA_DIR", self.plugin_dir / "_data"))
        self.cache_dir = Path(env.get("LAUNCHER_CACHE_DIR", self.plugin_dir / "_cache"))
        self.theme = env.get("LAUNCHER_THEME", "dark")
        self.lang = env.get("LAUNCHER_LANG", BASE_TAG)
        self.name, self.version = name, version
        key = bytes.fromhex(env["LAUNCHER_AUTHKEY"])
        self.ctrl = Client(env["LAUNCHER_CONTROL_ADDR"], authkey=key)
        self._ctrl_lock = threading.Lock()
        self._link_key = key
        self.link = None
        self._link_lock = threading.Lock()         # 複数のスレッドから publish してよい
        self.stopping = threading.Event()
        self.handlers: dict[str, list] = {}       # type -> [callable(msg)]
        self.on_link = None                       # callable(sender, topic, payload)
        self.link_status: dict = {}
        # 本体が持つ「本体での扱い」(一覧に表示・自動起動)と、その画面に出す文言。
        # hello の直後と、値・表示言語が変わるたびに tool_settings が届く(03_control_channel/to_plugin.md §1)
        self.tool_settings: dict = {}

    # ---- 送信 ----
    def send(self, msg: dict) -> None:
        with self._ctrl_lock:
            try:
                self.ctrl.send(msg)
            except (OSError, EOFError):
                self.stopping.set()

    def hello(self, ui_url: str | None = None) -> None:
        msg = {"type": "hello", "name": self.name, "version": self.version, "pid": os.getpid()}
        if ui_url:
            msg["ui"] = {"url": ui_url}
        self.send(msg)
        addr = os.environ.get("LAUNCHER_LINK_ADDR")
        if addr:                                   # hello の直後にリンクチャネルへ接続する
            self.link = Client(addr, authkey=self._link_key)

    def status(self, state: str, detail: str = "") -> None:
        self.send({"type": "status", "state": state, "detail": detail})

    def activity(self, active: bool, label: str = "") -> None:
        """配信・録画・通話・録音など、止め忘れに注意が必要な動作の開始(True)と終了(False)を知らせる。"""
        self.send({"type": "activity", "active": active, "label": label})

    def badge(self, count: int, label: str = "", kind: str = "message") -> None:
        """未読などの件数を知らせる。count=0 で消す(ユーザーが確認した時点でプラグインが消す)。"""
        self.send({"type": "badge", "kind": kind, "count": count, "label": label})

    def notices(self, items: list[dict]) -> None:
        """いま出しておきたい通知の全件([{"text", "level"}])を送る。送るたびに丸ごと置き換え、空リストで消す。
        level: normal / info / success / warn / error / live / count(03_control_channel/to_core.md §1)。"""
        self.send({"type": "notices", "items": items})

    def media(self, items: list[dict]) -> None:
        """いま使っている音の出力・画面の取得・マイク・配信の全件([{"kind", "muted", "label"}])を送る。
        送るたびに丸ごと置き換え、空リストで消す。kind: audio / screen / mic / stream(03_control_channel/to_core.md §1)。
        本体の左ペインでミュートが押されると "mute" が届くので、切り替えてから送り直す。"""
        self.send({"type": "media", "items": items})

    def log(self, level: str, text: str) -> None:
        self.send({"type": "log", "level": level, "text": text})

    # ---- 本体での扱い(設定画面の共通UIから呼ぶ。03_control_channel/to_core.md §1 の set_tool_settings) ----
    def set_listed(self, listed: bool) -> None:
        """本体の左ペインの一覧に出すかを切り替える。"""
        self.send({"type": "set_tool_settings", "listed": bool(listed)})

    def set_autostart(self, autostart: bool) -> None:
        """本体の起動時に自動で起動するかを切り替える。"""
        self.send({"type": "set_tool_settings", "autostart": bool(autostart)})

    def _api_tool_settings(self, _query: dict, body: dict) -> dict:
        """共通UI用のエンドポイント(`/api/launcher`)。WebServer が自動で登録する。
        POST で変更を要求し、GET で本体から届いている現在値を返す。"""
        if "listed" in body:
            self.set_listed(body["listed"])
        if "autostart" in body:
            self.set_autostart(body["autostart"])
        return {"settings": self.tool_settings}

    def publish(self, topic: str | bytes, payload: bytes) -> None:
        t = topic if isinstance(topic, bytes) else topic.encode("utf-8")
        if self.link is None or len(t) > 255:
            return
        data = bytes([len(t)]) + t + payload
        try:
            with self._link_lock:
                self.link.send_bytes(data)
        except (OSError, EOFError):
            self.stopping.set()

    # ---- 受信 ----
    def on(self, msg_type: str, fn) -> None:
        self.handlers.setdefault(msg_type, []).append(fn)

    def run_background(self) -> None:
        threading.Thread(target=self._control_loop, name="control", daemon=True).start()
        if self.link is not None:
            threading.Thread(target=self._link_loop, name="link", daemon=True).start()

    def _control_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                msg = self.ctrl.recv()
            except (EOFError, OSError):
                break                               # 本体が落ちた
            t = msg.get("type") if isinstance(msg, dict) else None
            if t == "ping":
                self.send({"type": "pong", "seq": msg["seq"]})    # 遅らせない
                continue
            if t == "theme_changed":
                self.theme = msg.get("theme", self.theme)
            elif t == "language_changed":
                self.lang = msg.get("lang", self.lang)
            elif t == "link_status":
                self.link_status = msg
            elif t == "tool_settings":
                self.tool_settings = {k: v for k, v in msg.items() if k != "type"}
            for fn in self.handlers.get(t, []):
                try:
                    fn(msg)
                except Exception as e:  # noqa: BLE001
                    self.log("error", f"handler for {t} failed: {e!r}")
            if t == "shutdown":
                break
        self.stopping.set()

    def _link_loop(self) -> None:
        while not self.stopping.is_set():
            try:
                raw = self.link.recv_bytes()
            except (EOFError, OSError):
                break
            n = raw[0]
            sender = raw[1:1 + n].decode("utf-8")
            m = raw[1 + n]
            topic = raw[2 + n:2 + n + m].decode("utf-8")
            if self.on_link:
                self.on_link(sender, topic, raw[2 + n + m:])

    def bye(self, reason: str = "") -> None:
        self.send({"type": "bye", "reason": reason})
        for c in (self.link, self.ctrl):
            try:
                if c:
                    c.close()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# webview 用のローカル HTTP サーバ(127.0.0.1 の動的ポート、1ツールに1つ)
# ---------------------------------------------------------------------------
class WebServer:
    def __init__(self, web_dir: Path, api: dict, launcher: "Launcher | None" = None) -> None:
        self.web_dir = web_dir
        self.launcher = launcher          # 画面を返すときにテーマを合わせるために持っておく
        # "/api/xxx" -> callable(query: dict, body: dict) -> dict(JSON で返す)または (bytes, Content-Type)
        self.api = dict(api)
        if launcher is not None:
            # 設定画面の共通UI(一覧に表示・自動起動)。全プラグインで同じ形にする(09_webview_ui/views.md §1.2)
            self.api.setdefault("/api/launcher", launcher._api_tool_settings)

        outer = self

        class Handler(BaseHTTPRequestHandler):
            # 接続を使い回す(HTTP/1.1)。既定の HTTP/1.0 は応答のたびに接続を切るため、
            # 画面が定期的に状態を取りに来るだけで接続を張り直し続けることになる。
            # 応答の長さ(Content-Length)は _reply で必ず付けているので、そのまま使い回せる。
            protocol_version = "HTTP/1.1"
            timeout = 30                     # 使われなくなった接続は閉じる(スレッドを溜めない)

            def log_message(self, *_args):
                pass

            def _reply(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _stream(self, chunks, ctype: str) -> None:
                """終わりの無い応答(MJPEG の連続配信など)。API が (イテレータ, Content-Type) を返したとき。
                長さを付けられないので、書き終えたら接続を閉じる。相手が切ったらイテレータも閉じる。"""
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                try:
                    for chunk in chunks:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (OSError, ValueError):
                    pass
                finally:
                    close = getattr(chunks, "close", None)
                    if close:
                        close()

            def _from_own_page(self) -> bool:
                """自分の画面からの要求か。普段のブラウザで開いた他のページからの要求を断る(09_webview_ui/README.md §1.1)。"""
                own = outer.url.rstrip("/")
                if self.headers.get("Host") != own.removeprefix("http://"):
                    return False                 # 別の名前をこの PC へ向けて読みに来たもの(DNS リバインディング)
                if self.headers.get("Origin", own) != own:
                    return False
                # GET の画像や画面の移動には Origin が付かないので、ブラウザが付ける出どころでも見る。
                # none は本体の webview がページを開くとき。付いていないものはブラウザ以外なので断らない
                return self.headers.get("Sec-Fetch-Site", "none") in ("same-origin", "none")

            def _handle(self, body: dict) -> None:
                if not self._from_own_page():
                    self._reply(403, b"forbidden", "text/plain")
                    return
                url = urlparse(self.path)
                if url.path in outer.api:
                    query = {k: v[0] for k, v in parse_qs(url.query).items()}
                    try:
                        result = outer.api[url.path](query, body)
                    except Exception as e:  # noqa: BLE001
                        result = {"ok": False, "error": repr(e)}
                    if isinstance(result, tuple) and hasattr(result[0], "__next__"):
                        self._stream(*result)
                        return
                    if isinstance(result, tuple):
                        body, ctype = result
                        self._reply(200 if body is not None else 404, body or b"", ctype)
                        return
                    self._reply(200, json.dumps(result, ensure_ascii=False).encode("utf-8"),
                                "application/json; charset=utf-8")
                    return
                name = "index.html" if url.path in ("", "/") else url.path.lstrip("/")
                path = (outer.web_dir / name).resolve()
                if outer.web_dir.resolve() not in path.parents or not path.is_file():
                    self._reply(404, b"not found", "text/plain")
                    return
                ctype = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                         ".js": "application/javascript; charset=utf-8"}.get(path.suffix, "application/octet-stream")
                body = path.read_bytes()
                if path.suffix == ".html":
                    # 最初に描かれる瞬間からテーマを合わせる。HTML に書いてある既定の dark のままだと、
                    # ライトテーマのときに一瞬だけ暗い画面が出る(plugin/09_webview_ui/README.md §2)
                    theme = getattr(outer.launcher, "theme", None) or "dark"
                    body = body.replace(b'data-theme="dark"',
                                        'data-theme="{}"'.format(theme).encode("utf-8"))
                self._reply(200, body, ctype)

            def do_GET(self):  # noqa: N802
                self._handle({})

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    body = {}
                self._handle(body if isinstance(body, dict) else {})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)   # 必ず動的割当・ループバック限定
        self.httpd.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"

    def start(self) -> None:
        threading.Thread(target=self.httpd.serve_forever, name="http", daemon=True).start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
