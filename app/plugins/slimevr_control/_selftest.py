"""実サーバー無しで確かめられる部分の自己テスト。

`python _selftest.py` で実行する。コードを変えたら、まずこれを通してから実サーバーで確かめる
(doc_v2/standard_plugins/slimevr_control/README.md §3)。
"""

from __future__ import annotations

import json
import queue
import struct
import sys

import mount_math as M
import profile_logic as L

FAILED = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("  ok   " if ok else "  FAIL ") + name + (("  " + detail) if detail and not ok else ""))
    if not ok:
        FAILED.append(name)


def near(a: float, b: float, tol: float = 1e-3) -> bool:
    return abs(a - b) <= tol


# ---------------------------------------------------------------------------
print("向きの合成と分解(§5.5)")

for preset in M.PRESET_YAW:
    quat = M.to_quat({"preset": preset, "offset_deg": M.ZERO_OFFSET})
    back = M.from_quat(quat)
    check(f"{preset} を往復できる", back["preset"] == preset and near(back["offset_deg"]["yaw"], 0.0),
          json.dumps(back))

# 公式GUIの向き付け: 後ろ=0°, 前=180°, 左=90°, 右=-90°
check("後ろ向きは w=1", near(M.to_quat({"preset": "BACK"})["w"], 1.0))
check("前向きは y=1", near(M.to_quat({"preset": "FRONT"})["y"], 1.0))
check("左向きは y=+0.707", near(M.to_quat({"preset": "LEFT"})["y"], 0.7071))
check("右向きは y=-0.707", near(M.to_quat({"preset": "RIGHT"})["y"], -0.7071))

# 試作ツールが実機から保存した値(右すね: y=-0.707) が RIGHT として読めること
real = {"x": 0.0, "y": -0.7070000171661377, "z": 0.0, "w": 0.7070000171661377}
check("実機の値が RIGHT に分解される", M.from_quat(real)["preset"] == "RIGHT", json.dumps(M.from_quat(real)))

mount = {"preset": "RIGHT", "offset_deg": {"yaw": 7.5, "pitch": 0.0, "roll": 0.0}}
back = M.from_quat(M.to_quat(mount))
check("ヨーの残差が保たれる", back["preset"] == "RIGHT" and near(back["offset_deg"]["yaw"], 7.5), json.dumps(back))

mount3 = {"preset": "FRONT_LEFT", "offset_deg": {"yaw": -6.0, "pitch": 12.0, "roll": -4.0}}
back3 = M.from_quat(M.to_quat(mount3))
check("3軸でも往復できる",
      back3["preset"] == "FRONT_LEFT" and near(back3["offset_deg"]["yaw"], -6.0)
      and near(back3["offset_deg"]["pitch"], 12.0) and near(back3["offset_deg"]["roll"], -4.0),
      json.dumps(back3))

check("残差は必ず ±22.5° 以内", all(
    abs(M.from_quat(M.to_quat({"preset": "BACK", "offset_deg": {"yaw": y, "pitch": 0, "roll": 0}}))["offset_deg"]["yaw"]) <= 22.5 + 1e-6
    for y in range(-180, 181, 7)))

check("正規化は 180 を超えない", near(M.norm180(190.0), -170.0) and near(M.norm180(-190.0), 170.0))
check("連打で一周しても壊れない",
      near(M.nudge({"preset": "BACK", "offset_deg": {"yaw": 175.0}}, "yaw", 10.0)["offset_deg"]["yaw"], -175.0))

check("未知のプリセットは BACK になる", M.clean_mount({"preset": "NOPE"})["preset"] == "BACK")
check("軸が欠けていても3軸で埋まる", M.clean_mount({"offset_deg": {"yaw": 5}})["offset_deg"]["roll"] == 0.0)


# ---------------------------------------------------------------------------
print("プロファイルの適用(§5.4)")

def tracker(key, body_part, *, imu=True, mount=None, name=""):
    return {key: {"device_id": 1, "tracker_num": int(key[-1]), "body_part": body_part,
                  "mounting_orientation": M.to_quat(mount or M.DEFAULT_MOUNT),
                  "display_name": "Tracker " + key, "custom_name": name,
                  "allow_drift_compensation": False, "is_imu": imu, "status": "OK", "battery": 0.8}}

