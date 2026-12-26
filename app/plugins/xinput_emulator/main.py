"""XInputエミュレータ(doc_v2/standard_plugins/xinput_emulator/README.md)。

axis.in.xinput.* / button.in.xinput.* の値を仮想 Xbox 360 コントローラへ渡す。
仮想パッドの接続・切断は button.in.xinput.connect で制御する(pad_logic.ConnectionHold)。
"""

from __future__ import annotations

import gc
import json
import threading
import time
from pathlib import Path

from launcher_client import Catalog, Launcher, WebServer
from pad_logic import AXES, BUTTONS, CONNECT_TOPIC, ConnectionHold, clamp_delay, decode_axis, decode_button

try:
    import vgamepad as vg
except Exception as e:  # noqa: BLE001  ViGEmClient の読み込み失敗も含む
    vg = None
    VG_IMPORT_ERROR = repr(e)
else:
    VG_IMPORT_ERROR = ""

HERE = Path(__file__).resolve().parent
VERSION = "0.1.0"
DEFAULT_CONFIG = {"schema_version": 1, "connect_mode": "signal", "disconnect_delay_s": 10.0}
RETRY_S = 5.0
BUTTON_FLAGS = {
    "a": "XUSB_GAMEPAD_A", "b": "XUSB_GAMEPAD_B", "x": "XUSB_GAMEPAD_X", "y": "XUSB_GAMEPAD_Y",
    "lb": "XUSB_GAMEPAD_LEFT_SHOULDER", "rb": "XUSB_GAMEPAD_RIGHT_SHOULDER",
    "back": "XUSB_GAMEPAD_BACK", "start": "XUSB_GAMEPAD_START", "guide": "XUSB_GAMEPAD_GUIDE",
    "left_thumb": "XUSB_GAMEPAD_LEFT_THUMB", "right_thumb": "XUSB_GAMEPAD_RIGHT_THUMB",
    "dpad_up": "XUSB_GAMEPAD_DPAD_UP", "dpad_down": "XUSB_GAMEPAD_DPAD_DOWN",
    "dpad_left": "XUSB_GAMEPAD_DPAD_LEFT", "dpad_right": "XUSB_GAMEPAD_DPAD_RIGHT",
}


