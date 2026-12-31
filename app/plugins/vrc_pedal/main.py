"""VRCペダルコントローラー(doc_v2/standard_plugins/vrc_pedal/README.md)。

アバターのペダルギミックから届く OSC を、コントローラー出力用の軸と VRChat へ返すメーター値へ変換する。
仮想パッドへの出力はしない(アナログミキサー → XInputエミュレータの役目)。
CPC2_Run のハートビートは button.out.vrc_pedal.run として1秒ごとに再送し、
デジタルミキサー経由で XInputエミュレータの接続信号にする。
"""

from __future__ import annotations

import json
import socket
import struct
import threading
import time
from pathlib import Path

import pedal_logic as P
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.1"
PARAM_PREFIX = "/avatar/parameters/"
TOPIC_PREFIX = "osc.out.vrc" + PARAM_PREFIX
KEEPALIVE_S = 1.0
SAVE_DEBOUNCE_S = 10.0


class Pedal:
    def __init__(self, name: str) -> None:
        self.name = name
        self.angle = 0.0
        self.sensitivity = 0.5
        self.vrchat = 0.0
        self.ratio = 0.0


class Controller:
    def __init__(self) -> None:
        self.launcher = Launcher("VRC Pedal Controller", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "config.json"
        self.lock = threading.RLock()
        self.config = self._load_config()
        self.pedals = {k: Pedal(k) for k in P.PEDALS}
        for k, p in self.pedals.items():
            p.sensitivity = self.config["sensitivity"][k]
        self.handlers: dict[str, callable] = {}
        self.run_active = False
        self.last_run = 0.0
        self.in_station = False
        self.copy_state = {"1": False, "2": False}
        self.sent_axis = {k: None for k in P.PEDALS}
        self.sent_axis_at = {k: 0.0 for k in P.PEDALS}
        self.sent_meter: tuple | None = None
        self.sent_run: bool | None = None
        self.sent_run_at = 0.0
        self.save_due = 0.0
        self.last_copy = ""
        self._build_handlers()

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return P.validate(P.merge(P.DEFAULT_CONFIG, data if isinstance(data, dict) else {}))

    def save_config(self) -> None:
        with self.lock:
            for k, p in self.pedals.items():
                self.config["sensitivity"][k] = p.sensitivity
            text = json.dumps(self.config, ensure_ascii=False, indent=2)
            self.save_due = 0.0
        self.path.write_text(text, encoding="utf-8")

    def _build_handlers(self) -> None:
        n = self.config["param_names"]
        self.handlers = {TOPIC_PREFIX + n[key]: getattr(self, f"_on_{key}") for key in P.RECEIVED_PARAMS}

    def send_ports(self) -> None:
        n = self.config["param_names"]
        self.launcher.send({"type": "ports", "publish": [],
                            "subscribe": [{"topic": TOPIC_PREFIX + n[k], "kind": "osc", "label": n[k]}
                                          for k in P.RECEIVED_PARAMS]})

    # ---- OSC 受信(リンクチャネルの受信スレッド) ----
    def on_link(self, _sender: str, topic: str, payload: bytes) -> None:
        handler = self.handlers.get(topic)
        if handler is None:
            return
        value = P.osc_first_value(payload)
        if value is not None:
            with self.lock:
                handler(value)

    def _on_run(self, _value: float) -> None:
        """値に関わらず、受信したこと自体をハートビートとして扱う。"""
        self.last_run = time.monotonic()
        if not self.run_active:
            self.run_active = True
            self.launcher.log("info", self.cat.t("log.run_started"))
            self.refresh_outputs()

    def _on_in_station(self, value: float) -> None:
        now = value >= 0.5
        rising = now and not self.in_station
        self.in_station = now
        if rising:
            if self.config["auto_activate_window"]:
                threading.Thread(target=activate_window, args=(self.config["vrchat_process_name"], self.launcher),
                                 daemon=True).start()
            self.resync_sensitivity()
        self.refresh_outputs()

    def _on_accelerator_angle(self, value: float) -> None:
        self._set_angle("accelerator", value)

    def _on_brake_angle(self, value: float) -> None:
        self._set_angle("brake", value)

    def _on_accelerator_sensitivity(self, value: float) -> None:
        self._set_sensitivity("accelerator", value)

    def _on_brake_sensitivity(self, value: float) -> None:
        self._set_sensitivity("brake", value)

    def _on_copy_1(self, value: float) -> None:
        self._copy_trigger("1", value)

    def _on_copy_2(self, value: float) -> None:
        self._copy_trigger("2", value)

    def _set_angle(self, name: str, value: float) -> None:
        self.pedals[name].angle = P.clamp(value, 0.0, 1.0)
        self.refresh_outputs()

    def _set_sensitivity(self, name: str, value: float) -> None:
        self.pedals[name].sensitivity = P.clamp(value, 0.0, 1.0)
        self.save_due = time.monotonic() + SAVE_DEBOUNCE_S     # 調整中は頻繁に届くので、落ち着いてから保存する
        self.refresh_outputs()

    def _copy_trigger(self, slot: str, value: float) -> None:
        on = value >= 0.5
        rising = on and not self.copy_state[slot]
        self.copy_state[slot] = on
        if rising:
            entry = dict(self.config["copy_settings"][slot])
            threading.Thread(target=self.copy_and_notify, args=(slot, entry), daemon=True).start()

    # ---- 出力 ----
    def output_enabled(self) -> bool:
        return self.run_active and (self.in_station or self.config["manual_output_enabled"])

    def refresh_outputs(self, now: float | None = None) -> None:
        """ペダル値を計算し、変化があれば軸・メーターを発行する。キープアライブもここで行う。"""
        now = time.monotonic() if now is None else now
        m, mp = self.config["multiplier"], self.config["mapping"]
        enabled = self.output_enabled()
        for name, p in self.pedals.items():
            p.vrchat, p.ratio = P.pedal_values(p.angle, p.sensitivity, m[f"{name}_base"],
                                               m[f"{name}_sensitivity_max"], mp["low"], mp["high"])
            value = p.ratio if enabled else 0.0
            if self.sent_axis[name] != value or now - self.sent_axis_at[name] >= KEEPALIVE_S:
                self.launcher.publish(f"axis.out.vrc_pedal.{name}", struct.pack("<f", value))
                self.sent_axis[name], self.sent_axis_at[name] = value, now
        meter = tuple(round(p.vrchat if self.run_active else 0.0, 4) for p in self.pedals.values())
        if meter != self.sent_meter:                       # メーターは InStation に関わらず Run の間は送る
            n = self.config["param_names"]
            self.send_osc(n["accelerator_value"], meter[0])
            self.send_osc(n["brake_value"], meter[1])
            self.sent_meter = meter
        if self.sent_run != self.run_active or now - self.sent_run_at >= KEEPALIVE_S:
            self.launcher.publish("button.out.vrc_pedal.run", b"\x01" if self.run_active else b"\x00")
            self.sent_run, self.sent_run_at = self.run_active, now

    def send_osc(self, param: str, value: float) -> None:
        self.launcher.publish("osc.in.vrc", P.osc_float_message(PARAM_PREFIX + param, float(value)))

    def resync_sensitivity(self) -> None:
        """InStation が False -> True になったとき、保持している感度を VRChat へ送り返して同期し直す。"""
        n = self.config["param_names"]
        self.send_osc(n["accelerator_sensitivity"], self.pedals["accelerator"].sensitivity)
        self.send_osc(n["brake_sensitivity"], self.pedals["brake"].sensitivity)

    def tick_loop(self) -> None:
        next_state = 0.0
        while not self.launcher.stopping.wait(0.1):
            now = time.monotonic()
            with self.lock:
                if self.run_active and now - self.last_run > self.config["run_timeout_seconds"]:
                    self.run_active = False
                    self.launcher.log("info", self.cat.t("log.run_stopped"))
                self.refresh_outputs(now)
                save = self.save_due and now >= self.save_due
            if save:
                self.save_config()
            if now >= next_state:
                next_state = now + 1.0
                self.launcher.publish("state.out.vrc_pedal.status", json.dumps(self.status()).encode("utf-8"))

    def status(self) -> dict:
        now = time.monotonic()
        return {
            "run_active": self.run_active, "run_age": round(now - self.last_run, 1) if self.last_run else None,
            "in_station": self.in_station, "manual": self.config["manual_output_enabled"],
            "output_enabled": self.output_enabled(),
            "pedals": {k: {"angle": p.angle, "sensitivity": p.sensitivity, "vrchat": p.vrchat, "ratio": p.ratio,
                           "output": p.ratio if self.output_enabled() else 0.0} for k, p in self.pedals.items()},
        }

    # ---- クリップボード + XSOverlay ----
    def copy_and_notify(self, slot: str, entry: dict) -> None:
        text, memo = entry.get("text", ""), entry.get("memo", "")
        ok = copy_to_clipboard(text)
        name = self.config["param_names"][f"copy_{slot}"]
        self.last_copy = self.cat.t("log.copied" if ok else "log.copy_failed", name=name)
        self.launcher.log("info" if ok else "warn", self.last_copy)
        xs = self.config["xsoverlay"]
        if not xs["enabled"]:
            return
        payload = {"messageType": 1, "index": 0, "volume": 0.0, "audioPath": "", "timeout": 5,
                   "title": self.cat.t("notify.title"), "content": f"{name}\n{text}\n{memo}",
                   "useBase64Icon": False, "icon": "", "sourceApp": "VRC Pedal Controller"}
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.sendto(json.dumps(payload).encode("utf-8"), (xs["host"], xs["port"]))
        except OSError as e:
            self.launcher.log("warn", f"XSOverlay: {e}")

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        with self.lock:
            return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                    "status": self.status(), "config": self.config, "last_copy": self.last_copy,
                    "defaults": P.DEFAULT_CONFIG,
                    "osc_peer": self.launcher.link_status.get("publish", {}).get("osc.in.vrc", {}).get("state", "")}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_manual(self, _q, body: dict) -> dict:
        with self.lock:
            self.config["manual_output_enabled"] = bool(body.get("enabled"))
            self.refresh_outputs()
        self.save_config()
        return {"ok": True}

    def api_config(self, _q, body: dict) -> dict:
        cfg = body.get("config")
        if not isinstance(cfg, dict):
            return {"ok": False}
        with self.lock:
            merged = P.validate(P.merge(self.config, cfg))
            merged["sensitivity"] = self.config["sensitivity"]       # 感度は VRChat 側の操作で決まる
            merged["manual_output_enabled"] = self.config["manual_output_enabled"]
            self.config = merged
            self._build_handlers()
            self.refresh_outputs()
        self.save_config()
        self.send_ports()
        return {"ok": True, "config": self.config}

    def api_paste(self, _q, _b) -> dict:
        text = read_clipboard()
        return {"ok": text is not None, "text": text or ""}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/manual": self.api_manual, "/api/config": self.api_config,
                                          "/api/paste": self.api_paste}, launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on_link = self.on_link
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.run_background()
        self.send_ports()
        threading.Thread(target=self.tick_loop, name="tick", daemon=True).start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        with self.lock:                                   # 停止時は出力とメーターを 0 にしてから終える
            self.run_active = False
            for p in self.pedals.values():
                p.angle = 0.0
            self.sent_meter = None
            self.refresh_outputs()
        self.save_config()
        server.stop()
        L.bye()


