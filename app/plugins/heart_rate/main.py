"""Bluetooth Heart Rate(doc_v2/standard_plugins/heart_rate/README.md)。

標準の Heart Rate Service(0x180D)を持つ Bluetooth LE 機器を複数登録し、使える1台の心拍数を
Int で VRChat へ送る(既定 /avatar/parameters/VRCOSC/Heartrate/Value)。
BLE の処理は専用スレッドの asyncio イベントループで行う。ペアリングは不要。
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

from bleak import BleakClient, BleakScanner
from pythonosc.osc_message_builder import OscMessageBuilder

import hr_logic as H
from launcher_client import Catalog, Launcher, WebServer

HERE = Path(__file__).resolve().parent
VERSION = "0.2.1"
HR_SERVICE = "0000180d-0000-1000-8000-00805f9b34fb"
HR_MEASUREMENT = "00002a37-0000-1000-8000-00805f9b34fb"
BATTERY_SERVICE = "0000180f-0000-1000-8000-00805f9b34fb"
BATTERY_LEVEL = "00002a19-0000-1000-8000-00805f9b34fb"
SCAN_LIMIT_S = 60.0
CONNECT_TIMEOUT_S = 20.0
GATT_TIMEOUT_S = 10.0                    # 通知の購読・電池残量の読み取り。WinRT は応答が返らないことがある
FIRST_RETRY_S = 2.0
MONITOR_RESTART_S = 60.0                 # 見張りのスキャンに広告がこの時間まったく届かなければ、スキャンをやり直す
MONITOR_RETRY_S = 30.0                   # 見張りのスキャンを始められなかったときの待ち時間
DEFAULT_CONFIG = {
    "schema_version": 2,
    "devices": [],                       # [{"address", "name"}] 並び順が優先順位
    "osc_address": "/avatar/parameters/VRCOSC/Heartrate/Value",
    "receive_timeout_s": 60.0,
    "switch_delay_s": 15.0,
    "reconnect_s": 30.0,                 # 再接続の待ち時間の上限(2秒から倍々に増やす)
    "battery_interval_s": 300.0,
    "scan_hr_only": True,                # デバイスを探すとき、心拍サービスを広告している機器だけを出す
}
LIMITS = {"receive_timeout_s": (5.0, 300.0), "switch_delay_s": (0.0, 120.0),
          "reconnect_s": (5.0, 120.0), "battery_interval_s": (30.0, 3600.0)}
OLD_DEFAULTS = {"receive_timeout_s": 15.0, "switch_delay_s": 5.0, "reconnect_s": 10.0}   # schema_version 1 の既定値


def validate(data: dict) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if int(data.get("schema_version") or 1) < 2:
        # 既定値のまま使っていた項目は新しい既定値へ移す(利用者が変えた値は残す)
        data = {k: v for k, v in data.items() if not (k in OLD_DEFAULTS and v == OLD_DEFAULTS[k])}
    for k, (lo, hi) in LIMITS.items():
        try:
            cfg[k] = max(lo, min(hi, float(data.get(k, cfg[k]))))
        except (TypeError, ValueError):
            pass
    address = str(data.get("osc_address") or "").strip()
    cfg["osc_address"] = address if address.startswith("/") else DEFAULT_CONFIG["osc_address"]
    cfg["scan_hr_only"] = bool(data.get("scan_hr_only", DEFAULT_CONFIG["scan_hr_only"]))
    seen, devices = set(), []
    for d in data.get("devices") or []:
        if isinstance(d, dict) and d.get("address") and str(d["address"]).upper() not in seen:
            seen.add(str(d["address"]).upper())
            devices.append({"address": str(d["address"]).upper(), "name": str(d.get("name") or "")[:64]})
    cfg["devices"] = devices
    return cfg


class HeartRate:
    def __init__(self) -> None:
        self.launcher = Launcher("Bluetooth Heart Rate", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "config.json"
        self.lock = threading.RLock()
        self.config = self._load_config()
        self.devices: dict[str, H.Device] = {}
        self.selector = H.Selector(self.config["receive_timeout_s"], self.config["switch_delay_s"])
        self.health = H.Health(time.monotonic())
        self.health_state = ""
        self.loop = asyncio.new_event_loop()
        self.connect_lock = asyncio.Lock()   # 接続とサービスの検出は1台ずつ行う(WinRT は同時に行うと失敗しやすい)
        self.tasks: dict[str, asyncio.Task] = {}
        self.monitor: asyncio.Task | None = None
        self.last_advert = 0.0
        self.scanner: BleakScanner | None = None
        self.scan_until = 0.0
        self.found: dict[str, dict] = {}
        self.current: H.Device | None = None
        self.sent_any = False
        self.sent_zero = False
        self._sync_devices()

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return validate(data if isinstance(data, dict) else {})

    def _save_config(self) -> None:
        self.path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    def _sync_devices(self) -> None:
        """設定の並び順どおりに Device を揃え、接続タスクを起動・停止する。"""
        with self.lock:
            wanted = [d["address"] for d in self.config["devices"]]
            if any(a not in self.devices for a in wanted):
                self.health.restart(time.monotonic())            # 追加したデバイスが接続するまでは警告にしない
            self.devices = {a: self.devices.get(a) or H.Device(a, "") for a in wanted}
            for d in self.config["devices"]:
                self.devices[d["address"]].name = d["name"]
            self.selector.timeout_s = self.config["receive_timeout_s"]
            self.selector.switch_delay_s = self.config["switch_delay_s"]
        self.loop.call_soon_threadsafe(self._sync_tasks)

    def _sync_tasks(self) -> None:
        for address in list(self.tasks):
            if address not in self.devices:
                self.tasks.pop(address).cancel()
        for address in self.devices:
            if address not in self.tasks:
                self.tasks[address] = self.loop.create_task(self._device_task(address))
        if self.devices and self.monitor is None:
            self.monitor = self.loop.create_task(self._monitor())
        elif not self.devices and self.monitor is not None:
            self.monitor.cancel()                                # 登録が無ければ無線を使わない
            self.monitor = None

    # ---- BLE(asyncio スレッド) ----
    async def _device_task(self, address: str) -> None:
        """接続 → 通知の購読 → 切断または無通知を待つ、を繰り返す。待ち時間は倍々に増やす(§5.2)。"""
        backoff = H.Backoff(FIRST_RETRY_S, self.config["reconnect_s"])
        last_error = ""
        while not self.launcher.stopping.is_set():
            backoff.maximum_s = self.config["reconnect_s"]
            wait = None
            gone = asyncio.Event()
            # 心拍と電池のサービスだけを検出する(関係のないサービスの検出で失敗・遅延しないように)
            client = BleakClient(address, disconnected_callback=lambda _c, g=gone: self.loop.call_soon_threadsafe(g.set),
                                 services=[HR_SERVICE, BATTERY_SERVICE], timeout=CONNECT_TIMEOUT_S,
                                 winrt=dict(use_cached_services=False))
            try:
                async with self.connect_lock:
                    await client.connect()       # 広告を受信できてから接続する(bleak が先に探す)
                    hr = client.services.get_characteristic(HR_MEASUREMENT)
                    if hr is not None:
                        await asyncio.wait_for(client.start_notify(hr, lambda _s, data: self._on_measurement(address, bytes(data))),
                                               GATT_TIMEOUT_S)
                if hr is None:
                    self.launcher.log("warn", self.cat.t("log.no_hr_service", name=self._name(address)))
                    wait = self.config["reconnect_s"] * 2
                else:
                    with self.lock:
                        self.devices[address].on_connected(time.monotonic())
                    last_error = ""
                    self.launcher.log("info", self.cat.t("log.connected", name=self._name(address)))
                    await self._hold(client, address, gone, backoff)
            except asyncio.CancelledError:
                await self._disconnect(client)
                raise
            except Exception as e:  # noqa: BLE001  範囲外・電源オフ・Bluetooth 無効・応答なしなど
                error = str(e) or type(e).__name__
                if error != last_error:                          # 同じ理由の失敗を再試行のたびに記録しない
                    self.launcher.log("warn", self.cat.t("log.connect_failed", name=self._name(address), error=error))
                    last_error = error
            finally:
                with self.lock:
                    dev = self.devices.get(address)
                    was = dev is not None and dev.connected
                    if dev is not None:
                        dev.on_disconnected()
                if was:
                    self.launcher.log("info", self.cat.t("log.disconnected", name=self._name(address)))
                await self._disconnect(client)                   # 失敗しても GATT セッションを必ず閉じる
            await asyncio.sleep(wait if wait is not None else backoff.next())

    async def _hold(self, client: BleakClient, address: str, gone: asyncio.Event, backoff: H.Backoff) -> None:
        """切断されるか、通知が receive_timeout_s 届かなくなるまで戻らない。電池残量(0x2A19)もここで扱う。"""
        ch = client.services.get_characteristic(BATTERY_LEVEL)
        await self._read_battery(client, address, ch)
        if ch is not None and "notify" in ch.properties:
            # 通知に対応していても、実際には残量が変わっても送ってこない機器が多い。購読は早く反映するための補助で、
            # 更新の当てにはしない(定期の読み取りは購読していても止めない)。
            try:
                await asyncio.wait_for(client.start_notify(ch, lambda _s, data: self._set_battery(address, data)),
                                       GATT_TIMEOUT_S)
            except Exception:  # noqa: BLE001  購読できない機器もある。読み取りだけで続ける
                pass
        next_battery = time.monotonic() + self.config["battery_interval_s"]
        while not gone.is_set():
            try:
                await asyncio.wait_for(gone.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
            now = time.monotonic()
            with self.lock:
                dev = self.devices.get(address)
                if dev is None:
                    return
                silent = dev.silent_for(now)
                if dev.last_valid is not None:
                    backoff.reset()                              # 値が届いたので、次に切れたら短い待ち時間から始める
            if silent >= self.config["receive_timeout_s"]:
                # 接続したままでも通知だけが止まることがある。切断して接続し直す
                self.launcher.log("warn", self.cat.t("log.silent", name=self._name(address), sec=f"{silent:.0f}"))
                return
            if ch is not None and now >= next_battery:
                next_battery = now + self.config["battery_interval_s"]
                await self._read_battery(client, address, ch)

    async def _read_battery(self, client: BleakClient, address: str, ch) -> None:
        """電池残量を1回読む。読めない機器・一時的な失敗があっても諦めず、次の間隔でまた試す。"""
        if ch is None:
            return
        try:
            self._set_battery(address, await asyncio.wait_for(client.read_gatt_char(ch), GATT_TIMEOUT_S))
        except Exception:  # noqa: BLE001  読めない機器もある
            pass

    async def _disconnect(self, client: BleakClient) -> None:
        try:
            await asyncio.wait_for(client.disconnect(), GATT_TIMEOUT_S)
        except Exception:  # noqa: BLE001
            pass

    async def _monitor(self) -> None:
        """受信感度(RSSI)を得るため、登録デバイスの広告をパッシブスキャンで受け取り続ける(§5.6)。
        Windows には接続中の機器の RSSI を読む手段が無い。パッシブはこちらから電波を出さないので、接続への影響を抑えられる。"""
        last_error = ""
        while not self.launcher.stopping.is_set():
            wait = 0.0
            scanner = BleakScanner(detection_callback=lambda device, adv: self._on_advert(device.address, adv.rssi),
                                   scanning_mode="passive")
            try:
                await scanner.start()
                last_error = ""
                self.last_advert = time.monotonic()
                # Bluetooth を切り替えるとスキャンは黙って止まるので、広告が途絶えたらやり直す
                while time.monotonic() - self.last_advert < MONITOR_RESTART_S:
                    await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  Bluetooth が無効・パッシブスキャンに対応しないアダプターなど
                error = str(e) or type(e).__name__
                if error != last_error:
                    self.launcher.log("warn", self.cat.t("log.monitor_failed", error=error))
                    last_error = error
                wait = MONITOR_RETRY_S
            finally:
                try:
                    await asyncio.wait_for(scanner.stop(), GATT_TIMEOUT_S)
                except Exception:  # noqa: BLE001  始まっていないスキャンを止めたときも含む
                    pass
            await asyncio.sleep(wait)

    def _on_advert(self, address: str, rssi: int | None) -> None:
        now = time.monotonic()
        self.last_advert = now
        with self.lock:
            dev = self.devices.get(address.upper())
            if dev is not None:
                dev.on_advert(rssi, now)

    def _set_battery(self, address: str, data) -> None:
        if data:
            with self.lock:
                if address in self.devices:
                    self.devices[address].battery = max(0, min(100, data[0]))

    def _on_measurement(self, address: str, data: bytes) -> None:
        bpm, contact = H.parse_measurement(data)
        with self.lock:
            dev = self.devices.get(address)
            if dev is not None:
                dev.connected = True
                dev.on_measurement(bpm, contact, time.monotonic(), self.config["receive_timeout_s"])

    def _name(self, address: str) -> str:
        dev = self.devices.get(address)
        return (dev.name if dev and dev.name else "") or address

    async def _scan(self) -> None:
        def seen(device, adv):
            self._on_advert(device.address, adv.rssi)
            self.found[device.address.upper()] = {
                "address": device.address.upper(), "name": device.name or adv.local_name or "",
                "rssi": adv.rssi, "hr": HR_SERVICE in [u.lower() for u in adv.service_uuids]}
        if self.scanner is None:
            self.found.clear()
            self.scanner = BleakScanner(detection_callback=seen)
            try:
                await self.scanner.start()
            except Exception as e:  # noqa: BLE001  Bluetooth が無効など
                self.scanner = None
                self.launcher.log("error", self.cat.t("log.scan_failed", error=str(e) or type(e).__name__))

    async def _stop_scan(self) -> None:
        scanner, self.scanner = self.scanner, None
        if scanner is not None:
            try:
                await scanner.stop()
            except Exception:  # noqa: BLE001
                pass

    # ---- 出力(1秒ごと) ----
    def output_loop(self) -> None:
        while not self.launcher.stopping.wait(1.0):
            now = time.monotonic()
            if self.scanner is not None and now >= self.scan_until:
                asyncio.run_coroutine_threadsafe(self._stop_scan(), self.loop)
            with self.lock:
                dev = self.selector.choose(list(self.devices.values()), now)
                if dev is not None and (self.current is None or dev.address != self.current.address):
                    self.launcher.log("info", self.cat.t("log.using", name=self._name(dev.address)))
                self.current = dev
                bpm = H.clamp_bpm(dev.bpm) if dev is not None else None
                state = self.state(now)
                warn = self.health.warn(dev is not None, now, self.config["receive_timeout_s"])
                registered = bool(self.devices)
            if bpm is not None:
                self.send_value(bpm)
                self.sent_any, self.sent_zero = True, False
            elif self.sent_any and not self.sent_zero:
                self.send_value(0)                               # 取れなくなったら 0 を1回送ってから止める
                self.sent_zero = True
            self.launcher.publish("state.out.body.heart_rate", json.dumps(state).encode("utf-8"))
            self._report_health(warn, registered)

    def _report_health(self, warn: bool, registered: bool) -> None:
        """左ペインの色(§5.5)。変わったときだけ送る。"""
        key = ("status.no_devices" if not registered else "status.no_value") if warn else ""
        if key == self.health_state:
            return
        self.health_state = key
        if key:
            self.launcher.status("warn", self.cat.t(key))
        else:
            self.launcher.status("ok")

    def send_value(self, bpm: int) -> None:
        b = OscMessageBuilder(address=self.config["osc_address"])
        b.add_arg(int(bpm), OscMessageBuilder.ARG_TYPE_INT)
        self.launcher.publish("osc.in.vrc", b.build().dgram)

    def state(self, now: float) -> dict:
        cur = self.current
        return {"bpm": H.clamp_bpm(cur.bpm) if cur else None, "source": cur.address if cur else None,
                "devices": [{"id": d.address, "name": d.name, "connected": d.connected,
                             "receiving": d.receiving(now, self.config["receive_timeout_s"]),
                             "bpm": d.bpm, "battery": d.battery} for d in self.devices.values()]}

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        now = time.monotonic()
        with self.lock:
            st = self.state(now)
            for row, dev in zip(st["devices"], self.devices.values(), strict=True):
                row["contact"] = dev.contact
                row["age"] = round(now - dev.last_valid, 1) if dev.last_valid is not None else None
                row["selected"] = self.current is not None and dev.address == self.current.address
                row["rssi"] = dev.signal(now)
                row["rssi_level"] = H.rssi_level(row["rssi"])
        found = sorted(self.found.values(), key=lambda f: (not f["hr"], -(f["rssi"] or -999)))
        shown = [{**f, "rssi_level": H.rssi_level(f["rssi"])}
                 for f in found if f["hr"] or not self.config["scan_hr_only"]]
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION, "state": st,
                "config": self.config, "defaults": DEFAULT_CONFIG, "scanning": self.scanner is not None,
                "found": shown, "hidden": len(found) - len(shown), "warn": self.health_state,
                "osc_peer": self.launcher.link_status.get("publish", {}).get("osc.in.vrc", {}).get("state", "")}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_config(self, _q, body: dict) -> dict:
        cfg = body.get("config")
        if not isinstance(cfg, dict):
            return {"ok": False}
        with self.lock:
            self.config = validate(cfg)
        self._save_config()
        self._sync_devices()
        return {"ok": True, "config": self.config}

    def api_scan(self, _q, body: dict) -> dict:
        if body.get("start"):
            self.scan_until = time.monotonic() + SCAN_LIMIT_S
            asyncio.run_coroutine_threadsafe(self._scan(), self.loop)
        else:
            asyncio.run_coroutine_threadsafe(self._stop_scan(), self.loop)
        return {"ok": True}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {"/api/state": self.api_state, "/api/strings": self.api_strings,
                                          "/api/config": self.api_config, "/api/scan": self.api_scan},
                           launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.run_background()
        threading.Thread(target=self.loop.run_forever, name="ble", daemon=True).start()
        self._sync_devices()
        output = threading.Thread(target=self.output_loop, name="output", daemon=True)
        output.start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        output.join(timeout=2.0)                             # 周期の送信が終わってから最後の 0 を送る(0 が上書きされないように)
        if self.sent_any and not self.sent_zero:
            self.send_value(0)                               # §4: 停止時、最後に送ったのが 0 でなければ 0 を送る
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop).result(timeout=4.0)
        except Exception:  # noqa: BLE001  切断が終わらなくても終了する(プロセス終了で接続は切れる)
            pass
        server.stop()
        L.bye()

    async def _shutdown(self) -> None:
        await self._stop_scan()
        tasks = list(self.tasks.values()) + ([self.monitor] if self.monitor else [])
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    HeartRate().run()
