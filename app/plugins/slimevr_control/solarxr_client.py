"""SlimeVR Server との SolarXR 接続(doc_v2/standard_plugins/slimevr_control/behaviour.md §1〜§5.3)。

プロトコルの扱いの決定事項は同じ場所の README.md §2(実サーバーで検証済み)。

**リーダースレッドは性能の工夫ではなく、接続を保つための必須要素である。**
ポート21110を持つ `WebSocketVRBridge` は `connectionLostTimeout = 1` で動いており、
1秒ごとに Ping を送り、1.5秒 Pong が返らない接続をコード1006で切る。
`websocket-client` は `recv_data()` の中にいる間しか Pong を返さないので、
受信を止めた瞬間に切られる(behaviour.md §1)。

サーバーとのやり取りは**すべて1本のワーカースレッド**で行う。複数のスレッドが同じ受信キューから
応答を取り合うと、他方のリクエストの応答を横取りしてしまうため。
"""

from __future__ import annotations

import os
import queue
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import flatbuffers                                                   # noqa: E402
import websocket                                                     # noqa: E402

from solarxr_protocol import (                                       # noqa: E402
    AssignTrackerRequestT, BodyPart, ClearDriftCompensationRequestT, ClearMountingResetRequestT,
    DataFeedConfigT, DataFeedMessage, DataFeedMessageHeaderT, DataFeedUpdate, DeviceDataMaskT,
    DeviceIdT, MessageBundle, MessageBundleT, PollDataFeedT, QuatT, ResetRequestT, ResetStatus,
    ResetType, RpcMessage, RpcMessageHeaderT, ServerInfosRequestT, SetPauseTrackingRequestT,
    TrackerDataMaskT, TrackerIdT, TrackerStatus, TrackingPauseStateRequestT,
)

CONNECT_TIMEOUT = 5.0
RECONNECT_BASE_DELAY = 0.15
RECONNECT_MAX_DELAY = 5.0
POLL_INTERVAL_S = 1.0

BODY_PART_NAME = {v: k for k, v in vars(BodyPart).items() if not k.startswith("_") and isinstance(v, int)}
BODY_PART_VALUE = {name: value for value, name in BODY_PART_NAME.items()}
RESET_TYPE_VALUE = {"yaw": ResetType.Yaw, "full": ResetType.Full, "mounting": ResetType.Mounting}
TRACKER_STATUS_NAME = {v: k for k, v in vars(TrackerStatus).items()
                       if not k.startswith("_") and isinstance(v, int)}


def _s(value):
    return value.decode("utf-8") if isinstance(value, bytes) else value


def pack_bundle(rpc_msgs=None, data_feed_msgs=None) -> bytes:
    bundle = MessageBundleT()
    bundle.rpcMsgs = rpc_msgs
    bundle.dataFeedMsgs = data_feed_msgs
    builder = flatbuffers.Builder(1024)
    builder.Finish(bundle.Pack(builder))
    return bytes(builder.Output())


def rpc_header(message_type, message_obj):
    header = RpcMessageHeaderT()
    header.messageType = message_type
    header.message = message_obj
    return header


# ---------------------------------------------------------------------------
# 受信フレームの修復(§5.1)
# ---------------------------------------------------------------------------
#
# SlimeVR Server は `DataFeedUpdate.devices` に null(オフセット 0)を混ぜて送ってくることがある。
# `DataFeedBuilder.createDeviceData()` が「トラッカーを1つも持たないデバイス」に対して 0 を返し、
# 呼び出し側がその 0 をそのままベクタへ詰めるためである。該当するのは、ドングルは繋がっているが
# 紐付いたトラッカーが全部電源オフのとき・VMC / VRChat OSC の受信が有効なとき・UDPトラッカーが
# ハンドシェイク直後でセンサ情報をまだ送っていないとき。
#
# FlatBuffers では**テーブルのベクタの要素に 0 を入れてはいけない**(0 で「未設定」を表せるのは
# テーブルの *フィールド* だけ)。0 はバッファ終端を指すオフセットとして書き込まれ、そこを
# テーブルの先頭として読もうとした Python ランタイムが
# `struct.error: unpack_from requires a buffer of at least <長さ+4> bytes ... (actual buffer size
# is <長さ>)` で落ちる。公式GUI(JavaScript)は範囲外の読みを黙って undefined にするため壊れない。
#
# `MessageBundleT.InitFromPackedBuf()` は全デバイスを一度に展開する「読めるか落ちるか」の口しか
# 持たないので、解析の *前* にバイト列を直す。ベクタは長さを要素の手前に持つため、生きている要素を
# 前へ詰めて長さを減らせば正しいベクタになる(余った末尾は誰も参照しない死にバイトとして残る)。
# 要素は前方向の符号なしオフセットなので、より手前のスロットへ動かすと値は必ず大きくなり、
# 負になることはない。
#
# 空のデバイスにはトラッカーが無く、捨てても状態には何も欠けないため、黙って直す。

