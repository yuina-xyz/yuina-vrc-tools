"""SlimeVR操作の判定部分(プロセスを起動しない)。"""

import struct
import sys

import pytest

from plugin_loader import PLUGINS, _load


# ---- SlimeVR操作: 取り付け向きの合成と分解 ----
def _slimevr(module: str):
    path = str(PLUGINS / "slimevr_control")
    if path not in sys.path:                               # profile_logic が mount_math を import する
        sys.path.insert(0, path)
    return _load("slimevr_control", module)


def test_slimevr_mount_presets():
    m = _slimevr("mount_math")
    # 公式GUI と同じ向き付け(後ろ=0°, 前=180°, 左=90°, 右=-90°)
    assert abs(m.to_quat({"preset": "BACK"})["w"] - 1.0) < 1e-6
    assert abs(m.to_quat({"preset": "FRONT"})["y"] - 1.0) < 1e-6
    assert abs(m.to_quat({"preset": "LEFT"})["y"] - 0.7071) < 1e-3
    assert abs(m.to_quat({"preset": "RIGHT"})["y"] + 0.7071) < 1e-3

    for preset in m.PRESET_ORDER:                          # 8方向すべて往復できる
        back = m.from_quat(m.to_quat({"preset": preset}))
        assert back["preset"] == preset and abs(back["offset_deg"]["yaw"]) < 1e-3

    three = {"preset": "FRONT_LEFT", "offset_deg": {"yaw": -6.0, "pitch": 12.0, "roll": -4.0}}
    back = m.from_quat(m.to_quat(three))                    # 合成順 ヨー→ピッチ→ロール
    assert back["preset"] == "FRONT_LEFT"
    assert all(abs(back["offset_deg"][k] - three["offset_deg"][k]) < 1e-3 for k in ("yaw", "pitch", "roll"))

    # 公式GUIで設定された任意の向きは、最も近いプリセット + ±22.5° 以内の残差になる
    for yaw in range(-180, 181, 7):
        residual = m.from_quat(m.to_quat({"preset": "BACK", "offset_deg": {"yaw": yaw}}))["offset_deg"]["yaw"]
        assert abs(residual) <= 22.5 + 1e-6

    assert m.nudge({"preset": "BACK", "offset_deg": {"yaw": 175.0}}, "yaw", 10.0)["offset_deg"]["yaw"] == -175.0


# ---- SlimeVR操作: プロファイルは差分ではなく組み合わせ全体 ----
def test_slimevr_profile_is_complete_replacement():
    L = _slimevr("profile_logic")
    snapshot = {}
    for i, part in enumerate(["LEFT_FOOT", "RIGHT_FOOT", "WAIST"]):
        snapshot[f"AA{i}#0"] = {"device_id": 1, "tracker_num": 0, "body_part": part,
                                "mounting_orientation": None, "display_name": f"Tracker AA{i}",
                                "custom_name": "", "allow_drift_compensation": False, "is_imu": True}
    snapshot["HMD#0"] = dict(snapshot["AA0#0"], body_part="HEAD", is_imu=False)

    slots = L.slots_from_snapshot(snapshot)
    assert set(slots) == {"AA0#0", "AA1#0", "AA2#0"}       # HMD・コントローラーは対象外

    small = {"slots": {k: slots[k] for k in ("AA0#0", "AA1#0")}}
    assigns, missing, cleared = L.plan_apply(small, snapshot)
    # プロファイルに載っていない AA2 も NONE へ戻す(差分更新だと外れ残る)
    assert {a["key"]: a["body_part"] for a in assigns}["AA2#0"] == "NONE"
    assert cleared == [("AA2#0", "WAIST")] and missing == []
    assert all(a["custom_name"] == "" for a in assigns)     # 自動生成名は送り返さない

    with_missing = {"slots": dict(slots, **{"ZZ#0": L.clean_slot({"body_part": "CHEST"})})}
    assert L.plan_apply(with_missing, snapshot)[1] == ["ZZ#0"]            # 未接続はスキップ

    assert L.compare({"slots": slots}, snapshot) == "exact"
    moved = {k: dict(v) for k, v in snapshot.items()}
    moved["AA0#0"]["body_part"] = "CHEST"
    assert L.compare({"slots": slots}, moved) == "partial"
    assert L.verify(assigns, snapshot) == ["AA2#0"]         # 送ったのに NONE になっていない