# ---- Windows 依存の処理 ----
def activate_window(process_name: str, launcher: Launcher) -> None:
    """プロセス名が一致する最初の可視ウィンドウを前面に出す。"""
    try:
        import psutil
        import win32api
        import win32con
        import win32gui
        import win32process
    except ImportError as e:
        launcher.log("warn", f"window activation unavailable: {e}")
        return
    pids = set()
    for proc in psutil.process_iter(["pid", "name"]):
        name = proc.info.get("name")
        if name and name.lower() == process_name.lower():
            pids.add(proc.info["pid"])
    hwnds = []

    def enum(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd) \
                and win32process.GetWindowThreadProcessId(hwnd)[1] in pids:
            hwnds.append(hwnd)
    win32gui.EnumWindows(enum, None)
    if not hwnds:
        return
    hwnd = hwnds[0]
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001  前面化の制限に掛かった場合は入力を一時的に共有して再試行する
        try:
            fg_thread = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())[0]
            target_thread = win32process.GetWindowThreadProcessId(hwnd)[0]
            cur = win32api.GetCurrentThreadId()
            win32process.AttachThreadInput(cur, fg_thread, True)
            win32process.AttachThreadInput(cur, target_thread, True)
            win32gui.SetForegroundWindow(hwnd)
            win32process.AttachThreadInput(cur, fg_thread, False)
            win32process.AttachThreadInput(cur, target_thread, False)
        except Exception as e:  # noqa: BLE001
            launcher.log("warn", f"window activation failed: {e!r}")


def copy_to_clipboard(text: str) -> bool:
    """他アプリと競合して一時的に開けないことがあるので、短い間隔で数回だけ再試行する。"""
    try:
        import win32clipboard
    except ImportError:
        return False
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
            finally:
                win32clipboard.CloseClipboard()
            return True
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    return False


def read_clipboard() -> str | None:
    try:
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32clipboard.CF_UNICODETEXT):
                return win32clipboard.GetClipboardData(win32clipboard.CF_UNICODETEXT)
            return None
        finally:
            win32clipboard.CloseClipboard()
    except Exception:  # noqa: BLE001
        return None


if __name__ == "__main__":
    Controller().run()