_DEVICES_VTABLE_SLOT = 4                 # `DataFeedUpdate.devices`(最初のフィールド)


def _table_looks_valid(buf: bytearray, pos: int) -> bool:
    """`pos` が FlatBuffers のテーブル先頭としてあり得るか。

    テーブルの先頭には vtable への*後ろ向き*の32ビット符号付きオフセットがあり、vtable は自身の
    大きさで始まる。その両方がバッファに収まっているかを見れば、終端を指す不正なオフセットは落ちる。
    """
    if pos < 4 or pos + 4 > len(buf):
        return False
    vtable = pos - struct.unpack_from("<i", buf, pos)[0]
    if vtable < 0 or vtable + 2 > len(buf):
        return False
    vtable_size = struct.unpack_from("<H", buf, vtable)[0]
    return vtable_size >= 4 and vtable + vtable_size <= len(buf)


def _compact_table_vector(buf: bytearray, table, vtable_offset: int) -> int:
    """テーブルのベクタから読めない要素を取り除き、除いた数を返す(`buf` を直接書き換える)。"""
    o = table.Offset(vtable_offset)
    if o == 0:
        return 0
    first = table.Vector(o)
    length = table.VectorLen(o)
    if length <= 0 or first + 4 * length > len(buf):
        return 0

    kept = []
    for j in range(length):
        slot = first + 4 * j
        target = slot + struct.unpack_from("<I", buf, slot)[0]
        if _table_looks_valid(buf, target):
            kept.append(target)
    if len(kept) == length:
        return 0

    for j, target in enumerate(kept):
        slot = first + 4 * j
        struct.pack_into("<I", buf, slot, target - slot)
    struct.pack_into("<I", buf, first - 4, len(kept))
    return length - len(kept)


def repair_bundle(buf: bytearray) -> int:
    """受信フレームの `DataFeedUpdate.devices` から null 要素を取り除き、取り除いた数を返す。

    `buf` は `bytearray` で、その場で書き換える。想定外の中身はそのままにする
    (直してもなお読めないフレームは `ServerConnection.recv_bundle()` が捨てる)。
    """
    try:
        bundle = MessageBundle.GetRootAs(buf, 0)
        message_count = bundle.DataFeedMsgsLength()
    except Exception:                    # noqa: BLE001  根元から読めないなら触らない
        return 0

    dropped = 0
    for i in range(message_count):
        try:
            header = bundle.DataFeedMsgs(i)
            if header is None or header.MessageType() != DataFeedMessage.DataFeedUpdate:
                continue
            union = header.Message()
            if union is None:
                continue
            update = DataFeedUpdate()
            update.Init(union.Bytes, union.Pos)
            dropped += _compact_table_vector(buf, update._tab, _DEVICES_VTABLE_SLOT)
        except Exception:                # noqa: BLE001  1つ読めなくても他のメッセージは直す
            continue
    return dropped


class ConnectionClosed(websocket.WebSocketException):
    """サーバーから切られた(またはソケットが死んだ)。"""