class Emulator:
    def __init__(self) -> None:
        self.launcher = Launcher("XInput Emulator", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.config = self._load_config()
        self.hold = ConnectionHold(self.config["connect_mode"], self.config["disconnect_delay_s"])
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.axes = {s: 0.0 for s in AXES}
        self.buttons = {s: False for s in BUTTONS}
        self.topic_axis = {f"axis.in.xinput.{s}": s for s in AXES}
        self.topic_button = {f"button.in.xinput.{s}": s for s in BUTTONS}
        self.senders: dict[str, str] = {}             # トピック -> 最後に値を送ってきたプラグインID
        self.peers: dict[str, int] = {}
        self.pad = None
        self.error = ""
        self.last_attempt = -RETRY_S
        self.rumble_seq = 0

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads((self.launcher.data_dir / "config.json").read_text(encoding="utf-8"))
            cfg = {**DEFAULT_CONFIG, **{k: v for k, v in data.items() if k in DEFAULT_CONFIG}}
        except (OSError, ValueError):
            cfg = dict(DEFAULT_CONFIG)
        cfg["connect_mode"] = cfg["connect_mode"] if cfg["connect_mode"] in ("signal", "always") else "signal"
        cfg["disconnect_delay_s"] = clamp_delay(cfg["disconnect_delay_s"])
        return cfg

    def _save_config(self) -> None:
        (self.launcher.data_dir / "config.json").write_text(json.dumps(self.config, indent=2), encoding="utf-8")

    # ---- リンクチャネル(受信スレッド): 値を置き換えて出力スレッドを起こすだけ ----
    def on_link(self, sender: str, topic: str, payload: bytes) -> None:
        slot = self.topic_axis.get(topic)
        if slot is not None:
            v = decode_axis(payload, AXES[slot])
            if v is not None:
                self.axes[slot] = v
        elif (slot := self.topic_button.get(topic)) is not None:
            v = decode_button(payload)
            if v is not None:
                self.buttons[slot] = v
        elif topic == CONNECT_TOPIC:
            v = decode_button(payload)
            if v is not None:
                self.hold.on_signal(v, time.monotonic())
        elif topic == "cmd.in.xinput.pad0":
            try:
                if json.loads(payload.decode("utf-8")).get("op") == "reset":
                    self.neutral_all()
            except (ValueError, AttributeError):
                pass
            return
        else:
            return
        self.senders[topic] = sender
        self.wake.set()

    def on_link_status(self, msg: dict) -> None:
        """送り元が居なくなったスロットは中立へ戻す(08_payload_formats.md §5)。"""
        for topic, st in msg.get("subscribe", {}).items():
            n = st.get("peers", 0)
            self.peers[topic] = n
            if n:
                continue
            self.senders.pop(topic, None)
            if topic in self.topic_axis:
                self.axes[self.topic_axis[topic]] = 0.0
            elif topic in self.topic_button:
                self.buttons[self.topic_button[topic]] = False
            elif topic == CONNECT_TOPIC:
                self.hold.level = False
        self.wake.set()

    def neutral_all(self) -> None:
        for s in self.axes:
            self.axes[s] = 0.0
        for s in self.buttons:
            self.buttons[s] = False
        self.wake.set()

    # ---- 仮想パッド ----
    def connect(self) -> None:
        now = time.monotonic()
        if now - self.last_attempt < RETRY_S:
            return
        self.last_attempt = now
        if vg is None:
            self._fail(VG_IMPORT_ERROR)
            return
        try:
            pad = vg.VX360Gamepad()
        except Exception as e:  # noqa: BLE001  ViGEmBus が無いと例外になる
            self._fail(repr(e))
            return
        # 振動の通知が登録できなくてもパッドは使える。ここで失敗してパッドを捨てると、
        # 再試行のたびに仮想パッドの接続と切断を繰り返してしまう。
        try:
            pad.register_notification(callback_function=self._rumble_callback())
        except Exception as e:  # noqa: BLE001
            self.launcher.log("warn", f"{self.cat.t('log.rumble_unavailable')} ({e!r})")
        self.pad = pad
        self.error = ""
        self.launcher.status("ok")
        self.launcher.log("info", self.cat.t("log.connected"))

    def _fail(self, detail: str) -> None:
        text = self.cat.t("status.vigem_missing")
        if self.error != text:
            self.launcher.status("error", text)
            self.launcher.log("error", f"{text} ({detail})")
        self.error = text

    def disconnect(self, reason_key: str = "log.disconnected") -> None:
        pad, self.pad = self.pad, None
        if pad is None:
            return
        try:
            pad.reset()
            pad.update()
        except Exception:  # noqa: BLE001
            pass
        del pad
        gc.collect()                                   # 参照が消えた時点で ViGEmBus から取り外される
        self.launcher.log("info", self.cat.t(reason_key))

    def _rumble_callback(self):
        """vgamepad は引数名まで含めてシグネチャを比較する。型注釈を付けると一致しなくなるので付けない。"""
        def callback(client, target, large_motor, small_motor, led_number, user_data):  # noqa: ARG001
            self.rumble_seq += 1
            event = {"seq": self.rumble_seq, "name": "rumble", "large": large_motor / 255,
                     "small": small_motor / 255, "at": time.time()}
            self.launcher.publish("event.out.xinput.rumble", json.dumps(event).encode("utf-8"))
        return callback

    def _apply(self, pad, axes: dict, buttons: dict) -> None:
        pad.left_joystick_float(x_value_float=axes["left_stick_x"], y_value_float=axes["left_stick_y"])
        pad.right_joystick_float(x_value_float=axes["right_stick_x"], y_value_float=axes["right_stick_y"])
        pad.left_trigger_float(value_float=axes["left_trigger"])
        pad.right_trigger_float(value_float=axes["right_trigger"])
        for name, pressed in buttons.items():
            flag = getattr(vg.XUSB_BUTTON, BUTTON_FLAGS[name])
            (pad.press_button if pressed else pad.release_button)(button=flag)
        pad.update()

    def pad_loop(self) -> None:
        """起きたときの最新値だけを出力する(溜め込まない)。接続の要否もここで判定する。"""
        last = None
        next_state = 0.0
        while not self.launcher.stopping.is_set():
            self.wake.wait(0.1)
            self.wake.clear()
            now = time.monotonic()
            want = self.hold.wanted(now)
            if want and self.pad is None:
                self.connect()
                last = None
            elif not want and self.pad is not None:
                self.disconnect()
            pad = self.pad
            if pad is not None:
                current = (tuple(self.axes.values()), tuple(self.buttons.values()))
                if current != last:
                    try:
                        self._apply(pad, dict(self.axes), dict(self.buttons))
                        last = current
                    except Exception as e:  # noqa: BLE001
                        self.launcher.log("error", f"output failed: {e!r}")
            pad = None                                  # 参照を残すと切断しても仮想パッドが取り外されない
            if now >= next_state:
                next_state = now + 1.0
                self.publish_state()

    def publish_state(self) -> None:
        state = {"connected": self.pad is not None, "connect_mode": self.hold.mode,
                 "axes": dict(self.axes), "buttons": dict(self.buttons)}
        self.launcher.publish("state.out.xinput.pad0", json.dumps(state).encode("utf-8"))

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        now = time.monotonic()
        remaining = self.hold.remaining(now)

        def slot_info(topic):
            return {"sender": self.senders.get(topic, ""), "peers": self.peers.get(topic, 0)}

        return {
            "theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
            "connected": self.pad is not None, "wanted": self.hold.wanted(now), "error": self.error,
            "mode": self.hold.mode, "delay": self.hold.delay_s,
            "remaining": None if remaining is None else round(remaining, 1),
            "signal": {"level": self.hold.level, **slot_info(CONNECT_TOPIC)},
            "axes": [{"slot": s, "unit": AXES[s], "value": self.axes[s], **slot_info(f"axis.in.xinput.{s}")}
                     for s in AXES],
            "buttons": [{"slot": s, "pressed": self.buttons[s], **slot_info(f"button.in.xinput.{s}")}
                        for s in BUTTONS],
        }

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_config(self, _q, body: dict) -> dict:
        mode = body.get("connect_mode")
        if mode not in ("signal", "always"):
            return {"ok": False}
        self.config.update(connect_mode=mode, disconnect_delay_s=clamp_delay(body.get("disconnect_delay_s")))
        self._save_config()
        self.hold.mode = mode
        self.hold.delay_s = self.config["disconnect_delay_s"]
        self.wake.set()
        return {"ok": True, "delay": self.hold.delay_s}

    def api_reset(self, _q, _b) -> dict:
        self.neutral_all()
        return {"ok": True}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/config": self.api_config, "/api/reset": self.api_reset},
                           launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on_link = self.on_link
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on("link_status", self.on_link_status)
        L.run_background()
        threading.Thread(target=self.pad_loop, name="pad", daemon=True).start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        self.neutral_all()                              # 停止時は中立へ戻してから解放する
        self.disconnect()
        server.stop()
        L.bye()


if __name__ == "__main__":
    Emulator().run()