snapshot = {}
for i, part in enumerate(["LEFT_FOOT", "RIGHT_FOOT", "WAIST"]):
    snapshot.update(tracker(f"AA{i}#{i}", part))
snapshot.update(tracker("HMD#9", "HEAD", imu=False))

slots = L.slots_from_snapshot(snapshot)
check("HMD は保存対象に入らない", "HMD#9" not in slots and len(slots) == 3)

# 3個のプロファイルを保存した後、2個だけのプロファイルを適用する
small = {"name": "2個", "slots": {k: v for k, v in list(slots.items())[:2]}}
assigns, missing, cleared = L.plan_apply(small, snapshot)
keys = {a["key"]: a["body_part"] for a in assigns}
check("載っていないトラッカーも NONE にする(完全置換)",
      keys.get("AA2#2") == "NONE" and len(cleared) == 1 and not missing, json.dumps(keys))

# 未接続のトラッカーはスキップされる
withmissing = {"name": "4個", "slots": dict(slots, **{"ZZ9#9": L.clean_slot({"body_part": "CHEST"})})}
assigns2, missing2, _ = L.plan_apply(withmissing, snapshot)
check("未接続はスキップして数える", missing2 == ["ZZ9#9"] and len(assigns2) == 3)

# 自動生成名を送り返さない(README.md §2)
named = {"name": "名前", "slots": {"AA0#0": L.clean_slot(
    {"body_part": "LEFT_FOOT", "custom_name": "", "auto_name": "Tracker AA0#0"})}}
assigns3, _, _ = L.plan_apply(named, snapshot)
check("カスタム名が空なら空文字を送る", assigns3[0]["custom_name"] == "")

check("一致の判定: 保存直後は exact", L.compare({"slots": slots}, snapshot) == "exact")
moved = json.loads(json.dumps(snapshot))
moved["AA0#0"]["body_part"] = "CHEST"
check("一致の判定: 1つ動かすと partial", L.compare({"slots": slots}, moved) == "partial")
check("一致の判定: 空のプロファイルは none", L.compare({"slots": {}}, snapshot) == "none")

after = json.loads(json.dumps(snapshot))
after["AA2#2"]["body_part"] = "WAIST"                       # NONE にしたはずが戻っていない
check("再検証で反映漏れを見つける", L.verify(assigns, after) == ["AA2#2"], json.dumps(L.verify(assigns, after)))

applied = json.loads(json.dumps(snapshot))                  # 送ったとおりになったサーバーの状態
for want in assigns:
    applied[want["key"]]["body_part"] = want["body_part"]
check("再検証: 反映されていれば空", L.verify(assigns, applied) == [], json.dumps(L.verify(assigns, applied)))


# ---------------------------------------------------------------------------
print("OSC からの操作(§5.8)")

config = L.DEFAULT_CONFIG
engine = L.RuleEngine(config, now=0.0)
check("既定で購読するのは6件", len(engine.topics()) == 6, json.dumps(engine.topics()))
check("トピックは osc.out.vrc/avatar/parameters/ で始まる",
      all(x.startswith("osc.out.vrc/avatar/parameters/") for x in engine.topics()))

check("起動直後は無視する(値は覚える)", engine.feed("SlimeVR/ResetYaw", True, now=0.5) == [])
check("起動時に届いた 1 のままでは実行しない", engine.feed("SlimeVR/ResetYaw", True, now=2.0) == [])
engine.feed("SlimeVR/ResetYaw", False, now=2.05)
out = engine.feed("SlimeVR/ResetYaw", True, now=2.1)
check("立ち上がりで実行する", len(out) == 1 and out[0]["op"] == "reset" and out[0]["args"]["type"] == "yaw",
      json.dumps(out))
check("押しっぱなしでは再実行しない", engine.feed("SlimeVR/ResetYaw", True, now=2.5) == [])
engine.feed("SlimeVR/ResetYaw", False, now=2.8)
check("クールダウン中は無視する", engine.feed("SlimeVR/ResetYaw", True, now=3.0) == [])   # 前回から 0.9秒
engine.feed("SlimeVR/ResetYaw", False, now=4.0)
check("クールダウンを過ぎれば実行する", len(engine.feed("SlimeVR/ResetYaw", True, now=5.0)) == 1)

