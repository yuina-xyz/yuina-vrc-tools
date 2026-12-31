"""HMDバッテリー(doc_v2/standard_plugins/hmd_battery/README.md)。

SteamVR(OpenVR)から HMD のバッテリー残量を読み、下がり続けているときに XSOverlay へ通知する。
OpenVR は Background アプリとして初期化する(SteamVR を起動させない)。セッションは保ったまま読み続け、
SteamVR が終了したら閉じて、再び起動するのを待つ。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import openvr

import xsoverlay
from battery_logic import DropDetector, NoValueWatch
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.1"
RETRY_S = 30.0
NO_VALUE_GRACE_S = 60.0                  # SteamVR に接続してから残量が取れないまま、これだけ経ったら警告にする
DEFAULT_CONFIG = {
    "schema_version": 2,
    "poll_interval_s": 10.0,
    "drop_enabled": True,
    "step_pct": 5.0,
    "window_min": 10.0,
    "rise_pct": 2.0,
    "thresholds": [30, 20, 10],
    "xsoverlay": {"enabled": True, "host": "127.0.0.1", "port": 42069, "volume": 0.5, "timeout_s": 5.0},
}
OLD_THRESHOLDS = [20, 10]                # schema_version 1 の既定値
LIMITS = {"poll_interval_s": (5.0, 120.0), "step_pct": (1.0, 50.0), "window_min": (1.0, 120.0), "rise_pct": (1.0, 20.0)}


def _num(value, lo, hi, default):
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def validate(data: dict) -> dict:
    cfg = {k: v for k, v in DEFAULT_CONFIG.items() if k != "xsoverlay"}
    for k, (lo, hi) in LIMITS.items():
        cfg[k] = _num(data.get(k), lo, hi, DEFAULT_CONFIG[k])
    cfg["drop_enabled"] = bool(data.get("drop_enabled", DEFAULT_CONFIG["drop_enabled"]))
    th = data.get("thresholds", DEFAULT_CONFIG["thresholds"])
    if int(data.get("schema_version") or 1) < 2 and th == OLD_THRESHOLDS:
        th = DEFAULT_CONFIG["thresholds"]                  # 既定値のまま使っていたら新しい既定値へ移す
    cfg["thresholds"] = sorted({int(_num(t, 1, 99, 0)) for t in th if _num(t, 1, 99, 0)}, reverse=True) \
        if isinstance(th, list) else list(DEFAULT_CONFIG["thresholds"])
    xs_in = data.get("xsoverlay") if isinstance(data.get("xsoverlay"), dict) else {}
    xs = dict(DEFAULT_CONFIG["xsoverlay"])
    xs.update(enabled=bool(xs_in.get("enabled", xs["enabled"])),
              host=str(xs_in.get("host") or xs["host"]).strip(),
              port=int(_num(xs_in.get("port"), 1, 65535, xs["port"])),
              volume=_num(xs_in.get("volume"), 0.0, 1.0, xs["volume"]),
              timeout_s=_num(xs_in.get("timeout_s"), 1.0, 30.0, xs["timeout_s"]))
    cfg["xsoverlay"] = xs
    return cfg


class HmdBattery:
    def __init__(self) -> None:
        self.launcher = Launcher("HMD Battery", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "config.json"
        self.lock = threading.Lock()
        self.config = self._load_config()
        self.detector = self._detector()
        self.system = None
        self.steamvr = False
        self.percent: float | None = None
        self.read_at = 0.0
        self.latest: dict | None = None               # 最後に知らせた通知(テストは含めない)。履歴は本体のログに残す
        self.no_value = NoValueWatch(NO_VALUE_GRACE_S)
        self.health = ""

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return validate(data if isinstance(data, dict) else {})

    def _save_config(self) -> None:
        self.path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    def _detector(self) -> DropDetector:
        c = self.config
        return DropDetector(c["step_pct"], c["window_min"], c["rise_pct"], tuple(c["thresholds"]), c["drop_enabled"])

    # ---- OpenVR(このスレッドだけが触る) ----
    def _open(self) -> bool:
        try:
            openvr.init(openvr.VRApplication_Background)
        except openvr.OpenVRError:
            return False                                   # SteamVR が起動していない
        self.system = openvr.VRSystem()
        self.steamvr = True
        self.no_value.start(time.monotonic())
        self.launcher.log("info", self.cat.t("log.steamvr_connected"))
        return True

    def _close(self) -> None:
        if self.system is not None:
            try:
                openvr.shutdown()
            except Exception:  # noqa: BLE001
                pass
        self.system = None
        self.steamvr = False
        self.percent = None
        self.no_value.stop()
        self._report_health()                              # SteamVR を待っている間は警告にしない

    def _report_health(self) -> None:
        """左ペインの色。SteamVR に接続しているのに残量が取れない状態が続いたら黄色にする。変わったときだけ送る。"""
        key = "status.no_value" if self.no_value.warn(time.monotonic()) else ""
        if key == self.health:
            return
        self.health = key
        if key:
            self.launcher.status("warn", self.cat.t(key))
        else:
            self.launcher.status("ok")

    def _quit_requested(self) -> bool:
        event = openvr.VREvent_t()
        while self.system.pollNextEvent(event):
            if event.eventType == openvr.VREvent_Quit:
                return True
        return False

    def _read(self) -> float | None:
        hmd = openvr.k_unTrackedDeviceIndex_Hmd
        if not self.system.isTrackedDeviceConnected(hmd):
            return None
        try:
            # 報告しない HMD でも残量のプロパティは 0 を返すことがあるため、先に報告の有無を確かめる
            if not self.system.getBoolTrackedDeviceProperty(hmd, openvr.Prop_DeviceProvidesBatteryStatus_Bool):
                return None
            value = self.system.getFloatTrackedDeviceProperty(hmd, openvr.Prop_DeviceBatteryPercentage_Float)
        except openvr.OpenVRError:
            return None                                    # バッテリーを報告しない HMD
        if value <= 0.0:
            return None                                    # 接続直後に一時的に 0 が返る。0% の HMD は動いていないので値なしとする
        return round(min(1.0, value) * 100, 1)

    def vr_loop(self) -> None:
        next_open = 0.0
        next_read = 0.0
        while not self.launcher.stopping.wait(1.0):
            now = time.monotonic()
            if self.system is None:
                if now < next_open:
                    continue
                next_open = now + RETRY_S
                if not self._open():
                    continue
                next_read = 0.0
            try:
                if self._quit_requested():
                    self.launcher.log("info", self.cat.t("log.steamvr_quit"))
                    self._close()
                    next_open = now + RETRY_S
                    continue
                if now >= next_read:
                    next_read = now + self.config["poll_interval_s"]
                    self._on_reading(self._read(), now)
            except Exception as e:  # noqa: BLE001  SteamVR が落ちた場合など
                self.launcher.log("warn", f"OpenVR: {e!r}")
                self._close()
                next_open = now + RETRY_S
        self._close()

    def _on_reading(self, pct: float | None, now: float) -> None:
        with self.lock:
            self.percent, self.read_at = pct, now
            events = self.detector.update(pct, now) if pct is not None else []
        self.no_value.update(pct is not None, now)
        self._report_health()
        state = {"percent": pct, "steamvr": self.steamvr}
        self.launcher.publish("state.out.hmd.battery", json.dumps(state).encode("utf-8"))
        text = self._message(events)
        if text:
            self._notify(text)

    def _message(self, events: list[dict]) -> str:
        """同時に起きた出来事は1つの通知にまとめる。しきい値を先に書く。"""
        lines = []
        for e in sorted(events, key=lambda e: e["kind"] != "threshold"):
            if e["kind"] == "threshold":
                lines.append(self.cat.t("notify.threshold", threshold=e["threshold"], pct=f"{e['pct']:.0f}"))
            elif e["kind"] == "drop":
                lines.append(self.cat.t("notify.drop", boundary=f"{e['boundary']:g}", step=f"{self.config['step_pct']:g}",
                                        minutes=f"{e['minutes']:g}", pct=f"{e['pct']:.0f}"))
        return "\n".join(lines)

    def _notify(self, text: str, test: bool = False) -> str:
        xs = self.config["xsoverlay"]
        error = ""
        if xs["enabled"] or test:
            error = xsoverlay.notify(xs["host"], xs["port"], self.cat.t("notify.title"), text, "Yuina VRC tools",
                                     xs["timeout_s"], xs["volume"])
        if not test:
            with self.lock:
                self.latest = {"at": time.time(), "text": text, "error": error}
        self.launcher.log("warn" if error else "info", text if not error else f"{text} (XSOverlay: {error})")
        return error

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        with self.lock:
            d = self.detector
            return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                    "steamvr": self.steamvr, "percent": self.percent,
                    "age": round(time.monotonic() - self.read_at) if self.percent is not None else None,
                    "low": d.low, "crossed_ago": round(time.monotonic() - d.crossed_at) if d.crossed_at else None,
                    "boundary": (d.bucket + 1) * d.step_pct if d.bucket is not None else None,
                    "next_boundary": d.next_boundary(), "pending_thresholds": d.pending_thresholds(),
                    "latest": self.latest, "warn": self.health, "config": self.config, "defaults": DEFAULT_CONFIG}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_config(self, _q, body: dict) -> dict:
        cfg = body.get("config")
        if not isinstance(cfg, dict):
            return {"ok": False}
        with self.lock:
            self.config = validate(cfg)
            self.detector = self._detector()               # 設定を変えたら数え直す
        self._save_config()
        return {"ok": True, "config": self.config}

    def api_test(self, _q, _b) -> dict:
        pct = self.percent
        error = self._notify(self.cat.t("notify.test", pct="--" if pct is None else f"{pct:.0f}"), test=True)
        return {"ok": not error, "error": error}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/config": self.api_config, "/api/test": self.api_test},
                           launcher=self.launcher)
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
    HmdBattery().run()
