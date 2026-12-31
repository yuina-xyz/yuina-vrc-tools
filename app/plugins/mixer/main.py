"""ミキサー(doc_v2/standard_plugins/mixer/README.md)。

axis.out.* / button.out.* を合成し、アナログは axis.in.* へ、デジタルは button.in.* へ渡す。
アナログとデジタルは別々のエンジンで持ち、画面のタブで切り替える。1つのプロセスで両方を動かす。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import analog_logic
import digital_logic
from engine import Engine
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
CMD_TOPIC = "cmd.in.mixer.channels"
KINDS = ("analog", "digital")


class Mixer:
    def __init__(self) -> None:
        self.launcher = Launcher("Mixer", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        data = self.launcher.data_dir
        data.mkdir(parents=True, exist_ok=True)
        self.catalog: list[dict] = []
        self.engines = {
            kind: Engine(kind, logic, data / f"{kind}.json", self.launcher, self.cat, self.port_info)
            for kind, logic in (("analog", analog_logic), ("digital", digital_logic))
        }
        for kind, engine in self.engines.items():
            # 別々のプラグインだった頃の設定があれば、最初の1回だけ読み込む
            engine.load(fallback=data.parent / f"{kind}_mixer" / "channels.json")

    # ---- 本体との連携 ----
    def port_info(self, topic: str, direction: str) -> dict:
        for p in self.catalog:
            if p["topic"] == topic and p["direction"] == direction:
                return p
        return {}

    def send_ports(self) -> None:
        pub, sub = set(), set()
        for e in self.engines.values():
            p, s = e.ports()
            pub |= p
            sub |= s
        self.launcher.send({
            "type": "ports",
            "publish": [{"topic": t, "kind": t.split(".", 1)[0]} for t in sorted(pub)],
            "subscribe": [{"topic": t, "kind": t.split(".", 1)[0]} for t in sorted(sub)],
        })

    def on_catalog(self, msg: dict) -> None:
        self.catalog = msg.get("ports", [])
        for e in self.engines.values():
            e.update_ranges()

    def on_link_status(self, msg: dict) -> None:
        peers = {t: st.get("peers", 0) for t, st in msg.get("subscribe", {}).items()}
        now = time.monotonic()
        for e in self.engines.values():
            e.set_peers(peers, now)

    def on_link(self, _sender: str, topic: str, payload: bytes) -> None:
        if topic == CMD_TOPIC:
            try:
                if json.loads(payload.decode("utf-8")).get("op") == "reload":
                    for e in self.engines.values():
                        e.load()
                    self.send_ports()
            except (ValueError, AttributeError):
                pass
            return
        now = time.monotonic()
        for e in self.engines.values():                   # 同じ結線元を両方のミキサーで使ってよい
            e.on_link(topic, payload, now)

    def tick_loop(self) -> None:
        next_state = 0.0
        while not self.launcher.stopping.is_set():
            now = time.monotonic()
            busy = False
            for e in self.engines.values():
                busy |= e.tick(now)
            if now >= next_state:
                next_state = now + 1.0
                for e in self.engines.values():
                    e.publish_state(now)
            time.sleep(0.01 if busy else 0.05)

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION, "catalog": self.catalog,
                "config": {k: e.config for k, e in self.engines.items()}}

    def api_live(self, _q, _b) -> dict:
        now = time.monotonic()
        return {"lang": self.cat.tag, "theme": self.launcher.theme,
                "channels": {k: e.live(now) for k, e in self.engines.items()}}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_save(self, _q, body: dict) -> dict:
        engine = self.engines.get(body.get("kind"))
        channels = body.get("channels")
        if engine is None or not isinstance(channels, list):
            return {"ok": False, "error": "bad request"}
        err = engine.save(channels)
        if not err:
            self.send_ports()
        return {"ok": not err, "error": err, "config": engine.config}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/live": self.api_live,
                                          "/api/strings": self.api_strings, "/api/save": self.api_save},
                           launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on_link = self.on_link
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on("catalog", self.on_catalog)
        L.on("link_status", self.on_link_status)
        L.run_background()
        self.send_ports()
        L.send({"type": "discover", "watch": True, "kinds": ["axis", "button"]})
        threading.Thread(target=self.tick_loop, name="tick", daemon=True).start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        for e in self.engines.values():                   # 停止時は結線先を中立へ戻してから終える
            e.neutral_all()
        server.stop()
        L.bye()


if __name__ == "__main__":
    Mixer().run()