out = engine.feed("SlimeVR/Profile", 2, now=110.0)
check("Int はプロファイル番号になる",
      len(out) == 1 and out[0]["op"] == "apply_profile" and out[0]["args"]["number"] == 2, json.dumps(out))
check("0 は何もしない", engine.feed("SlimeVR/Profile", 0, now=120.0) == [])
check("範囲外の番号も何もしない", engine.feed("SlimeVR/Profile", 99, now=130.0) == [])
out = engine.feed("SlimeVR/Pause", True, now=140.0)
check("Pause は値のまま渡る", len(out) == 1 and out[0]["args"]["paused"] is True, json.dumps(out))

off = L.RuleEngine({"osc": dict(L.DEFAULT_CONFIG["osc"], enabled=False)}, now=0.0)
check("マスタースイッチを切ると購読も実行もしない",
      off.topics() == [] and off.feed("SlimeVR/ResetYaw", True, now=10.0) == [])

float_rule = {"osc": {"enabled": True, "cooldown_s": 0.0, "startup_ignore_s": 0.0, "rules": [
    {"param": "SlimeVR/ResetYaw", "type": "float", "trigger": "rise", "op": "reset",
     "args": {"type": "yaw", "target": "all"}}]}}
fe = L.RuleEngine(float_rule, now=0.0)
check("Float は 0.5 以上を 1 とみなす",
      fe.feed("SlimeVR/ResetYaw", 0.4, now=1.0) == [] and len(fe.feed("SlimeVR/ResetYaw", 0.7, now=2.0)) == 1)


# ---------------------------------------------------------------------------
print("設定とプロファイルの検証(§6)")

cfg = L.validate_config({"server_url": "http://example.com", "axis_mode": "full3",
                         "reset_response_timeout_s": 999, "osc": {"cooldown_s": -5},
                         "adjust": {"dial_step_deg": 1}})     # 廃止した設定
check("おかしな接続先は既定へ戻す", cfg["server_url"] == "ws://127.0.0.1:21110")
check("廃止した axis_mode は捨てる", "axis_mode" not in cfg)
check("廃止した試験の設定は捨てる",
      "trial" not in L.validate_config({"trial": {"ui": "A", "log": True}}))
check("範囲外は丸める", cfg["reset_response_timeout_s"] == 60.0 and cfg["osc"]["cooldown_s"] == 0.0)
check("廃止したダイヤルの分割は捨てる", "adjust" not in cfg)
check("既定値をそのまま通すと変わらない",
      L.validate_config(L.DEFAULT_CONFIG) == L.validate_config(L.validate_config(L.DEFAULT_CONFIG)))

store = L.clean_profiles({"profiles": [
    {"number": 7, "name": "a", "slots": {}},          # 保存されていた番号は捨てる(並び順が番号)
    {"name": "b", "slots": {}},
    {"name": "c", "slots": {}},
    "ごみ"]})
check("番号は持たない", all("number" not in p for p in store["profiles"]))
check("辞書でない要素は捨てる", len(store["profiles"]) == 3)
check("名前で探せる", L.find_profile(store, name="b")[1] == 1)
check("番号は並び順", L.find_profile(store, number=1)[0]["name"] == "a"
      and L.find_profile(store, number=3)[0]["name"] == "c")
check("無い番号は見つからない", L.find_profile(store, number=4)[0] is None
      and L.find_profile(store, number=0)[0] is None)
check("9番目から先は OSC から呼べない", L.profile_number(7) == 8 and L.profile_number(8) is None)

check("リセットの定型対象", L.RESET_TARGETS["feet"] == ["LEFT_FOOT", "RIGHT_FOOT"]
      and "LEFT_FOOT" in L.RESET_TARGETS["lower"] and "CHEST" in L.RESET_TARGETS["upper"])