class ServerConnection:
    """1本の接続と、常に `recv_data()` に居るリーダースレッド。"""

    def __init__(self, url: str) -> None:
        self.url = url
        self._ws = None
        self._inbox = queue.Queue()
        self._reader = None
        self._stop = threading.Event()
        self._failure = None

    def connect(self) -> None:
        self.close()
        self._stop = threading.Event()
        self._inbox = queue.Queue()
        self._failure = None
        # enable_multithread=True は必須。リーダーが recv 中にワーカーが同じソケットへ送るため、
        # フレームの読み書きをロックさせないと交ざる。
        ws = websocket.WebSocket(enable_multithread=True)
        ws.connect(self.url, timeout=CONNECT_TIMEOUT)
        ws.settimeout(None)              # リーダーは無期限ブロック。待ち時間はキュー側で測る
        self._ws = ws
        self._reader = threading.Thread(target=self._read_loop, args=(ws, self._stop),
                                        name="solarxr-reader", daemon=True)
        self._reader.start()

    def close(self) -> None:
        self._stop.set()
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close()
            except Exception:            # noqa: BLE001  閉じられないなら放っておく
                pass
        reader, self._reader = self._reader, None
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)

    def _read_loop(self, ws, stop) -> None:
        while not stop.is_set():
            try:
                opcode, data = ws.recv_data()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as exc:     # noqa: BLE001
                self._fail(stop, exc)
                return
            if opcode == websocket.ABNF.OPCODE_BINARY:
                self._inbox.put(data)
            elif opcode == websocket.ABNF.OPCODE_CLOSE:
                # CLOSE を黙って捨てない。捨てると、切られた事実が後で別の送信の
                # WinError 10053 として表面化する(behaviour.md §1)。
                self._fail(stop, ConnectionClosed("the server closed the connection"))
                return

    def _fail(self, stop, exc) -> None:
        if stop.is_set():
            return                       # こちらから閉じた場合は失敗ではない
        self._failure = exc
        self._inbox.put(None)

    def _check(self) -> None:
        if self._failure is not None:
            raise self._failure
        if self._ws is None:
            raise ConnectionClosed("not connected")

    def send_binary(self, payload: bytes) -> None:
        self._check()
        self._ws.send_binary(payload)

    def drain(self) -> None:
        """送る前に古いフレームを捨てる(サーバーは状態更新を全クライアントへ配る)。"""
        while True:
            try:
                if self._inbox.get_nowait() is None:
                    self._check()
                    return
            except queue.Empty:
                return

    def recv_bundle(self, timeout: float):
        """次の `MessageBundle` を返す。`timeout` の間に読めるものが来なければ None。

        フレームは解析の前に `repair_bundle()` を通す。それでも読めないフレームは**捨てて次を待つ**。
        サーバーの壊れたブロードキャスト1つで、適用中の操作や接続そのものを巻き込んで
        落とさないためである(§5.1)。
        """
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._check()
                return None
            try:
                data = self._inbox.get(timeout=remaining)
            except queue.Empty:
                self._check()
                return None
            if data is None:
                self._check()
                return None
            buf = bytearray(data)
            repair_bundle(buf)
            try:
                return MessageBundleT.InitFromPackedBuf(buf, 0)
            except Exception:            # noqa: BLE001  flatbuffers の struct.error など
                continue


class _Job:
    __slots__ = ("fn", "done", "result", "error")

    def __init__(self, fn):
        self.fn = fn
        self.done = threading.Event()
        self.result = None
        self.error = None


