"""OSCモニタ(doc_v2/standard_plugins/osc_monitor/README.md)。

- 受信: osc.out.vrc/* を購読し、アドレスごとの最新値・型・受信回数(回/分・回/秒)を一覧する。
  購読範囲は `ports` で絞る(実際の配送が減る)。
- 送信: osc.in.vrc を購読し、他プラグインが VRChat へ送っているメッセージを一覧する。
  自分からのテスト送信・送信リストもこの画面で行う。

受信時の処理は「最新のペイロードを置き換えて回数を数える」だけにし、OSC のパースは画面の更新時に行う。
"""

from __future__ import annotations

import json
from pathlib import Path

from pythonosc.osc_message_builder import OscMessageBuilder

from book import Book, address_of
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
RX_PREFIX = "osc.out.vrc"
TX_TOPIC = "osc.in.vrc"
DEFAULT_CONFIG = {"filter": "/", "interval": 1.0, "favorites": [], "favorites_tx": [], "presets": []}


class Monitor:
    def __init__(self) -> None:
        self.launcher = Launcher("OSC Monitor", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.config = self._load_config()
        self.favorites = {"rx": set(self.config["favorites"]), "tx": set(self.config["favorites_tx"])}
        self.rx = Book()
        self.tx = Book()
        self.bridge_state: dict = {}

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads((self.launcher.data_dir / "config.json").read_text(encoding="utf-8"))
            return {**DEFAULT_CONFIG, **{k: v for k, v in data.items() if k in DEFAULT_CONFIG}}
        except (OSError, ValueError):
            return dict(DEFAULT_CONFIG)

    def _save_config(self) -> None:
        self.config["favorites"] = sorted(self.favorites["rx"])
        self.config["favorites_tx"] = sorted(self.favorites["tx"])
        (self.launcher.data_dir / "config.json").write_text(
            json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    def _pattern(self) -> str:
        f = str(self.config["filter"]).strip() or "/"
        if not f.startswith("/"):
            f = "/" + f
        if not f.endswith("/"):
            f += "/"                                 # `*` はセグメント境界の直後にしか置けない
        return f"{RX_PREFIX}{f}*"

    def send_ports(self) -> None:
        self.launcher.send({"type": "ports", "publish": [],
                            "subscribe": [{"topic": self._pattern(), "kind": "osc"}]})

    def on_link_status(self, msg: dict) -> None:
        """発行元が居なくなったら、最後に届いた状態を持ち続けない(08_payload_formats.md §5)。"""
        if msg.get("subscribe", {}).get("state.out.vrc.osc", {}).get("peers", 0) == 0:
            self.bridge_state = {}

    # ---- リンクチャネル ----
    def on_link(self, sender: str, topic: str, payload: bytes) -> None:
        if topic.startswith(RX_PREFIX):
            self.rx.add(topic[len(RX_PREFIX):], payload, sender)
        elif topic == TX_TOPIC:
            self.tx.add(address_of(payload), payload, sender)
        elif topic == "state.out.vrc.osc":
            try:
                self.bridge_state = json.loads(payload.decode("utf-8"))
            except ValueError:
                pass

    # ---- webview API ----
    def api_state(self, q: dict, _b) -> dict:
        view = "tx" if q.get("view") == "tx" else "rx"
        book = self.tx if view == "tx" else self.rx
        rows, count = book.snapshot(q.get("q", "").strip().lower(), self.favorites[view],
                                    float(self.config["interval"]))
        send_peer = self.launcher.link_status.get("publish", {}).get(TX_TOPIC, {}).get("state", "")
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                "bridge": self.bridge_state, "send_peer": send_peer, "interval": self.config["interval"],
                "filter": self.config["filter"], "pattern": self._pattern(), "presets": self.config["presets"],
                "rows": rows, "count": count, "total": book.total, "shown": len(rows)}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_filter(self, _q, body: dict) -> dict:
        self.config["filter"] = str(body.get("filter", "/"))
        self._save_config()
        self.rx.clear()
        self.send_ports()
        return {"ok": True, "pattern": self._pattern()}

    def api_interval(self, _q, body: dict) -> dict:
        try:
            value = float(body.get("interval"))
        except (TypeError, ValueError):
            return {"ok": False, "error": self.cat.t("error.interval")}
        if not 0.1 <= value <= 60:
            return {"ok": False, "error": self.cat.t("error.interval")}
        self.config["interval"] = value
        self._save_config()
        return {"ok": True}

    def api_favorite(self, _q, body: dict) -> dict:
        address = str(body.get("address", ""))
        self.favorites["tx" if body.get("view") == "tx" else "rx"].symmetric_difference_update({address})
        self._save_config()
        return {"ok": True}

    def api_clear(self, _q, body: dict) -> dict:
        (self.tx if body.get("view") == "tx" else self.rx).clear()
        return {"ok": True}

    def api_send(self, _q, body: dict) -> dict:
        address = str(body.get("address", "")).strip()
        if not address.startswith("/"):
            return {"ok": False, "error": self.cat.t("error.address")}
        kind, raw = str(body.get("type", "Float")), str(body.get("value", "")).strip()
        try:
            if kind == "Bool":
                if raw.lower() not in ("true", "false", "1", "0"):
                    raise ValueError
                value = raw.lower() in ("true", "1")
            else:
                value = {"Float": float, "Int": int, "String": str}[kind](raw)
        except (KeyError, ValueError):
            return {"ok": False, "error": self.cat.t("error.value")}
        b = OscMessageBuilder(address=address)
        b.add_arg(value)
        dgram = b.build().dgram
        self.launcher.publish(TX_TOPIC, dgram)
        self.tx.add(address, dgram, self.launcher.plugin_id or "osc_monitor")   # 自己配送されないので自分で記録する
        return {"ok": True}

    def api_presets(self, _q, body: dict) -> dict:
        presets = body.get("presets")
        if not isinstance(presets, list):
            return {"ok": False}
        self.config["presets"] = [{"address": str(p.get("address", "")), "type": str(p.get("type", "Float")),
                                   "value": str(p.get("value", ""))} for p in presets if isinstance(p, dict)]
        self._save_config()
        return {"ok": True}

    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {
            "/api/state": self.api_state, "/api/strings": self.api_strings, "/api/filter": self.api_filter,
            "/api/interval": self.api_interval, "/api/favorite": self.api_favorite, "/api/clear": self.api_clear,
            "/api/send": self.api_send, "/api/presets": self.api_presets}, launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on_link = self.on_link
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on("link_status", self.on_link_status)
        L.run_background()
        self.send_ports()
        L.log("info", self.cat.t("log.started", pattern=self._pattern()))
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        server.stop()
        L.bye()


if __name__ == "__main__":
    Monitor().run()