# ---- SlimeVR操作: OSC からの操作の暴発対策 ----
def test_slimevr_osc_rules():
    L = _slimevr("profile_logic")
    e = L.RuleEngine(L.DEFAULT_CONFIG, now=0.0)
    assert len(e.topics()) == 6
    assert e.feed("SlimeVR/ResetYaw", True, now=0.5) == []                # 起動直後は無視(値は覚える)
    assert e.feed("SlimeVR/ResetYaw", True, now=2.0) == []                # 初期値のままでは実行しない
    e.feed("SlimeVR/ResetYaw", False, now=2.05)
    assert e.feed("SlimeVR/ResetYaw", True, now=2.1)[0]["op"] == "reset"  # 立ち上がりで実行
    assert e.feed("SlimeVR/ResetYaw", True, now=2.5) == []                # 押しっぱなしでは繰り返さない
    e.feed("SlimeVR/ResetYaw", False, now=2.8)
    assert e.feed("SlimeVR/ResetYaw", True, now=3.0) == []                # クールダウン中
    e.feed("SlimeVR/ResetYaw", False, now=4.0)
    assert len(e.feed("SlimeVR/ResetYaw", True, now=5.0)) == 1

    assert e.feed("SlimeVR/Profile", 2, now=10.0)[0]["args"]["number"] == 2
    assert e.feed("SlimeVR/Profile", 0, now=20.0) == []                   # 0 は「何もしない」に予約
    assert e.feed("SlimeVR/Profile", 99, now=30.0) == []

    off = L.RuleEngine({"osc": dict(L.DEFAULT_CONFIG["osc"], enabled=False)}, now=0.0)
    assert off.topics() == [] and off.feed("SlimeVR/ResetYaw", True, now=10.0) == []


# ---- SlimeVR操作: OSC の番号はプロファイルの並び順 ----
def test_slimevr_profile_number_follows_order():
    L = _slimevr("profile_logic")
    store = L.clean_profiles({"profiles": [{"number": 7, "name": "a", "slots": {}},
                                           {"name": "b", "slots": {}}]})
    assert all("number" not in p for p in store["profiles"])   # 保存された番号は持ち越さない
    assert L.find_profile(store, number=1)[0]["name"] == "a"   # 1番目 = 番号1
    assert L.find_profile(store, number=2) == (store["profiles"][1], 1)
    assert L.find_profile(store, number=3)[0] is None          # 無い番号
    assert L.find_profile(store, name="b")[1] == 1
    assert L.profile_number(0) == 1 and L.profile_number(L.MAX_PROFILE_NUMBER) is None


# ---- SlimeVR操作: サーバーが送ってくる壊れたフレームを直せる ----
def test_slimevr_repairs_null_device_entry():
    """`DataFeedUpdate.devices` に null が混ざったフレームでも、実在のトラッカーを読めること。

    SlimeVR Server はトラッカーを1つも持たないデバイスに対してオフセット 0 をベクタへ詰める。
    直さずに `MessageBundleT` へ渡すと `struct.error` で落ちる(仕様書 §5.1)。
    """
    pytest.importorskip("flatbuffers")                     # プラグインの環境にだけ入っている
    pytest.importorskip("websocket")
    sys.path.insert(0, str(PLUGINS / "slimevr_control" / "vendor"))
    S = _slimevr("solarxr_client")
    import flatbuffers
    from solarxr_protocol import (DataFeedMessage, DataFeedMessageHeaderAddMessage,
                                  DataFeedMessageHeaderAddMessageType, DataFeedMessageHeaderEnd,
                                  DataFeedMessageHeaderStart, DataFeedUpdateAddDevices,
                                  DataFeedUpdateEnd, DataFeedUpdateStart,
                                  DataFeedUpdateStartDevicesVector, DeviceDataT, DeviceIdT,
                                  HardwareInfoT, MessageBundleAddDataFeedMsgs, MessageBundleEnd,
                                  MessageBundleStart, MessageBundleStartDataFeedMsgsVector,
                                  TrackerDataT, TrackerIdT, TrackerInfoT, TrackerStatus)

    tracker = TrackerDataT()
    tracker.trackerId = TrackerIdT()
    tracker.trackerId.trackerNum = 0
    tracker.info = TrackerInfoT()
    tracker.info.isImu = True
    tracker.info.bodyPart = S.BODY_PART_VALUE["RIGHT_LOWER_LEG"]
    tracker.status = TrackerStatus.OK
    device = DeviceDataT()
    device.id = DeviceIdT()
    device.id.id = 7
    device.hardwareInfo = HardwareInfoT()
    device.hardwareInfo.hardwareIdentifier = "ABF8BE106120"
    device.trackers = [tracker]

    builder = flatbuffers.Builder(1024)
    device_off = device.Pack(builder)
    DataFeedUpdateStartDevicesVector(builder, 2)
    builder.PrependUOffsetTRelative(0)                     # サーバーが入れてしまう null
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
    broken = bytearray(builder.Output())

    with pytest.raises(struct.error):                      # 直さないと落ちる
        S.MessageBundleT.InitFromPackedBuf(bytearray(broken), 0)

    assert S.repair_bundle(broken) == 1
    bundle = S.MessageBundleT.InitFromPackedBuf(broken, 0)
    snap = S._snapshot_from_update(bundle.dataFeedMsgs[0].message)
    assert list(snap) == ["ABF8BE106120#0"] and snap["ABF8BE106120#0"]["device_id"] == 7

    sane = bytearray(S.pack_bundle(data_feed_msgs=[]))     # 正常なフレームは1バイトも変えない
    before = bytes(sane)
    assert S.repair_bundle(sane) == 0 and bytes(sane) == before