class SolarXR:
    """接続の維持・1秒ごとの状態取得・命令の実行を1本のワーカースレッドで行う。"""

    def __init__(self, url: str, on_update=None, on_log=None) -> None:
        self.url = url
        self.on_update = on_update        # callable(snapshot: dict) 取得のたび
        self.on_log = on_log              # callable(level, text)
        self._conn = None
        self._jobs = queue.Queue()
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._snapshot = {}
        self.connected = False
        self.local_ip = None
        self.paused = False
        self.busy = ""                    # 実行中の操作名(画面に出す)
        self._thread = None

    # ---- ライフサイクル ----
    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="solarxr", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._jobs.put(None)
        if self._conn is not None:
            self._conn.close()

    def set_url(self, url: str) -> None:
        if url != self.url:
            self.url = url
            self.submit(lambda conn: conn.close())      # 次のループで新しいURLへ繋ぎ直す

    # ---- 呼び出し ----
    def submit(self, fn) -> None:
        """ワーカースレッドで実行する(結果を待たない)。"""
        self._jobs.put(_Job(fn))

    def call(self, fn, timeout: float = 10.0):
        """ワーカースレッドで実行し、結果を待つ。"""
        job = _Job(fn)
        self._jobs.put(job)
        if not job.done.wait(timeout):
            raise TimeoutError("solarxr worker is busy")
        if job.error is not None:
            raise job.error
        return job.result

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._snapshot)

    def note_local(self, key: str, fields: dict) -> None:
        """サーバーへ送った値を、手元の現在値にも先に入れる。

        現在値は1秒ごとの取得で入れ替わるため、送った直後は古い値が残る。
        プロファイルとの照合(§5.4)はこの現在値を見るので、送った分を入れておかないと
        次の取得までの1秒間だけ「どのプロファイルとも一致しない」に見える。次の取得で上書きされる。
        """
        with self._lock:
            entry = self._snapshot.get(key)
            if entry is None:
                return
            merged = dict(entry)
            merged.update(fields)
            self._snapshot[key] = merged

    # ---- ワーカー ----
    def _run(self) -> None:
        delay = RECONNECT_BASE_DELAY
        next_poll = 0.0
        while not self._stop.is_set():
            if not self.connected:
                try:
                    conn = ServerConnection(self.url)
                    conn.connect()
                    self._conn = conn
                    self.connected = True
                    delay = RECONNECT_BASE_DELAY
                    self._log("info", f"connected to {self.url}")
                    self._after_connect(conn)
                    next_poll = 0.0
                except Exception as exc:                # noqa: BLE001
                    self._drop(exc, quiet=True)
                    self._stop.wait(delay)
                    delay = min(RECONNECT_MAX_DELAY, delay * 2)
                    continue

            timeout = max(0.0, next_poll - time.monotonic())
            try:
                job = self._jobs.get(timeout=timeout) if timeout > 0 else None
            except queue.Empty:
                job = None
            if job is None and self._stop.is_set():
                break
            if job is not None:
                self._run_job(job)
                continue
            next_poll = time.monotonic() + POLL_INTERVAL_S
            try:
                self._poll(self._conn)
            except Exception as exc:                    # noqa: BLE001
                self._drop(exc)
        if self._conn is not None:
            self._conn.close()

    def _run_job(self, job: _Job) -> None:
        try:
            job.result = job.fn(self._conn)
        except Exception as exc:                        # noqa: BLE001
            job.error = exc
            if isinstance(exc, (websocket.WebSocketException, OSError)):
                self._drop(exc)
        finally:
            self.busy = ""
            job.done.set()

    def _drop(self, exc, quiet: bool = False) -> None:
        was = self.connected
        self.connected = False
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        with self._lock:
            self._snapshot = {}
        self.local_ip = None
        if was and not quiet:
            self._log("warn", f"disconnected: {exc!r}")
        if self.on_update:
            self.on_update({})

    def _log(self, level: str, text: str) -> None:
        if self.on_log:
            self.on_log(level, text)

    def _after_connect(self, conn) -> None:
        try:
            self.local_ip = self.request_server_info(conn)
            self.paused = bool(self.request_pause_state(conn))
        except Exception:                               # noqa: BLE001  分からなくても動作に支障はない
            pass

    def _poll(self, conn) -> None:
        snapshot = self.poll_snapshot(conn)
        if snapshot:
            with self._lock:
                self._snapshot = snapshot
            if self.on_update:
                self.on_update(snapshot)

    # ---- プロトコル操作(すべてワーカースレッドから呼ぶ) ----
    @staticmethod
    def poll_snapshot(conn, timeout: float = 3.0) -> dict:
        """`PollDataFeed` を1回送り、安定キー -> トラッカーの現在値 を返す(§5.3)。"""
        tracker_mask = TrackerDataMaskT()
        tracker_mask.info = True
        tracker_mask.status = True        # 要求しないと常に 0(NONE)が返り、全トラッカーが未接続に見える
        device_mask = DeviceDataMaskT()
        device_mask.deviceData = True
        device_mask.trackerData = tracker_mask
        config = DataFeedConfigT()
        config.dataMask = device_mask
        poll = PollDataFeedT()
        poll.config = config

        header = DataFeedMessageHeaderT()
        header.messageType = DataFeedMessage.PollDataFeed
        header.message = poll
        conn.drain()
        conn.send_binary(pack_bundle(data_feed_msgs=[header]))

        deadline = time.time() + timeout
        while time.time() < deadline:
            bundle = conn.recv_bundle(deadline - time.time())
            if bundle is None:
                break
            for msg in (bundle.dataFeedMsgs or []):
                if msg.messageType == DataFeedMessage.DataFeedUpdate:
                    return _snapshot_from_update(msg.message)
        return {}

    @staticmethod
    def send_assigns(conn, assigns: list) -> int:
        """割り当てを1つの `MessageBundle` にまとめて送る。

        サーバーは重複する部位を自動で解除してから割り当てるので、順序を気にしなくてよい(behaviour.md §4)。
        """
        headers = []
        for item in assigns:
            req = AssignTrackerRequestT()
            device_id = DeviceIdT()
            device_id.id = item["device_id"]
            tracker_id = TrackerIdT()
            tracker_id.deviceId = device_id
            tracker_id.trackerNum = item["tracker_num"]
            req.trackerId = tracker_id
            req.bodyPosition = BODY_PART_VALUE.get(item["body_part"], BodyPart.NONE)
            quat = item.get("quat")
            if quat is not None:
                q = QuatT()
                q.x, q.y, q.z, q.w = float(quat["x"]), float(quat["y"]), float(quat["z"]), float(quat["w"])
                req.mountingOrientation = q
            # ここに入れた文字列はサーバーの `tracker.customName` になる。読み取った自動生成名を
            # 送り返すと、利用者が設定した覚えのない名前が永続的に書き込まれる(README.md §2)。
            req.displayName = item.get("custom_name") or ""
            req.allowDriftCompensation = bool(item.get("drift"))
            headers.append(rpc_header(RpcMessage.AssignTrackerRequest, req))
        if headers:
            conn.send_binary(pack_bundle(rpc_msgs=headers))
        return len(headers)

    @staticmethod
    def reset(conn, reset_type: str, body_parts: list, delay_s: float, timeout: float) -> dict:
        """リセットを送り、`ResetResponse` の STARTED → FINISHED を待つ(§5.7)。

        送信が例外を出さないことは「サーバーに届いて処理された」証拠にならない(README.md §2)。
        """
        value = RESET_TYPE_VALUE[reset_type]
        req = ResetRequestT()
        req.resetType = value
        req.bodyParts = [BODY_PART_VALUE[name] for name in body_parts if name in BODY_PART_VALUE]
        if delay_s > 0:
            req.delay = float(delay_s)
        conn.drain()
        conn.send_binary(pack_bundle(rpc_msgs=[rpc_header(RpcMessage.ResetRequest, req)]))

        deadline = time.time() + delay_s + timeout
        started = False
        while time.time() < deadline:
            bundle = conn.recv_bundle(deadline - time.time())
            if bundle is None:
                break
            for msg in (bundle.rpcMsgs or []):
                if msg.messageType != RpcMessage.ResetResponse or msg.message.resetType != value:
                    continue
                if msg.message.status == ResetStatus.STARTED:
                    started = True
                elif msg.message.status == ResetStatus.FINISHED:
                    return {"ok": True, "started": True}
        return {"ok": False, "started": started}

    @staticmethod
    def clear_mounting(conn) -> None:
        conn.send_binary(pack_bundle(rpc_msgs=[
            rpc_header(RpcMessage.ClearMountingResetRequest, ClearMountingResetRequestT())]))

    @staticmethod
    def clear_drift(conn) -> None:
        conn.send_binary(pack_bundle(rpc_msgs=[
            rpc_header(RpcMessage.ClearDriftCompensationRequest, ClearDriftCompensationRequestT())]))

    @staticmethod
    def set_pause(conn, paused: bool) -> None:
        req = SetPauseTrackingRequestT()
        req.pauseTracking = bool(paused)
        conn.send_binary(pack_bundle(rpc_msgs=[rpc_header(RpcMessage.SetPauseTrackingRequest, req)]))

    @staticmethod
    def request_pause_state(conn, timeout: float = 2.0):
        conn.drain()
        conn.send_binary(pack_bundle(rpc_msgs=[
            rpc_header(RpcMessage.TrackingPauseStateRequest, TrackingPauseStateRequestT())]))
        deadline = time.time() + timeout
        while time.time() < deadline:
            bundle = conn.recv_bundle(deadline - time.time())
            if bundle is None:
                break
            for msg in (bundle.rpcMsgs or []):
                if msg.messageType == RpcMessage.TrackingPauseStateResponse:
                    return bool(msg.message.trackingPaused)
        return None

    @staticmethod
    def request_server_info(conn, timeout: float = 2.0):
        """サーバーのローカルIP。バージョンはプロトコルに無いので取れない。"""
        conn.drain()
        conn.send_binary(pack_bundle(rpc_msgs=[
            rpc_header(RpcMessage.ServerInfosRequest, ServerInfosRequestT())]))
        deadline = time.time() + timeout
        while time.time() < deadline:
            bundle = conn.recv_bundle(deadline - time.time())
            if bundle is None:
                break
            for msg in (bundle.rpcMsgs or []):
                if msg.messageType == RpcMessage.ServerInfosResponse:
                    return _s(msg.message.localIp)
        return None


