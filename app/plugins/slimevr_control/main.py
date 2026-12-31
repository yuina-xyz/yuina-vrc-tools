"""SlimeVR操作(doc_v2/standard_plugins/slimevr_control/README.md)。

SlimeVR Server へ SolarXR(WebSocket)で繋ぎ、プロファイルの切り替え・各種リセット・
取り付け向きの微調整を、画面と OSC の両方から行う。SlimeVR Server 本体は変更しない。

OSC受信は「OSC → cmd」の変換に過ぎず、実際の処理は `cmd.in.slimevr.control` と同じ入口を通る。
"""

from __future__ import annotations

import json
import struct
import threading
import time
from pathlib import Path

import mount_math as M
import profile_logic as L
from launcher_client import Catalog, Launcher, WebServer
from solarxr_client import SolarXR

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
MOUNT_COALESCE_S = 0.05                  # 連打をまとめてから送る(§5.6)
BRIDGE_TOPIC = "state.out.vrc.osc"       # OSCブリッジの存在確認に使う固定トピック(§5.9)
BRIDGE_STALE_S = 3.0                     # ブリッジの state は1Hz。これより古ければ届いていないとみなす


def osc_value(payload: bytes):
    """OSCメッセージの最初の引数を、型を保ったまま返す(i→int / f,d→float / T,F→bool)。

    値1つを読むだけなので、python-osc を入れずに直接読む(vrc_pedal と同じ方針)。
    """
    try:
        end = payload.index(b"\0")
        pos = (end + 4) & ~3
        tags_end = payload.index(b"\0", pos)
        if payload[pos:pos + 1] != b"," or tags_end - pos < 2:
            return None
        tag = payload[pos + 1:pos + 2]
        arg = (tags_end + 4) & ~3
        if tag == b"f":
            return float(struct.unpack(">f", payload[arg:arg + 4])[0])
        if tag == b"i":
            return int(struct.unpack(">i", payload[arg:arg + 4])[0])
        if tag == b"d":
            return float(struct.unpack(">d", payload[arg:arg + 8])[0])
        if tag == b"T":
            return True
        if tag == b"F":
            return False
    except (ValueError, struct.error):
        pass
    return None