# ---------------------------------------------------------------------------
print("SolarXR のエンコード/デコード")
try:
    import solarxr_client as S
    from solarxr_protocol import (DataFeedMessage, DataFeedMessageHeaderT, DataFeedUpdateT, DeviceDataT,
                                  DeviceIdT, HardwareInfoT, HardwareStatusT, QuatT, TrackerDataT,
                                  TrackerIdT, TrackerInfoT, TrackerStatus)

    reset = S.ResetRequestT()
    reset.resetType = S.ResetType.Mounting
    reset.bodyParts = [S.BODY_PART_VALUE["LEFT_FOOT"], S.BODY_PART_VALUE["RIGHT_FOOT"]]
    reset.delay = 3.0
    bundle = S.MessageBundleT.InitFromPackedBuf(
        bytearray(S.pack_bundle(rpc_msgs=[S.rpc_header(S.RpcMessage.ResetRequest, reset)])), 0)
    msg = bundle.rpcMsgs[0]
    check("ResetRequest を往復できる",
          msg.messageType == S.RpcMessage.ResetRequest and msg.message.resetType == S.ResetType.Mounting
          and list(msg.message.bodyParts) == [10, 11] and near(msg.message.delay, 3.0))
    check("部位名と値の対応がある",
          S.BODY_PART_VALUE["LEFT_FOOT"] == 10 and S.BODY_PART_NAME[11] == "RIGHT_FOOT")
    check("リセット種別が3つ", set(S.RESET_TYPE_VALUE) == {"yaw", "full", "mounting"})

    # AssignTrackerRequest: 書き込み用の display_name にカスタム名が入ること
    sent = S.pack_bundle(rpc_msgs=[])
    check("空の bundle も作れる", isinstance(sent, bytes))

    # サーバーからの DataFeedUpdate を組み立てて、デコーダの読み方を確かめる
    info = TrackerInfoT()
    info.bodyPart = S.BODY_PART_VALUE["RIGHT_LOWER_LEG"]
    info.isImu = True
    info.displayName = "Tracker 06120"
    info.customName = "右すね"
    info.allowDriftCompensation = True
    quat = QuatT()
    quat.x, quat.y, quat.z, quat.w = 0.0, -0.707, 0.0, 0.707
    info.mountingOrientation = quat
    tracker_id = TrackerIdT()
    tracker_id.trackerNum = 0
    tracker_data = TrackerDataT()
    tracker_data.trackerId = tracker_id
    tracker_data.info = info
    tracker_data.status = TrackerStatus.OK

    hardware = HardwareInfoT()
    hardware.hardwareIdentifier = "ABF8BE106120"
    status = HardwareStatusT()
    status.batteryPctEstimate = 82
    device = DeviceDataT()
    device.id = DeviceIdT()
    device.id.id = 7
    device.hardwareInfo = hardware
    device.hardwareStatus = status
    device.trackers = [tracker_data]

    update = DataFeedUpdateT()
    update.devices = [device]
    header = DataFeedMessageHeaderT()
    header.messageType = DataFeedMessage.DataFeedUpdate
    header.message = update
    decoded = S.MessageBundleT.InitFromPackedBuf(
        bytearray(S.pack_bundle(data_feed_msgs=[header])), 0)
    snap = S._snapshot_from_update(decoded.dataFeedMsgs[0].message)

    entry = snap.get("ABF8BE106120#0")
    check("安定キーは hardware_identifier#tracker_num", entry is not None, json.dumps(list(snap)))
    if entry:
        check("送信に使う device_id を持つ", entry["device_id"] == 7)
        check("部位を読める", entry["body_part"] == "RIGHT_LOWER_LEG")
        check("自動生成名とカスタム名を別々に持つ",
              entry["display_name"] == "Tracker 06120" and entry["custom_name"] == "右すね")
        check("物理トラッカーだと分かる", entry["is_imu"] is True)
        check("電池残量を 0〜1 で持つ", near(entry["battery"], 0.82))
        check("接続状態を読める", entry["status"] == "OK")
        check("向きがプリセットへ分解できる", M.from_quat(entry["mounting_orientation"])["preset"] == "RIGHT")

    # PollDataFeed は接続状態(status)も要求すること。要求しないと常に NONE が返る
    class FakeConn:
        def __init__(self):
            self.sent = []

        def drain(self):
            pass

        def send_binary(self, data):
            self.sent.append(data)

        def recv_bundle(self, _timeout):
            return None

    fake = FakeConn()
    S.SolarXR.poll_snapshot(fake, timeout=0.01)
    poll = S.MessageBundleT.InitFromPackedBuf(bytearray(fake.sent[0]), 0).dataFeedMsgs[0].message
    mask = poll.config.dataMask.trackerData
    check("PollDataFeed が info と status を要求する", mask.info and mask.status)

    # ---- 壊れたフレームの修復(§5.1) ----
    # サーバーが `devices` ベクタへ 0 を詰めたフレームを手で組み立てる。
    # `PrependUOffsetTRelative(0)` が書く値はサーバーの `addOffset(0)` と同じで、
    # バッファ終端を指すオフセットになる。
    def pack_update_with_null_device(builder_size=1024):
        import flatbuffers
        from solarxr_protocol import (DataFeedMessageHeaderAddMessage,
                                      DataFeedMessageHeaderAddMessageType,
                                      DataFeedMessageHeaderEnd, DataFeedMessageHeaderStart,
                                      DataFeedUpdateAddDevices, DataFeedUpdateEnd,
                                      DataFeedUpdateStart, DataFeedUpdateStartDevicesVector,
                                      MessageBundleAddDataFeedMsgs, MessageBundleEnd,
                                      MessageBundleStart, MessageBundleStartDataFeedMsgsVector)
        builder = flatbuffers.Builder(builder_size)
        device_off = device.Pack(builder)
        DataFeedUpdateStartDevicesVector(builder, 2)
        builder.PrependUOffsetTRelative(0)          # ← サーバーが入れてしまう null
        builder.PrependUOffsetTRelative(device_off)
        devices_off = builder.EndVector()
        DataFeedUpdateStart(builder)
        DataFeedUpdateAddDevices(builder, devices_off)
        update_off = DataFeedUpdateEnd(builder)
        DataFeedMessageHeaderStart(builder)
        DataFeedMessageHeaderAddMessageType(builder, DataFeedMessage.DataFeedUpdate)
        DataFeedMessageHeaderAddMessage(builder, update_off)
        header_off = DataFeedMessageHeaderEnd(builder)
        MessageBundleStartDataFeedMsgsVector(builder, 1)
        builder.PrependUOffsetTRelative(header_off)
        msgs_off = builder.EndVector()
        MessageBundleStart(builder)
        MessageBundleAddDataFeedMsgs(builder, msgs_off)
        builder.Finish(MessageBundleEnd(builder))
        return bytearray(builder.Output())

    broken = pack_update_with_null_device()
    try:
        S.MessageBundleT.InitFromPackedBuf(bytearray(broken), 0)
        check("null 要素をそのまま読むと落ちる", False, "例外が出なかった")
    except Exception as exc:                        # noqa: BLE001  struct.error など
        check("null 要素をそのまま読むと落ちる",
              isinstance(exc, struct.error), f"{type(exc).__name__}: {exc}")

    dropped = S.repair_bundle(broken)
    check("修復が null 要素を1つ取り除く", dropped == 1, f"dropped={dropped}")
    repaired = S.MessageBundleT.InitFromPackedBuf(broken, 0)
    repaired_snap = S._snapshot_from_update(repaired.dataFeedMsgs[0].message)
    check("修復後は実在のトラッカーが残る",
          list(repaired_snap) == ["ABF8BE106120#0"], json.dumps(list(repaired_snap)))

    # 正しいフレームは1バイトも書き換えない
    sane = bytearray(S.pack_bundle(data_feed_msgs=[header]))
    before = bytes(sane)
    check("正常なフレームはそのまま",
          S.repair_bundle(sane) == 0 and bytes(sane) == before)

    # 壊れたフレームが来ても、接続を落とさずに読めること
    conn = S.ServerConnection.__new__(S.ServerConnection)
    conn._ws = object()
    conn._failure = None
    conn._inbox = queue.Queue()
    conn._inbox.put(bytes(pack_update_with_null_device()))
    got = conn.recv_bundle(1.0)
    check("recv_bundle が壊れたフレームを直して返す",
          got is not None and list(S._snapshot_from_update(got.dataFeedMsgs[0].message)) == ["ABF8BE106120#0"])

    # 直しても読めないフレームは捨てて次を待つ(例外を上へ出さない)
    conn._inbox.put(bytes([0, 1, 2, 3]) + b"not a flatbuffer")
    check("読めないフレームは捨てる", conn.recv_bundle(0.2) is None)
except ImportError as exc:
    print(f"  skip  flatbuffers / websocket-client が入っていないため省略 ({exc})")


print()
if FAILED:
    print(f"{len(FAILED)} 件失敗: " + ", ".join(FAILED))
    sys.exit(1)
print("すべて通りました。")