def _snapshot_from_update(update) -> dict:
    """`DataFeedUpdate` → 安定キー(`<hardware_identifier>#<tracker_num>`)の辞書。

    `TrackerId.deviceId` はサーバー起動ごとの連番で、保存には使えない(README.md §2)。
    送信には「今の」deviceId が要るので、取得のたびに作り直して持つ。
    """
    snapshot = {}
    for device in (update.devices or []):
        if device.hardwareInfo is not None and device.hardwareInfo.hardwareIdentifier:
            mac = _s(device.hardwareInfo.hardwareIdentifier)
        elif device.customName:
            mac = _s(device.customName)
        else:
            mac = f"device-id-{device.id.id if device.id else '?'}"
        device_id = device.id.id if device.id else None
        battery = None                   # 電池残量はデバイス単位(0〜100 の推定値)
        if device.hardwareStatus is not None and device.hardwareStatus.batteryPctEstimate is not None:
            battery = round(float(device.hardwareStatus.batteryPctEstimate) / 100.0, 3)

        for tracker in (device.trackers or []):
            if tracker.trackerId is None:
                continue
            info = tracker.info
            mounting = None
            if info is not None and info.mountingOrientation is not None:
                q = info.mountingOrientation
                mounting = {"x": q.x, "y": q.y, "z": q.z, "w": q.w}
            snapshot[f"{mac}#{tracker.trackerId.trackerNum}"] = {
                "device_id": device_id,
                "tracker_num": tracker.trackerId.trackerNum,
                "body_part": BODY_PART_NAME.get(info.bodyPart if info is not None else 0, "NONE"),
                "mounting_orientation": mounting,
                # 読み取りの display_name は自動生成名。書き込み用の custom_name とは別物
                "display_name": _s(info.displayName) if info is not None else None,
                "custom_name": _s(info.customName) if info is not None else None,
                "allow_drift_compensation": bool(info.allowDriftCompensation) if info is not None else False,
                # 物理トラッカーだけが is_imu=True。HMD・コントローラー・計算トラッカーは False
                "is_imu": bool(info.isImu) if info is not None else False,
                "battery": battery,
                "status": TRACKER_STATUS_NAME.get(tracker.status, "NONE"),
            }
    return snapshot
