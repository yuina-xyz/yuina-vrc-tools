"""VRコントローラー(doc_v2/standard_plugins/vr_controller/README.md)。

SteamVR(OpenVR)から左右のコントローラーの入力を読み、`axis.out.controller.*` / `button.out.controller.*` へ出す。
OpenVR は Background アプリとして初期化する(SteamVR を起動させない)。読み取りは SteamVR Input
(アクションマニフェスト `steamvrctions.json`)を使う。SteamVR が終了したら閉じて、再び起動するのを待つ。
"""

from __future__ import annotations

import json
import os
import struct
import sys
import threading
import time
from pathlib import Path

import openvr

import controller_logic as C
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.1"
RETRY_S = 5.0
STATE_INTERVAL_S = 1.0
DEFAULT_CONFIG = {"schema_version": 1, "rate_hz": 60}
RATE_LIMITS = (10, 120)
APP_KEY = "yuina_vrc_tools.vr_controller"
ACTION_MANIFEST = HERE / "steamvr" / "actions.json"
ROLES = {"left": openvr.TrackedControllerRole_LeftHand, "right": openvr.TrackedControllerRole_RightHand}
NO_DEVICE = openvr.k_ulInvalidInputValueHandle


def validate(data: dict) -> dict:
    try:
        rate = int(data.get("rate_hz", DEFAULT_CONFIG["rate_hz"]))
    except (TypeError, ValueError):
        rate = DEFAULT_CONFIG["rate_hz"]
    return {"schema_version": 1, "rate_hz": max(RATE_LIMITS[0], min(RATE_LIMITS[1], rate))}


