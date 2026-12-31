"""正面リセット補償(doc_v2/standard_plugins/recenter_guard/README.md)。

SteamVR(OpenVR)で意図しない正面リセットを検出し、リセット前の向き・位置・高さへ書き戻す。
判定は guard_logic.py が行い、ここは OpenVR との出入り・画面・トピックを受け持つ。
OpenVR は Background アプリとして初期化する(SteamVR を起動させない)。
OpenVR に触るのは openvr スレッドだけで、画面やトピックからの操作は要求の列を通して渡す。
"""

from __future__ import annotations

import json
import queue
import threading
import time
from collections import deque
from pathlib import Path

import openvr

from guard_logic import Event, Guard, Pose, Sample, inverse, mul
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
TICK_S = 0.01
RETRY_S = 3.0
STATE_EVERY_S = 1.0                       # state のキープアライブ(08_payload_formats.md §1.4)
HISTORY_MAX = 20
DEFAULT_CONFIG = {"schema_version": 1, "auto_restore": True}
WARN_EVENTS = {"recenter_restore_failed", "recenter_undo_failed", "restore_mismatched"}
OK_EVENTS = {"recenter_restored", "recenter_undone"}
TOPIC_STATE = "state.out.recenter_guard.status"
TOPIC_EVENT = "event.out.recenter_guard.action"
TOPIC_CMD = "cmd.in.recenter_guard.control"


def validate(data: dict) -> dict:
    return {"schema_version": 1, "auto_restore": bool(data.get("auto_restore", DEFAULT_CONFIG["auto_restore"]))}


def _pose(m) -> Pose:
    return [[float(m.m[i][j]) for j in range(4)] for i in range(3)]


def _matrix(p: Pose):
    m = openvr.HmdMatrix34_t()
    for i in range(3):
        for j in range(4):
            m.m[i][j] = p[i][j]
    return m