class SlimeVRControl:
    def __init__(self) -> None:
        self.launcher = Launcher("SlimeVR Control", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.launcher.data_dir / "config.json"
        self.profiles_path = self.launcher.data_dir / "profiles.json"

        self.lock = threading.RLock()
        self.config = self._load_json(self.config_path, L.validate_config)
        self.profiles = self._load_json(self.profiles_path, L.clean_profiles)
        self.rules = L.RuleEngine(self.config)

        self.seq = 0
        self.state = ("idle", "")        # 本体へ送った最後の status
        self.warn_key = ""               # 黄色の理由(言語ファイルのキー)
        self.last_action = None          # 画面に出す最後の操作結果
        self.wait_until = 0.0             # 遅延リセットの待機終了時刻
        self.wait_kind = ""
        self._pending_mounts = {}
        self._mount_timer = None
        self.bridge_state = None         # OSCブリッジの最後の state.out.vrc.osc
        self.bridge_seen = 0.0

        self.client = SolarXR(self.config["server_url"], on_log=self._client_log)
        self.web = WebServer(HERE / "web", {
            "/api/strings": self.api_strings,
            "/api/state": self.api_state,
            "/api/command": self.api_command,
            "/api/config": self.api_config,
            "/api/profiles": self.api_profiles,
            "/api/mount": self.api_mount,
        }, launcher=self.launcher)

    # ------------------------------------------------------------------
    # 保存
    # ------------------------------------------------------------------
    @staticmethod
    def _load_json(path: Path, clean):
        try:
            return clean(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return clean({})

    def _save_json(self, path: Path, data) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def save_config(self) -> None:
        with self.lock:
            self._save_json(self.config_path, self.config)
            self.rules.set_config(self.config)
            self.client.set_url(self.config["server_url"])
        self.send_ports()

    def save_profiles(self) -> None:
        with self.lock:
            self._save_json(self.profiles_path, self.profiles)

    # ------------------------------------------------------------------
    # 本体への報告
    # ------------------------------------------------------------------
    def _client_log(self, level: str, text: str) -> None:
        self.launcher.log(level, text)

    def next_seq(self) -> int:
        with self.lock:
            self.seq += 1
            return self.seq

    def emit(self, name: str, **fields) -> None:
        payload = {"seq": self.next_seq(), "name": name, "at": time.time()}
        payload.update(fields)
        self.launcher.publish("event.out.slimevr.action",
                              json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def set_action(self, key: str, ok: bool = True, **params) -> None:
        self.last_action = {"at": time.time(), "ok": ok, "text": self.cat.t(key, **params)}

    def warn(self, key: str) -> None:
        self.warn_key = key

    def clear_warn(self) -> None:
        self.warn_key = ""

    def report_status(self) -> None:
        """左ペインの状態インジケータ(§5.9)。状態が変わったときだけ送る。"""
        if not self.client.connected:
            state, detail = "idle", self.cat.t("status.waiting")
        elif self.warn_key:
            state, detail = "warn", self.cat.t(self.warn_key)
        else:
            state, detail = "ok", self.cat.t("status.connected")
        if (state, detail) != self.state:
            self.state = (state, detail)
            self.launcher.status(state, detail)

    def publish_state(self) -> None:
        snapshot = self.client.snapshot()
        profile, index = self.current_profile(snapshot)
        trackers = []
        for key, entry in sorted(snapshot.items()):
            if not entry.get("is_imu"):
                continue
            mount = M.from_quat(entry.get("mounting_orientation"))
            trackers.append({"key": key,
                             "name": entry.get("custom_name") or entry.get("display_name") or key,
                             "body_part": entry.get("body_part") or "NONE",
                             "battery": entry.get("battery"),
                             "ok": entry.get("status") == "OK",
                             "mount": mount})
        payload = {"schema_version": 1,
                   "connected": self.client.connected,
                   "local_ip": self.client.local_ip,
                   "paused": self.client.paused,
                   "osc_enabled": self.config["osc"]["enabled"],
                   "profile": ({"number": L.profile_number(index), "name": profile.get("name")}
                               if profile else None),
                   "trackers": trackers}
        self.launcher.publish("state.out.slimevr.status",
                              json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def send_ports(self) -> None:
        """実際に購読するOSCトピックだけを本体へ知らせる(plugin/07_discovery.md §3)。"""
        topics = self.rules.topics()
        self.launcher.send({"type": "ports", "publish": [],
                            "subscribe": [{"topic": t, "kind": "osc", "label": t.split("/")[-1]}
                                          for t in topics]})

    # ------------------------------------------------------------------
    # プロファイル
    # ------------------------------------------------------------------
    def current_profile(self, snapshot: dict):
        """いまの割り当てと一致するプロファイルを、一覧の上から順に探す(§5.4)。

        返り値は (profile, index)。一致するものが無ければ (None, -1) = 未選択。
        複製などで同じ組み合わせのプロファイルが複数あるときは、一覧の上位を適用中とみなす。
        「最後に適用したもの」は覚えない。起動直後でも、公式GUIで変えられた後でも、
        いまサーバーから読み取った割り当てだけで決まるようにするためである。
        OSC の番号は並び順そのものなので index から作る(§5.8)。
        """
        with self.lock:
            profiles = list(self.profiles["profiles"])
        if not snapshot:
            return None, -1
        for index, profile in enumerate(profiles):
            if L.compare(profile, snapshot) == "exact":
                return profile, index
        return None, -1

    def apply_profile(self, number=None, name=None, source: str = "ui") -> dict:
        with self.lock:
            profile, index = L.find_profile(self.profiles, number=number, name=name)
        if profile is None:
            self.set_action("action.profile_missing", ok=False)
            return {"ok": False, "error": "no_such_profile"}
        if not self.client.connected:
            self.set_action("action.not_connected", ok=False)
            return {"ok": False, "error": "not_connected"}

        verify = self.config["verify_after_apply"]

        def job(conn):
            self.client.busy = "apply"
            snapshot = SolarXR.poll_snapshot(conn)
            assigns, missing, cleared = L.plan_apply(profile, snapshot)
            SolarXR.send_assigns(conn, assigns)
            self._note_assigns(assigns)
            bad = []
            if verify and assigns:
                time.sleep(0.3)
                after = SolarXR.poll_snapshot(conn)
                if after:
                    bad = L.verify(assigns, after)
            self._after_apply(profile, index, assigns, missing, cleared, bad, verify)

        self.client.submit(job)
        return {"ok": True}

    def _note_assigns(self, assigns: list) -> None:
        """送った割り当てを手元の現在値へ入れる(次の取得までの1秒間、照合が食い違わないように)。"""
        for want in assigns:
            self.client.note_local(want["key"], {"body_part": want["body_part"],
                                                 "custom_name": want["custom_name"],
                                                 "mounting_orientation": want["quat"]})

    def _after_apply(self, profile, index, assigns, missing, cleared, bad, verified) -> None:
        name = profile.get("name")
        number = L.profile_number(index)
        if bad:
            self.warn("warn.apply_mismatch")
            self.set_action("action.apply_failed", ok=False, name=name, count=len(bad))
            self.emit("profile_apply_failed", profile=name, number=number,
                      applied=len(assigns), skipped=len(missing), verified=verified, failed=bad)
            return
        if missing:
            self.warn("warn.missing_trackers")
            self.set_action("action.applied_missing", ok=False, name=name, count=len(missing))
        else:
            self.clear_warn()
            self.set_action("action.applied", name=name, count=len(assigns))
        self.emit("profile_applied", profile=name, number=number,
                  applied=len(assigns), skipped=len(missing), cleared=len(cleared), verified=verified)

    # ------------------------------------------------------------------
    # リセットとその他の操作
    # ------------------------------------------------------------------
    def do_reset(self, reset_type: str, target="all", delay_s=None) -> dict:
        if reset_type not in L.RESET_TYPES:
            return {"ok": False, "error": "bad_type"}
        if not self.client.connected:
            self.set_action("action.not_connected", ok=False)
            return {"ok": False, "error": "not_connected"}
        if isinstance(target, list):
            parts, target_name = [str(p) for p in target], "custom"
        else:
            parts, target_name = L.RESET_TARGETS.get(str(target), []), str(target)
        delay = self.config["reset_delay_s"][reset_type] if delay_s is None else max(0.0, float(delay_s))
        timeout = self.config["reset_response_timeout_s"]

        def job(conn):
            self.client.busy = "reset"
            self.wait_kind, self.wait_until = reset_type, time.time() + delay
            try:
                result = SolarXR.reset(conn, reset_type, parts, delay, timeout)
            finally:
                self.wait_until, self.wait_kind = 0.0, ""
            if result["ok"]:
                self.clear_warn()
                self.set_action("action.reset_done", type=self.cat.t("reset." + reset_type),
                                target=self.cat.t("target." + target_name))
                self.emit("reset_finished", reset=reset_type, target=target_name)
            else:
                self.warn("warn.reset_timeout")
                self.set_action("action.reset_timeout", ok=False, type=self.cat.t("reset." + reset_type))
                self.emit("reset_timeout", reset=reset_type, target=target_name, started=result["started"])

        self.client.submit(job)
        return {"ok": True}

    def simple_op(self, op: str, args: dict) -> dict:
        if not self.client.connected:
            self.set_action("action.not_connected", ok=False)
            return {"ok": False, "error": "not_connected"}

        def job(conn):
            if op == "clear_mounting":
                SolarXR.clear_mounting(conn)
                self.set_action("action.mounting_cleared")
                self.emit("mounting_cleared")
            elif op == "clear_drift":
                SolarXR.clear_drift(conn)
                self.set_action("action.drift_cleared")
                self.emit("drift_cleared")
            elif op == "pause_tracking":
                paused = (not self.client.paused) if args.get("toggle") else bool(args.get("paused"))
                SolarXR.set_pause(conn, paused)
                self.client.paused = paused
                self.set_action("action.paused" if paused else "action.resumed")
                self.emit("tracking_paused" if paused else "tracking_resumed")

        self.client.submit(job)
        return {"ok": True}

    def run_op(self, op: str, args: dict, source: str = "ui") -> dict:
        """画面・OSC・`cmd.in.slimevr.control` の共通の入口(§3)。"""
        args = args if isinstance(args, dict) else {}
        if op == "apply_profile":
            return self.apply_profile(number=args.get("number"), name=args.get("name"), source=source)
        if op == "reset":
            return self.do_reset(str(args.get("type") or "yaw"), args.get("target", "all"),
                                 args.get("delay_s"))
        if op in ("clear_mounting", "clear_drift", "pause_tracking"):
            return self.simple_op(op, args)
        if op == "reload":
            with self.lock:
                self.config = self._load_json(self.config_path, L.validate_config)
                self.profiles = self._load_json(self.profiles_path, L.clean_profiles)
                self.rules.set_config(self.config)
            self.send_ports()
            return {"ok": True}
        return {"ok": False, "error": "unknown_op"}

    # ------------------------------------------------------------------
    # 取り付け向きの微調整(サーバーへ即時反映し、適用中のプロファイルへも保存する)
    # ------------------------------------------------------------------
    def set_mount(self, key: str, mount: dict) -> dict:
        snapshot = self.client.snapshot()
        if snapshot.get(key) is None:
            return {"ok": False, "error": "not_connected"}
        targets = {key: M.clean_mount(mount)}
        saved = self._save_mount(key, targets[key], snapshot)
        with self.lock:
            self._pending_mounts.update(targets)
            if self._mount_timer is None:
                self._mount_timer = threading.Timer(MOUNT_COALESCE_S, self._flush_mounts)
                self._mount_timer.daemon = True
                self._mount_timer.start()
        return {"ok": True, "saved": saved, "applied": {k: v for k, v in targets.items()}}

    def _save_mount(self, key: str, mount: dict, snapshot: dict) -> str:
        """微調整した向きを、適用中のプロファイルのそのトラッカーへ書く(§8.3)。

        保存ボタンを置かないので、1回押すたびにここを通る。保存先は適用中のプロファイルに限る(§5.6)。
        返り値は保存したプロファイル名。保存しなかったときは空文字。
        """
        profile, index = self.current_profile(snapshot)
        if profile is None:
            return ""
        with self.lock:
            items = self.profiles["profiles"]
            if not (0 <= index < len(items)):
                return ""
            slot = items[index]["slots"].get(key)
            if slot is None:
                return ""                # そのトラッカーは適用中のプロファイルに載っていない
            slot["mount"] = mount
            name = items[index]["name"]
        self.save_profiles()
        self.emit("mount_adjusted", profile=name, tracker=key, mount=mount)
        return name

    def _flush_mounts(self) -> None:
        with self.lock:
            pending, self._pending_mounts = self._pending_mounts, {}
            self._mount_timer = None
        if not pending:
            return
        snapshot = self.client.snapshot()
        assigns = []
        for key, mount in pending.items():
            entry = snapshot.get(key)
            if entry is None:
                continue
            assigns.append({"key": key, "device_id": entry["device_id"], "tracker_num": entry["tracker_num"],
                            "body_part": entry.get("body_part") or "NONE", "quat": M.to_quat(mount),
                            "custom_name": entry.get("custom_name") or "",
                            "drift": bool(entry.get("allow_drift_compensation"))})
        if assigns:
            self.client.submit(lambda conn: SolarXR.send_assigns(conn, assigns))
            self._note_assigns(assigns)

    # ------------------------------------------------------------------
    # webview の API
    # ------------------------------------------------------------------
    def api_strings(self, _query, _body) -> dict:
        return {"strings": self.cat.strings(), "lang": self.cat.tag}

    def api_state(self, _query, _body) -> dict:
        snapshot = self.client.snapshot()
        profile, index = self.current_profile(snapshot)
        trackers = []
        for key, entry in sorted(snapshot.items()):
            mount = M.from_quat(entry.get("mounting_orientation"))
            trackers.append({"key": key, "is_imu": bool(entry.get("is_imu")),
                             "auto_name": entry.get("display_name") or "",
                             "custom_name": entry.get("custom_name") or "",
                             "body_part": entry.get("body_part") or "NONE",
                             "battery": entry.get("battery"), "status": entry.get("status"),
                             "mount": mount, "yaw": M.total_yaw(mount), "custom": M.is_custom(mount)})
        with self.lock:
            profiles = json.loads(json.dumps(self.profiles["profiles"]))
            config = json.loads(json.dumps(self.config))
        wait = None
        if self.wait_until > time.time():
            wait = {"kind": self.wait_kind, "left": round(self.wait_until - time.time(), 1)}
        return {"lang": self.cat.tag, "version": VERSION, "theme": self.launcher.theme,
                "connected": self.client.connected, "local_ip": self.client.local_ip,
                "paused": self.client.paused, "busy": self.client.busy, "wait": wait,
                "warn": self.cat.t(self.warn_key) if self.warn_key else "",
                "profile": ({"number": L.profile_number(index), "name": profile.get("name"),
                             "index": index} if profile else None),
                "trackers": trackers, "profiles": profiles, "config": config,
                "defaults": L.DEFAULT_CONFIG, "osc_last": self.rules.last_run,
                "osc": self.osc_status(),
                "last_action": self.last_action,
                "body_parts": sorted(L.RESET_TARGETS["lower"] + L.RESET_TARGETS["upper"]),
                "presets": M.PRESET_ORDER}

    def api_command(self, _query, body) -> dict:
        return self.run_op(str(body.get("op") or ""), body.get("args") or {}, source="ui")

    def api_config(self, _query, body) -> dict:
        with self.lock:
            self.config = L.validate_config(body.get("config"))
        self.save_config()
        return {"ok": True, "config": self.config}

    def api_profiles(self, _query, body) -> dict:
        """一覧の編集(保存・削除・複製・並べ替え)。適用は /api/command で行う。"""
        action = str(body.get("action") or "")
        with self.lock:
            items = self.profiles["profiles"]
            index = body.get("index")
            index = int(index) if isinstance(index, int) or (isinstance(index, str) and index.isdigit()) else None

            if action == "save_current":
                snapshot = self.client.snapshot()
                slots = L.slots_from_snapshot(snapshot)
                if not slots:
                    return {"ok": False, "error": "no_trackers"}
                items.append({"name": str(body.get("name") or "").strip()[:64] or
                              self.cat.t("profile.untitled"), "slots": slots})
            elif action == "update" and index is not None and 0 <= index < len(items):
                incoming = L.clean_profiles({"profiles": [body.get("profile")]})["profiles"]
                if not incoming:
                    return {"ok": False, "error": "bad_profile"}
                items[index] = incoming[0]
            elif action == "delete" and index is not None and 0 <= index < len(items):
                items.pop(index)
            elif action == "duplicate" and index is not None and 0 <= index < len(items):
                copy = json.loads(json.dumps(items[index]))
                copy["name"] = (copy["name"] + " +")[:64]
                items.insert(index + 1, copy)
            elif action == "move" and index is not None and 0 <= index < len(items):
                to = max(0, min(len(items) - 1, index + int(body.get("by") or 0)))
                items.insert(to, items.pop(index))
            else:
                return {"ok": False, "error": "bad_action"}
        self.save_profiles()
        return {"ok": True, "profiles": self.profiles["profiles"]}

    def api_mount(self, _query, body) -> dict:
        return self.set_mount(str(body.get("key") or ""), body.get("mount") or {})

    # ------------------------------------------------------------------
    # 本体・リンクチャネル
    # ------------------------------------------------------------------
    def on_link(self, _sender: str, topic: str, payload: bytes) -> None:
        if topic == BRIDGE_TOPIC:
            try:
                state = json.loads(payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return
            if isinstance(state, dict):
                self.bridge_state, self.bridge_seen = state, time.monotonic()
            return
        if topic == "cmd.in.slimevr.control":
            try:
                msg = json.loads(payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return
            if isinstance(msg, dict):
                self.run_op(str(msg.get("op") or ""), msg.get("args") or {}, source="cmd")
            return
        if topic.startswith(L.TOPIC_PREFIX):
            value = osc_value(payload)
            if value is None:
                return
            for command in self.rules.feed(topic[len(L.TOPIC_PREFIX):], value):
                self.run_op(command["op"], command["args"], source="osc")

    def on_language(self, msg: dict) -> None:
        self.cat.set_lang(msg.get("lang", self.cat.requested))
        self.state = ("", "")            # 文言が変わるので次のループで送り直す

    def osc_status(self) -> dict:
        """OSCブリッジの状態(§5.9)。

        ブリッジの有無は `state.out.vrc.osc`(固定トピック)の `link_status` で見る。
        `osc.out.vrc/avatar/parameters/…` の相手の数では判定しない。ブリッジは実際に受信した
        アドレスだけを `ports` で報告するため、アバターがまだ送っていないパラメータは
        ブリッジが動いていても相手0件になる。
        """
        subscribe = self.launcher.link_status.get("subscribe", {})
        bridge = subscribe.get(BRIDGE_TOPIC, {}).get("state", "")
        fresh = self.bridge_state is not None and time.monotonic() - self.bridge_seen < BRIDGE_STALE_S
        if bridge != "connected":
            fresh = False
        params = {}
        for topic, value in subscribe.items():
            if topic.startswith(L.TOPIC_PREFIX):
                params[topic[len(L.TOPIC_PREFIX):]] = value.get("peers", 0) > 0
        return {"bridge": bridge or "unknown",
                "receiving": bool(fresh and self.bridge_state.get("receiving")),
                "params": params}

    def check_osc_peer(self) -> None:
        """OSC操作が有効なのにOSCブリッジが居ない場合の警告(§5.9)。"""
        active = self.config["osc"]["enabled"] and bool(self.rules.topics())
        bridge = self.launcher.link_status.get("subscribe", {}).get(BRIDGE_TOPIC, {}).get("state")
        if active and bridge in ("idle", "missing"):
            if not self.warn_key:
                self.warn("warn.no_osc_bridge")
        elif self.warn_key == "warn.no_osc_bridge":
            self.clear_warn()

    def run(self) -> None:
        L_ = self.launcher
        L_.on_link = self.on_link
        L_.on("language_changed", self.on_language)
        self.web.start()
        L_.hello(ui_url=self.web.url)
        L_.run_background()
        L_.send({"type": "ui_ready"})
        self.send_ports()
        self.client.start()

        while not L_.stopping.wait(1.0):
            try:
                self.check_osc_peer()
                self.report_status()
                self.publish_state()
            except Exception as exc:     # noqa: BLE001  1周失敗しても止めない
                L_.log("error", f"state loop failed: {exc!r}")

        self.client.stop()
        self.web.stop()
        L_.bye()


if __name__ == "__main__":
    SlimeVRControl().run()
