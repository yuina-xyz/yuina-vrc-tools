"""ミキサーの判定部分(プロセスを起動しない)。"""

from plugin_loader import _load, axis, no_catalog


# ---- デジタルミキサー ----
def test_digital_hysteresis_and_policies():
    logic = _load("mixer", "digital_logic")
    cfg = logic.normalize_channel({"id": "c", "target": "button.in.key.e", "policy": "or",
                                   "sources": [{"topic": "axis.out.wheel.trigger_right", "point": 0.7, "hysteresis": 0.1},
                                               {"topic": "button.out.wheel.paddle_right"}]})
    ch = logic.Channel(cfg, no_catalog)
    ch.on_value(0, axis(0.74), 1)
    assert ch.compute(1) is False                          # on_at = 0.75 を超えるまでは OFF
    ch.on_value(0, axis(0.76), 2)
    assert ch.compute(2) is True
    ch.on_value(0, axis(0.66), 3)
    assert ch.compute(3) is True                           # off_at = 0.65 を下回るまでは直前の状態を保つ
    ch.on_value(0, axis(0.64), 4)
    assert ch.compute(4) is False
    ch.on_value(1, b"\x01", 5)
    assert ch.compute(5) is True
    ch.set_peers({"button.out.wheel.paddle_right": 0})     # 送り元が停止したら即座に OFF 扱い
    assert ch.compute(6) is False

    assert logic.thresholds(0.99, 0.2, 0.0, 1.0) == (0.9, 1.0, 0.8)      # 動作点は [lo+h/2, hi-h/2] へ収める

    cfg["policy"] = "and"
    ch = logic.Channel(cfg, no_catalog)
    ch.on_value(0, axis(0.9), 1)
    assert ch.compute(1) is False                          # もう片方がまだ届いていない
    ch.on_value(1, b"\x01", 1)
    assert ch.compute(1) is True


def test_digital_debounce():
    logic = _load("mixer", "digital_logic")
    cfg = logic.normalize_channel({"id": "c", "target": "button.in.key.e",
                                   "sources": [{"topic": "button.out.wheel.paddle_right", "debounce_ms": 100}]})
    assert logic.normalize_channel({"sources": [{"topic": "x"}]})["sources"][0]["debounce_ms"] == 30
    assert logic.normalize_channel({"sources": [{"topic": "x", "debounce_ms": 9999}]})["sources"][0]["debounce_ms"] == 500
    ch = logic.Channel(cfg, no_catalog)
    ch.on_value(0, b"\x00", 1.0)
    ch.on_value(0, b"\x01", 1.0)
    assert ch.compute(1.0) is True                         # 最初の変化はすぐに移す
    ch.on_value(0, b"\x00", 1.02)
    ch.on_value(0, b"\x01", 1.04)
    assert ch.compute(1.04) is True                        # 無効時間の中の揺れは無視する
    ch.on_value(0, b"\x00", 1.05)
    assert ch.tick(1.05) is True and ch.compute(1.05) is True      # 変化が明け待ちになっている
    assert ch.tick(1.101) is False and ch.compute(1.101) is False  # 明けた時点で入力が違えば追従する
    ch.on_value(0, b"\x01", 1.15)
    assert ch.compute(1.15) is False                       # 追従した変化からまた無効時間を数える
    assert ch.tick(1.21) is False and ch.compute(1.21) is True

    cfg["sources"][0]["debounce_ms"] = 0
    ch = logic.Channel(cfg, no_catalog)
    for i, v in enumerate((b"\x00", b"\x01", b"\x00", b"\x01")):
        ch.on_value(0, v, 1 + i * 0.001)
        assert ch.compute(1 + i * 0.001) is (v == b"\x01")  # 0 なら働かない


def test_digital_passes_connect_signal():
    logic = _load("mixer", "digital_logic")
    cfg = logic.normalize_channel({"id": "c", "target": "button.in.xinput.connect",
                                   "sources": [{"topic": "button.out.vrc_pedal.run"}]})
    ch = logic.Channel(cfg, no_catalog)
    ch.on_value(0, b"\x01", 1)
    assert logic.encode(ch.compute(1)) == b"\x01"


# ---- アナログミキサー ----
def test_analog_normalize_invert_and_priority():
    logic = _load("mixer", "analog_logic")

    def catalog(topic, direction):
        return {"axis.in.xinput.left_stick_x": {"range": [-1.0, 1.0]}}.get(topic, {})

    cfg = logic.normalize_channel({"id": "s", "target": "axis.in.xinput.left_stick_x", "sources": [
        {"topic": "axis.out.pedal.accelerator", "deadzone": 0},
    ]})
    ch = logic.Channel(cfg, catalog)
    assert ch.neutral() == 0.0
    ch.on_value(0, axis(0.0), 1)
    assert ch.compute(1) == -1.0                           # [0,1] -> [-1,1] へ線形に揃える
    cfg["sources"][0].update(normalize=False, invert=True)
    ch = logic.Channel(cfg, catalog)
    ch.on_value(0, axis(0.5), 1)
    assert ch.compute(1) == -0.5                           # そのまま渡して反転(元アプリのスティック反転と同じ)

    cfg = logic.normalize_channel({"id": "a", "target": "axis.in.xinput.right_trigger", "policy": "priority", "sources": [
        {"topic": "axis.out.pedal.accelerator", "deadzone": 0.02},
        {"topic": "button.out.wheel.paddle_left", "on_value": 1.0, "off_value": 0.0},
    ]})
    ch = logic.Channel(cfg, no_catalog)
    ch.on_value(0, axis(0.01), 1)                          # デッドゾーン内 = 操作されていない
    ch.on_value(1, b"\x01", 1)
    assert ch.compute(1) == 1.0 and ch.adopted == 1        # 下位へ落ちる
    ch.on_value(0, axis(0.6), 2)
    assert abs(ch.compute(2) - 0.6) < 1e-6 and ch.adopted == 0
    ch.set_peers({"axis.out.pedal.accelerator": 0})
    assert ch.compute(3) == 1.0


def test_analog_button_ramp():
    logic = _load("mixer", "analog_logic")
    cfg = logic.normalize_channel({"id": "r", "target": "axis.in.xinput.right_trigger", "sources": [
        {"topic": "button.out.wheel.paddle_left", "ramp_up_ms": 1000, "ramp_down_ms": 0, "deadzone": 0},
    ]})
    ch = logic.Channel(cfg, no_catalog)
    ch.on_value(0, b"\x00", 0.0)
    ch.tick(0.0)
    ch.on_value(0, b"\x01", 0.0)
    assert ch.tick(0.5)
    assert abs(ch.compute(0.5) - 0.5) < 1e-6
    ch.on_value(0, b"\x00", 0.6)
    assert ch.compute(0.6) == 0.0                          # 立ち下がり 0ms は即座