class VrController:
    def __init__(self) -> None:
        self.launcher = Launcher("VR Controller", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "config.json"
        self.lock = threading.Lock()
        self.config = self._load_config()
        self.system = None
        self.steamvr = False
        self.sender = C.Sender()
        self.input = None
        self.action_sets = None
        self.handles: dict[str, dict[str, int]] = {}  # 型 -> {アクション名: ハンドル}
        self.models: dict[int, str] = {}              # デバイス番号 -> 型番
        self.hands = {h: self._empty_hand(h) for h in C.HANDS}
        self.state_at = 0.0

    @staticmethod
    def _empty_hand(hand: str) -> dict:
        return {"connected": False, "model": "", "values": C.neutral(hand)}

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return validate(data if isinstance(data, dict) else {})

    def _save_config(self) -> None:
        self.path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- OpenVR(このスレッドだけが触る) ----
    def _open(self) -> bool:
        try:
            openvr.init(openvr.VRApplication_Background)
        except openvr.OpenVRError:
            return False                                   # SteamVR が起動していない
        self.system = openvr.VRSystem()
        self.steamvr = True
        self.models.clear()
        self._open_input()
        self.launcher.log("info", self.cat.t("log.steamvr_connected"))
        return True

    def _open_input(self) -> None:
        """SteamVR へ自分をアプリとして一時登録し(SteamVR を再起動すると消える)、アクションマニフェストを渡す。
        登録しないと、同じ python.exe の他の OpenVR アプリと区別されず、入力が届かないことがある。"""
        manifest = self.launcher.data_dir / "vr_controller.vrmanifest"
        manifest.write_text(json.dumps({"source": "builtin", "applications": [{
            "app_key": APP_KEY, "launch_type": "binary", "binary_path_windows": sys.executable,
            "is_dashboard_overlay": True, "action_manifest_path": str(ACTION_MANIFEST),
            "strings": {"en_us": {"name": "Yuina VRC tools - VR Controller"},
                        "ja_jp": {"name": "Yuina VRC tools - VRコントローラー"}}}]}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        apps = openvr.VRApplications()
        apps.addApplicationManifest(str(manifest), True)
        apps.identifyApplication(os.getpid(), APP_KEY)
        self.input = openvr.VRInput()
        self.input.setActionManifestPath(str(ACTION_MANIFEST))
        # pyopenvr の updateActionState は ctypes の配列以外を渡すと中身を捨てて空のセットを作るので、配列で持つ
        self.action_sets = (openvr.VRActiveActionSet_t * 1)()
        self.action_sets[0].ulActionSet = self.input.getActionSetHandle(C.ACTION_SET)
        self.handles = {"vector1": {}, "vector2": {}, "boolean": {}}
        for hand in C.HANDS:
            for kind, names in C.actions(hand).items():
                for name in names:
                    self.handles[kind][name] = self.input.getActionHandle(name)

    def _close(self) -> None:
        if self.system is not None:
            try:
                openvr.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self.system = None
        self.input = None
        self.steamvr = False
        self.models.clear()

    def _poll_events(self) -> bool:
        """SteamVR の終了なら True。デバイスの接続・切断があれば、覚えている型番を捨てる。"""
        event = openvr.VREvent_t()
        while self.system.pollNextEvent(event):
            if event.eventType == openvr.VREvent_Quit:
                return True
            if event.eventType in (openvr.VREvent_TrackedDeviceActivated, openvr.VREvent_TrackedDeviceDeactivated,
                                   openvr.VREvent_TrackedDeviceRoleChanged):
                self.models.clear()
        return False

    def _model(self, index: int) -> str:
        if index not in self.models:
            try:
                self.models[index] = self.system.getStringTrackedDeviceProperty(index, openvr.Prop_ModelNumber_String)
            except openvr.OpenVRError:
                self.models[index] = ""
        return self.models[index]

    def _read_actions(self) -> tuple[dict, dict]:
        """全アクションの今の値を読む。個々のアクションが読めなければ、そのアクションは有効でないとする。"""
        self.input.updateActionState(self.action_sets)
        analog, digital = {}, {}
        for kind in ("vector1", "vector2"):
            for name, h in self.handles[kind].items():
                try:
                    d = self.input.getAnalogActionData(h, NO_DEVICE)
                    analog[name] = (bool(d.bActive), d.x, d.y)
                except openvr.OpenVRError:
                    pass
        for name, h in self.handles["boolean"].items():
            try:
                d = self.input.getDigitalActionData(h, NO_DEVICE)
                digital[name] = (bool(d.bActive), bool(d.bState))
            except openvr.OpenVRError:
                pass
        return analog, digital

    def _read_hand(self, hand: str, analog: dict, digital: dict) -> dict:
        index = self.system.getTrackedDeviceIndexForControllerRole(ROLES[hand])
        if index == openvr.k_unTrackedDeviceIndexInvalid or not self.system.isTrackedDeviceConnected(index):
            return self._empty_hand(hand)
        return {"connected": True, "model": self._model(index), "values": C.decode(hand, analog, digital)}

    # ---- 発行 ----
    def _publish_all(self, now: float, force: bool = False) -> None:
        for hand in C.HANDS:
            for name, value in self.hands[hand]["values"].items():
                t = C.topic(hand, name)
                if self.sender.due(t, value, now) or force:
                    payload = bytes([value]) if isinstance(value, int) else struct.pack("<f", value)
                    self.launcher.publish(t, payload)
        if force or now - self.state_at >= STATE_INTERVAL_S:
            self.state_at = now
            self.launcher.publish("state.out.controller.status", json.dumps(self._status()).encode("utf-8"))

    def _status(self) -> dict:
        return {"steamvr": self.steamvr,
                "hands": {h: {"connected": v["connected"], "model": v["model"]} for h, v in self.hands.items()}}

    def vr_loop(self) -> None:
        next_open = 0.0
        while not self.launcher.stopping.wait(1.0 / self.config["rate_hz"]):
            now = time.monotonic()
            if self.system is None and now >= next_open:
                next_open = now + RETRY_S
                self._open()
            if self.system is not None:
                try:
                    if self._poll_events():
                        self.launcher.log("info", self.cat.t("log.steamvr_quit"))
                        self._close()
                        next_open = now + RETRY_S
                    else:
                        analog, digital = self._read_actions()
                        hands = {h: self._read_hand(h, analog, digital) for h in C.HANDS}
                        with self.lock:
                            self.hands = hands
                except Exception as e:  # noqa: BLE001  SteamVR が落ちた場合など
                    self.launcher.log("warn", f"OpenVR: {e!r}")
                    self._close()
                    next_open = now + RETRY_S
            if self.system is None:
                with self.lock:
                    self.hands = {h: self._empty_hand(h) for h in C.HANDS}     # 読めない間は中立を送り続ける
            self._publish_all(now)
        with self.lock:
            self.hands = {h: self._empty_hand(h) for h in C.HANDS}
        self._publish_all(time.monotonic(), force=True)                         # 止める前に中立へ戻す
        self._close()

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        with self.lock:
            hands = {h: dict(v) for h, v in self.hands.items()}
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                "steamvr": self.steamvr, "hands": hands, "config": self.config, "defaults": DEFAULT_CONFIG}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_config(self, _q, body: dict) -> dict:
        cfg = body.get("config")
        if not isinstance(cfg, dict):
            return {"ok": False}
        self.config = validate(cfg)
        self._save_config()
        return {"ok": True, "config": self.config}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/config": self.api_config}, launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.run_background()
        worker = threading.Thread(target=self.vr_loop, name="openvr", daemon=True)
        worker.start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        worker.join(3.0)
        server.stop()
        L.bye()


if __name__ == "__main__":
    VrController().run()