class RecenterGuard:
    def __init__(self) -> None:
        self.launcher = Launcher("Recentre Guard", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "config.json"
        self.lock = threading.Lock()
        self.config = self._load_config()
        self.requests: queue.SimpleQueue = queue.SimpleQueue()
        self.system = None
        self.setup = None
        self.guard: Guard | None = None
        self.history: deque[dict] = deque(maxlen=HISTORY_MAX)   # 新しいものが先頭
        self.last_at: float | None = None
        self.seq = 0
        self.health = ""
        self.state_sent: tuple[str, float] = ("", 0.0)
        self._poses = [(openvr.TrackedDevicePose_t * 1)() for _ in range(3)]

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return validate(data if isinstance(data, dict) else {})

    def _save_config(self) -> None:
        self.path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    def set_auto(self, enabled: bool) -> None:
        with self.lock:
            if self.config["auto_restore"] == enabled:
                return
            self.config["auto_restore"] = enabled
            if self.guard is not None:
                self.guard.auto_restore = enabled
        self._save_config()
        self._record(Event("auto_on" if enabled else "auto_off"))

    # ---- 出来事 ----
    def _shift(self, ev: Event) -> dict:
        d = ev.diff
        if d is None:
            return {}
        return {"yaw_deg": round(abs(d.yaw_deg), 1), "distance_m": round(d.distance, 2), "height_m": round(d.dy, 2)}

    def _text(self, name: str, shift: dict) -> str:
        if not shift:
            return self.cat.t(f"event.{name}")
        return self.cat.t(f"event.{name}", shift=self.cat.t(
            "shift", yaw=f"{shift['yaw_deg']:.1f}", dist=f"{shift['distance_m']:.2f}", dy=f"{shift['height_m']:+.2f}"))

    def _record(self, ev: Event) -> None:
        """画面の履歴・本体のログ・event トピック・左ペインの色へ出す。"""
        now = time.time()
        shift = self._shift(ev)
        text = self._text(ev.name, shift)
        with self.lock:
            self.history.appendleft({"at": now, "name": ev.name, **shift})
            if ev.name.startswith("recenter_") and ev.name not in ("recenter_undone", "recenter_undo_failed"):
                self.last_at = now
        self.launcher.log("warn" if ev.name in WARN_EVENTS else "info", text)
        if ev.name.startswith(("recenter_", "restore_")):
            self.seq += 1
            self.launcher.publish(TOPIC_EVENT, json.dumps({"seq": self.seq, "name": ev.name, "at": now, **shift}).encode("utf-8"))
        if ev.name in WARN_EVENTS:
            self._report_health(ev.name)
        elif ev.name in OK_EVENTS:
            self._report_health("")

    def _report_health(self, name: str) -> None:
        """左ペインの色。書き戻せなかったら黄色にし、次に書き戻せたら戻す。変わったときだけ送る。"""
        if name == self.health:
            return
        self.health = name
        if name:
            self.launcher.status("warn", self.cat.t(f"status.{name}"))
        else:
            self.launcher.status("ok")

    # ---- OpenVR(このスレッドだけが触る) ----
    def _open(self) -> bool:
        try:
            openvr.init(openvr.VRApplication_Background)
        except openvr.OpenVRError:
            return False                                       # SteamVR が起動していない
        try:
            self.system = openvr.VRSystem()
            self.setup = openvr.VRChaperoneSetup()
        except openvr.OpenVRError:
            self._shutdown()
            return False
        with self.lock:
            self.guard = Guard(self._restore, self.config["auto_restore"])
        self._record(Event("steamvr_connected"))
        return True

    def _shutdown(self) -> None:
        try:
            openvr.shutdown()
        except Exception:  # noqa: BLE001
            pass
        self.system = self.setup = None

    def _close(self) -> None:
        if self.system is None:
            return
        self._shutdown()
        with self.lock:
            self.guard = None
        self._report_health("")                                # SteamVR を待っている間は警告にしない

    def _restore(self, target: Sample) -> bool:
        s = self.setup
        s.revertWorkingCopy()
        s.setWorkingStandingZeroPoseToRawTrackingPose(_matrix(target.standing))
        s.setWorkingSeatedZeroPoseToRawTrackingPose(_matrix(target.seated))
        return bool(s.commitWorkingCopy(openvr.EChaperoneConfigFile_Live))

    def _poll_events(self, now: float) -> bool:
        """SteamVR が終了するなら False。"""
        event = openvr.VREvent_t()
        while self.system.pollNextEvent(event):
            if event.eventType == openvr.VREvent_Quit:
                self.system.acknowledgeQuit_Exiting()
                return False
            if event.eventType in (openvr.VREvent_StandingZeroPoseReset, openvr.VREvent_SeatedZeroPoseReset):
                self.guard.reset_signalled(now)
        return True

    def _sample(self, now: float) -> Sample | None:
        raw, standing, seated = self._poses
        for arr, origin in ((raw, openvr.TrackingUniverseRawAndUncalibrated), (standing, openvr.TrackingUniverseStanding),
                            (seated, openvr.TrackingUniverseSeated)):
            self.system.getDeviceToAbsoluteTrackingPose(origin, 0.0, arr)
        if not (raw[0].bPoseIsValid and standing[0].bPoseIsValid and seated[0].bPoseIsValid):
            return None
        r = _pose(raw[0].mDeviceToAbsoluteTracking)
        return Sample(now, mul(r, inverse(_pose(standing[0].mDeviceToAbsoluteTracking))),
                      mul(r, inverse(_pose(seated[0].mDeviceToAbsoluteTracking))))

    def _handle_requests(self, now: float) -> None:
        while True:
            try:
                req = self.requests.get_nowait()
            except queue.Empty:
                return
            if req == "undo" and self.guard is not None:
                with self.lock:
                    ev = self.guard.undo(now)
                if ev is not None:
                    self._record(ev)

    def vr_loop(self) -> None:
        next_open = 0.0
        while not self.launcher.stopping.wait(TICK_S):
            now = time.monotonic()
            if self.system is None:
                self._drain()                                  # 接続していない間の取り消しは捨てる
                self._publish_state(now)
                if now < next_open:
                    continue
                next_open = now + RETRY_S
                if not self._open():
                    continue
            try:
                if not self._poll_events(now):
                    self._record(Event("steamvr_quit"))
                    self._close()
                    next_open = now + RETRY_S
                    continue
                sample = self._sample(now)
                with self.lock:
                    events = self.guard.tick(now, sample)
                for ev in events:
                    self._record(ev)
                self._handle_requests(now)
            except Exception as e:  # noqa: BLE001  SteamVR が落ちた場合など
                self.launcher.log("warn", f"OpenVR: {e!r}")
                self._close()
                next_open = now + RETRY_S
            self._publish_state(now)
        self._close()

    def _drain(self) -> None:
        while True:
            try:
                self.requests.get_nowait()
            except queue.Empty:
                return

    # ---- 状態 ----
    def snapshot(self) -> dict:
        with self.lock:
            g = self.guard
            last = None
            if g is not None and g.last is not None:
                last = {"name": g.last.name, "at": self.last_at, "undone": g.last_undone, **self._shift(g.last)}
            return {"steamvr": g is not None, "hmd": bool(g and g.hmd), "auto_restore": self.config["auto_restore"],
                    "detected": g.detected if g else 0, "restored": g.restored if g else 0,
                    "can_undo": bool(g and g.can_undo), "last": last}

    def _publish_state(self, now: float) -> None:
        """変わったらすぐ、変わらなくても1秒ごとに送る。"""
        body = json.dumps({"schema_version": 1, **self.snapshot()})
        sent, at = self.state_sent
        if body == sent and now - at < STATE_EVERY_S:
            return
        self.state_sent = (body, now)
        self.launcher.publish(TOPIC_STATE, body.encode("utf-8"))

    # ---- リンク ----
    def on_link(self, _sender: str, topic: str, payload: bytes) -> None:
        if topic != TOPIC_CMD:
            return
        try:
            cmd = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(cmd, dict):
            return
        self.command(cmd.get("op"), cmd.get("args") if isinstance(cmd.get("args"), dict) else {})

    def command(self, op, args: dict) -> bool:
        """画面と cmd.in.recenter_guard.control の共通の入口(topics.md §3)。"""
        if op == "undo":
            self.requests.put("undo")
            return True
        if op == "set_auto":
            enabled = not self.config["auto_restore"] if args.get("toggle") else args.get("enabled")
            if isinstance(enabled, bool):
                self.set_auto(enabled)
                return True
        return False

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        s = self.snapshot()
        with self.lock:
            history = [dict(h) for h in self.history]
        for h in history:
            h["text"] = self._text(h["name"], {k: h[k] for k in ("yaw_deg", "distance_m", "height_m") if k in h})
        if s["last"]:
            s["last"]["text"] = self._text(s["last"]["name"], {k: s["last"][k] for k in ("yaw_deg", "distance_m", "height_m")
                                                               if k in s["last"]})
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION, "warn": self.health,
                "history": history, **s}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_command(self, _q, body: dict) -> dict:
        return {"ok": self.command(body.get("op"), body.get("args") if isinstance(body.get("args"), dict) else {})}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/command": self.api_command},
                           launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on_link = self.on_link
        L.run_background()
        worker = threading.Thread(target=self.vr_loop, name="openvr", daemon=True)
        worker.start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        worker.join(3.0)
        server.stop()
        L.bye()


if __name__ == "__main__":
    RecenterGuard().run()
