"""OSC転送(doc_v2/standard_plugins/osc_forward/README.md)。

外部アプリ --UDP--> [受信口] --publish(osc.in.vrc)--> OSCブリッジ --> VRChat
VRChat --> OSCブリッジ --osc.out.vrc/*--> [送信先] --UDP--> 外部アプリ
他のツール --osc.in.vrc--> [送信先(任意)] --UDP--> 外部アプリ

中継だけを行い、OSCの中身は読まない(Bundle の展開を除く)。
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path

from pythonosc.osc_bundle import OscBundle
from pythonosc.osc_packet import OscPacket, ParseError

import forward_logic as F
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.1"
RX_PREFIX = "osc.out.vrc"
TX_TOPIC = "osc.in.vrc"
DEFAULT_BRIDGE_PORTS = (9001, 9000)


class Counter:
    __slots__ = ("count", "prev", "rate", "last", "error")

    def __init__(self) -> None:
        self.count = self.prev = self.rate = 0
        self.last = 0.0
        self.error = ""


class Input:
    """外部アプリから受け取る口(UDPで待ち受け、osc.in.vrc へ発行する)。"""

    def __init__(self, cfg: dict, owner: "Forwarder") -> None:
        self.cfg = cfg
        self.owner = owner
        self.stat = Counter()
        self.stop = threading.Event()
        self.sock: socket.socket | None = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind((cfg["bind"], cfg["port"]))
            s.settimeout(0.5)
            self.sock = s
        except OSError as e:
            self.stat.error = owner.cat.t("error.bind_failed", port=cfg["port"])
            owner.launcher.log("error", f"{self.stat.error} ({e})")
            return
        threading.Thread(target=self.loop, name=f"in-{cfg['port']}", daemon=True).start()

    def loop(self) -> None:
        publish = self.owner.launcher.publish
        while not self.stop.is_set():
            try:
                data = self.sock.recvfrom(65535)[0]
            except socket.timeout:
                continue
            except OSError:
                if self.stop.is_set():
                    break
                time.sleep(0.1)
                continue
            if data[:1] == b"/":
                messages = (data,)
            elif OscBundle.dgram_is_bundle(data):
                try:
                    messages = tuple(t.message.dgram for t in OscPacket(data).messages)   # Bundle は1件ずつに分ける
                except ParseError:
                    continue
            else:
                continue
            for m in messages:
                publish(TX_TOPIC, m)
            self.stat.count += len(messages)
            self.stat.last = time.monotonic()

    def close(self) -> None:
        self.stop.set()
        if self.sock:
            self.sock.close()


class Output:
    """外部アプリへ送る先。"""

    def __init__(self, cfg: dict, owner: "Forwarder") -> None:
        self.cfg = cfg
        self.stat = Counter()
        self.addr = None
        try:
            info = socket.getaddrinfo(cfg["host"], cfg["port"], socket.AF_INET, socket.SOCK_DGRAM)
            self.addr = info[0][4]
        except OSError:
            self.stat.error = owner.cat.t("error.resolve_failed", host=cfg["host"])
            owner.launcher.log("error", self.stat.error)


class Forwarder:
    def __init__(self) -> None:
        self.launcher = Launcher("OSC Forwarder", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "config.json"
        self.lock = threading.Lock()
        self.send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.bridge_state: dict = {}
        self.inputs: list[Input] = []
        self.from_vrchat: tuple[Output, ...] = ()
        self.to_vrchat: tuple[Output, ...] = ()
        self.outputs: list[Output] = []
        self.config = self._load_config()
        self.errors: dict[str, str] = {}

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            return F.normalize(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return F.normalize({})

    def _save_config(self) -> None:
        self.path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    def bridge_ports(self) -> tuple[int, ...]:
        b = self.bridge_state
        if b.get("recv_port") and b.get("send_port"):
            return int(b["recv_port"]), int(b["send_port"])
        return DEFAULT_BRIDGE_PORTS

    def apply(self) -> None:
        """設定どおりにソケットと購読を作り直す。検証に通らない行は動かさない。"""
        errors = F.validate(self.config, self.bridge_ports())
        for i in self.inputs:
            i.close()
        inputs = [Input(e, self) for e in self.config["inputs"] if e["enabled"] and e["id"] not in errors]
        outputs = [Output(e, self) for e in self.config["outputs"] if e["enabled"] and e["id"] not in errors]
        with self.lock:
            self.errors = errors
            self.inputs = inputs
            self.outputs = outputs
            self.from_vrchat = tuple(o for o in outputs if o.addr and o.cfg["from_vrchat"])
            self.to_vrchat = tuple(o for o in outputs if o.addr and o.cfg["to_vrchat"])
        self.launcher.send({"type": "ports", "publish": [], "subscribe": F.subscriptions(self.config)})
        failed = [x.stat.error for x in inputs + outputs if x.stat.error]
        if failed:
            self.launcher.status("error", failed[0])
        elif errors:
            self.launcher.status("warn", self.cat.t("status.invalid_rows", count=len(errors)))
        else:
            self.launcher.status("ok")

    # ---- リンクチャネル(受信スレッド): そのまま送るだけ ----
    def on_link(self, _sender: str, topic: str, payload: bytes) -> None:
        if topic.startswith(RX_PREFIX):
            targets = self.from_vrchat
        elif topic == TX_TOPIC:
            targets = self.to_vrchat
        else:
            if topic == "state.out.vrc.osc":
                try:
                    self.bridge_state = json.loads(payload.decode("utf-8"))
                except ValueError:
                    pass
            return
        now = time.monotonic()
        for o in targets:
            try:
                self.send_sock.sendto(payload, o.addr)
                o.stat.count += 1
                o.stat.last = now
            except OSError:
                pass

    def on_link_status(self, msg: dict) -> None:
        if msg.get("subscribe", {}).get("state.out.vrc.osc", {}).get("peers", 0) == 0:
            self.bridge_state = {}

    def periodic_loop(self) -> None:
        while not self.launcher.stopping.wait(1.0):
            with self.lock:
                stats = [x.stat for x in self.inputs + self.outputs]
            for s in stats:
                s.rate, s.prev = s.count - s.prev, s.count

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        now = time.monotonic()
        with self.lock:
            live = {x.cfg["id"]: x.stat for x in self.inputs + self.outputs}
        rows = {}
        for e in self.config["inputs"] + self.config["outputs"]:
            s = live.get(e["id"])
            err = self.errors.get(e["id"])
            rows[e["id"]] = {"running": s is not None and not s.error, "rate": s.rate if s else 0,
                             "count": s.count if s else 0,
                             "active": bool(s and s.last and now - s.last < 2.0),
                             "error": self.cat.t(err) if err else (s.error if s else "")}
        send_peer = self.launcher.link_status.get("publish", {}).get(TX_TOPIC, {}).get("state", "")
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                "config": self.config, "rows": rows, "bridge": self.bridge_state, "send_peer": send_peer}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_apply(self, _q, body: dict) -> dict:
        self.config = F.normalize(body.get("config"))
        self._save_config()
        self.apply()
        return {"ok": not self.errors, "config": self.config}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/apply": self.api_apply}, launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on_link = self.on_link
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on("link_status", self.on_link_status)
        L.run_background()
        self.apply()
        threading.Thread(target=self.periodic_loop, name="periodic", daemon=True).start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        for i in self.inputs:
            i.close()
        server.stop()
        L.bye()


if __name__ == "__main__":
    Forwarder().run()
