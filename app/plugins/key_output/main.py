"""キー出力(doc_v2/standard_plugins/key_output/README.md)。

button.in.key.<スロット名> の値を、登録したキーの実際のキー入力として OS へ送る。
登録したスロットだけを `ports` で宣言するので、ミキサーの結線先には登録したキーだけが並ぶ。
送り先ウィンドウ(既定は VRChat)が前面でないときの扱いは when_inactive で選ぶ。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import winkeys
from key_logic import WHEN_INACTIVE, Slot, normalize_slots
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
TOPIC_PREFIX = "button.in.key."
CMD_TOPIC = "cmd.in.key_output.slots"
TICK_S = 0.005
ACTIVATE_RETRY_S = 1.0
DEFAULT_CONFIG = {"schema_version": 1,
                  "target": {"process": "VRChat.exe", "title": "", "when_inactive": "activate"},
                  "slots": []}


class KeyOutput:
    def __init__(self) -> None:
        self.launcher = Launcher("Key Output", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "slots.json"
        self.lock = threading.RLock()
        self.config = self._load_config()
        self.slots: dict[str, Slot] = {}
        self.down: dict[str, list[str]] = {}          # スロット名 -> 押している組み合わせ
        self.peers: dict[str, int] = {}
        self.target_ok = False
        self.last_activate = -ACTIVATE_RETRY_S
        self.warning = ""
        self._rebuild()

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return self._validated(data if isinstance(data, dict) else {})

    def _validated(self, data: dict) -> dict:
        target = {**DEFAULT_CONFIG["target"], **(data.get("target") or {})}
        target = {"process": str(target["process"]).strip(), "title": str(target["title"]).strip(),
                  "when_inactive": target["when_inactive"] if target["when_inactive"] in WHEN_INACTIVE
                  else DEFAULT_CONFIG["target"]["when_inactive"]}
        return {"schema_version": 1, "target": target,
                "slots": normalize_slots(data.get("slots", []), winkeys.valid_key)}

    def _save_config(self) -> None:
        self.path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    def _rebuild(self) -> None:
        """設定の保存後。同じスロット名・同じキーの状態は引き継ぐ。それ以外は離してから作り直す。"""
        old = self.slots
        self.slots = {}
        for cfg in self.config["slots"]:
            prev = old.get(cfg["slot"])
            if prev is not None and prev.cfg["key"] == cfg["key"] and prev.cfg["mode"] == cfg["mode"]:
                prev.cfg = cfg
                self.slots[cfg["slot"]] = prev
            else:
                self.slots[cfg["slot"]] = Slot(cfg)
        for name in list(self.down):
            if name not in self.slots or self.slots[name].cfg["key"] != "+".join(self.down[name]):
                self._key(name, None)

    def send_ports(self) -> None:
        self.launcher.send({"type": "ports", "publish": [], "subscribe": [
            {"topic": TOPIC_PREFIX + s["slot"], "kind": "button", "label": s["label"]} for s in self.config["slots"]]})

    # ---- リンクチャネル ----
    def on_link(self, _sender: str, topic: str, payload: bytes) -> None:
        if topic.startswith(TOPIC_PREFIX):
            if len(payload) != 1:
                return
            with self.lock:
                slot = self.slots.get(topic[len(TOPIC_PREFIX):])
                if slot is not None:
                    slot.on_level(payload[0] != 0, time.monotonic())
        elif topic == CMD_TOPIC:
            try:
                op = json.loads(payload.decode("utf-8")).get("op")
            except (ValueError, AttributeError):
                return
            if op == "release_all":
                self.release_all()

    def on_link_status(self, msg: dict) -> None:
        """送り元が居なくなったスロットのキーは離す(08_payload_formats.md §5)。"""
        with self.lock:
            for topic, st in msg.get("subscribe", {}).items():
                if not topic.startswith(TOPIC_PREFIX):
                    continue
                name = topic[len(TOPIC_PREFIX):]
                self.peers[name] = st.get("peers", 0)
                if self.peers[name] == 0 and name in self.slots:
                    self.slots[name].release()

    def release_all(self) -> None:
        with self.lock:
            for slot in self.slots.values():
                slot.release()
            for name in list(self.down):
                self._key(name, None)

    # ---- 出力 ----
    def _key(self, name: str, parts: list[str] | None) -> None:
        """parts を押す(None なら今押しているものを離す)。"""
        current = self.down.pop(name, None)
        if current is not None:
            winkeys.send_combo(current, down=False)
        if parts is not None:
            if winkeys.send_combo(parts, down=True):
                self.down[name] = parts

    def _check_target(self, want: bool, now: float) -> bool:
        t = self.config["target"]
        if not t["process"] or t["when_inactive"] == "always":
            return True
        if winkeys.foreground_matches(t["process"], t["title"]):
            return True
        if want and t["when_inactive"] == "activate" and now - self.last_activate >= ACTIVATE_RETRY_S:
            self.last_activate = now
            if winkeys.activate(t["process"], t["title"]):
                return True
            self._warn(self.cat.t("status.activate_failed", process=t["process"]))
        return False

    def _warn(self, text: str) -> None:
        if text != self.warning:
            self.warning = text
            self.launcher.status("warn", text)
            self.launcher.log("warn", text)

    def _clear_warning(self) -> None:
        if self.warning:
            self.warning = ""
            self.launcher.status("ok")

    def output_loop(self) -> None:
        next_state = 0.0
        next_target = 0.0
        while not self.launcher.stopping.wait(TICK_S):
            now = time.monotonic()
            with self.lock:
                for slot in self.slots.values():
                    if slot.check_timeout(now):
                        self._warn(self.cat.t("status.no_update", key=slot.cfg["key"]))
                want = any(s.needs_target(now) for s in self.slots.values())
                if want or now >= next_target:                # 前面の判定は押す必要があるときと0.2秒ごとだけ
                    self.target_ok = self._check_target(want, now)
                    next_target = now + 0.2
                for name, slot in self.slots.items():
                    pressed = slot.pressed(now, self.target_ok)
                    if pressed and name not in self.down:
                        self._key(name, slot.cfg["key"].split("+"))
                        if self.warning and self.target_ok:
                            self._clear_warning()
                    elif not pressed and name in self.down:
                        self._key(name, None)
            if now >= next_state:
                next_state = now + 1.0
                self.launcher.publish("state.out.key_output.slots", json.dumps(self.state()).encode("utf-8"))

    def state(self) -> dict:
        return {"slots": [{"slot": s["slot"], "key": s["key"], "mode": s["mode"], "pressed": s["slot"] in self.down}
                          for s in self.config["slots"]]}

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        with self.lock:
            slots = [{**s, "pressed": s["slot"] in self.down, "peers": self.peers.get(s["slot"], 0),
                      "level": self.slots[s["slot"]].level} for s in self.config["slots"]]
            return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                    "target": self.config["target"], "target_defaults": DEFAULT_CONFIG["target"], "target_ok": self.target_ok,
                    "slots": slots, "warning": self.warning}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_slots(self, _q, body: dict) -> dict:
        with self.lock:
            self.config = self._validated({"target": self.config["target"], "slots": body.get("slots")})
            self._rebuild()
        self._save_config()
        self.send_ports()
        return {"ok": True, "slots": self.config["slots"]}

    def api_target(self, _q, body: dict) -> dict:
        with self.lock:
            self.config = self._validated({"target": body.get("target"), "slots": self.config["slots"]})
            self._clear_warning()
        self._save_config()
        return {"ok": True, "target": self.config["target"]}

    def api_windows(self, _q, _b) -> dict:
        return {"ok": True, "windows": winkeys.list_windows()}

    def api_release(self, _q, _b) -> dict:
        self.release_all()
        self._clear_warning()
        return {"ok": True}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/slots": self.api_slots, "/api/target": self.api_target,
                                          "/api/windows": self.api_windows, "/api/release": self.api_release},
                           launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on_link = self.on_link
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on("link_status", self.on_link_status)
        L.run_background()
        self.send_ports()
        worker = threading.Thread(target=self.output_loop, name="keys", daemon=True)
        worker.start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        worker.join(1.0)
        self.release_all()                                    # 全スロットのキーを離してから終了する
        server.stop()
        L.bye()


if __name__ == "__main__":
    KeyOutput().run()
