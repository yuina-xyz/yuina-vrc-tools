"""OSCブリッジ(doc_v2/standard_plugins/osc_bridge/README.md)。

VRChat --UDP(:9001)--> [OSCブリッジ] --publish(osc.out.vrc/<アドレス>)--> 他プラグイン
他プラグイン --publish(osc.in.vrc)--> [OSCブリッジ] --UDP(:9000)--> VRChat

受信の処理は速度を最優先にする。Message はパースせず、受信したデータグラムをそのまま発行する。
アドレスの一覧表示・値の表示は持たない(OSCモニタの役目)。
"""

from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from pathlib import Path

from pythonosc.osc_bundle import OscBundle
from pythonosc.osc_packet import OscPacket, ParseError

from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
DEFAULT_CONFIG = {"recv_port": 9001, "send_port": 9000}
SEND_HOST = "127.0.0.1"
TOPIC_PREFIX = b"osc.out.vrc"
MAX_TOPIC_BYTES = 255


class Bridge:
    def __init__(self, data_dir: Path) -> None:
        self.launcher = Launcher("OSC Bridge", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config = self._load_config()
        self.sock: socket.socket | None = None
        self.sock_lock = threading.Lock()
        self.send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.topics: dict[bytes, bytes] = {}          # アドレス -> トピック名(作り置き。観測したアドレスの一覧も兼ねる)
        self.ports_dirty = False
        self.recv_count = 0
        self.send_count = 0
        self.recv_rate = 0
        self.send_rate = 0
        self.last_recv = 0.0
        self.bind_error = ""

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads((self.data_dir / "config.json").read_text(encoding="utf-8"))
            return {**DEFAULT_CONFIG, **{k: int(v) for k, v in data.items() if k in DEFAULT_CONFIG}}
        except (OSError, ValueError, TypeError):
            return dict(DEFAULT_CONFIG)

    def _save_config(self) -> None:
        (self.data_dir / "config.json").write_text(json.dumps(self.config, indent=2), encoding="utf-8")

    def ports_text(self) -> str:
        return self.cat.t("state.ports", send=self.config["send_port"], recv=self.config["recv_port"])

    # ---- UDP 受信 ----
    def open_socket(self) -> bool:
        with self.sock_lock:
            if self.sock:
                self.sock.close()
                self.sock = None
            port = self.config["recv_port"]
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.bind(("127.0.0.1", port))
                s.settimeout(0.5)
            except OSError as e:
                self.bind_error = self.cat.t("status.bind_failed", port=port)
                self.launcher.status("error", self.bind_error)
                self.launcher.log("error", f"{self.bind_error} ({e})")
                return False
            self.sock = s
            self.bind_error = ""
        self.launcher.status("ok")
        self.launcher.log("info", self.ports_text())
        return True

    def recv_loop(self) -> None:
        publish = self.launcher.publish
        topics = self.topics
        while not self.launcher.stopping.is_set():
            s = self.sock
            if s is None:
                time.sleep(0.2)
                continue
            try:
                data = s.recvfrom(65535)[0]
            except socket.timeout:
                continue
            except OSError:
                time.sleep(0.1)
                continue
            if data[:1] == b"/":
                messages = (data,)                        # 通常の Message: そのまま発行する
            elif OscBundle.dgram_is_bundle(data):
                try:
                    messages = tuple(t.message.dgram for t in OscPacket(data).messages)
                except ParseError:
                    continue
            else:
                continue
            for msg in messages:
                end = msg.find(b"\0")
                address = msg[:end] if end > 0 else msg
                topic = topics.get(address)
                if topic is None:
                    topic = TOPIC_PREFIX + address
                    if len(topic) > MAX_TOPIC_BYTES:
                        continue
                    topics[address] = topic
                    self.ports_dirty = True
                publish(topic, msg)
            self.recv_count += len(messages)
            self.last_recv = time.monotonic()

    # ---- 定期処理(1秒) ----
    def periodic_loop(self) -> None:
        prev_recv = prev_send = 0
        while not self.launcher.stopping.wait(1.0):
            self.recv_rate, prev_recv = self.recv_count - prev_recv, self.recv_count
            self.send_rate, prev_send = self.send_count - prev_send, self.send_count
            state = {"recv_port": self.config["recv_port"], "send_port": self.config["send_port"],
                     "receiving": self.receiving(), "recv_rate": float(self.recv_rate),
                     "send_rate": float(self.send_rate), "addresses": len(self.topics)}
            self.launcher.publish("state.out.vrc.osc", json.dumps(state).encode("utf-8"))
            if self.ports_dirty:                          # 新しいアドレスは1秒まとめてから通知する
                self.ports_dirty = False
                self.send_ports()

    def receiving(self) -> bool:
        return time.monotonic() - self.last_recv < 2.0

    def send_ports(self) -> None:
        addrs = sorted(a.decode("utf-8", errors="replace") for a in list(self.topics))
        self.launcher.send({"type": "ports",
                            "publish": [{"topic": "osc.out.vrc" + a, "kind": "osc", "label": a} for a in addrs],
                            "subscribe": []})

    # ---- リンクチャネル受信 ----
    def on_link(self, _sender: str, topic: str, payload: bytes) -> None:
        if topic == "osc.in.vrc":
            try:
                self.send_sock.sendto(payload, (SEND_HOST, self.config["send_port"]))
                self.send_count += 1
            except OSError:
                pass

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                "receiving": self.receiving(), "recv_rate": self.recv_rate, "send_rate": self.send_rate,
                "addresses": len(self.topics), "config": self.config, "bind_error": self.bind_error}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_apply(self, _q, body: dict) -> dict:
        """入力値の検証は適用時に行う。範囲外・受信と送信の重複は適用しない。"""
        try:
            recv_port, send_port = int(body.get("recv_port")), int(body.get("send_port"))
        except (TypeError, ValueError):
            return {"ok": False, "error": self.cat.t("error.port_range")}
        if not (1 <= recv_port <= 65535 and 1 <= send_port <= 65535):
            return {"ok": False, "error": self.cat.t("error.port_range")}
        if recv_port == send_port:
            return {"ok": False, "error": self.cat.t("error.port_same")}
        self.config.update(recv_port=recv_port, send_port=send_port)
        self._save_config()
        ok = self.open_socket()                    # 受信ソケットを作り直し、結果を status で報告する
        return {"ok": ok, "error": "" if ok else self.bind_error}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/apply": self.api_apply}, launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on_link = self.on_link
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.run_background()
        self.open_socket()
        threading.Thread(target=self.recv_loop, name="udp-recv", daemon=True).start()
        threading.Thread(target=self.periodic_loop, name="periodic", daemon=True).start()
        L.send({"type": "ui_ready"})               # HTTP サーバとページの準備ができた
        L.stopping.wait()

        with self.sock_lock:
            if self.sock:
                self.sock.close()
        server.stop()
        L.bye()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--control-addr")
    ap.add_argument("--link-addr")
    ap.add_argument("--authkey")
    ap.add_argument("--data-dir", default=str(HERE / "_data"))
    a = ap.parse_args()
    Bridge(Path(a.data_dir)).run()


if __name__ == "__main__":
    main()
