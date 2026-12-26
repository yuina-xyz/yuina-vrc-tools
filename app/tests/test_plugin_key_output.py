"""キー出力の判定部分(プロセスを起動しない)。"""

from plugin_loader import _load


# ---- キー出力 ----
def test_key_output_modes():
    k = _load("key_output", "key_logic")
    valid = lambda key: key.split("+")[-1] in ("E", "Q", "A")                # noqa: E731
    slots = k.normalize_slots([{"key": "e", "mode": "pulse", "pulse_ms": 3, "repeat_ms": 200},
                               {"key": "CTRL+A"}, {"key": "E", "mode": "toggle"}, {"key": "?"}], valid)
    assert [s["slot"] for s in slots] == ["e", "ctrl_a", "e_2"]
    assert slots[0]["pulse_ms"] == 10 and slots[1]["mode"] == "follow"

    pulse = k.Slot(slots[0])
    pulse.on_level(True, 0.0)
    assert pulse.pressed(0.0, True) and pulse.pressed(0.005, True)
    assert not pulse.pressed(0.011, True)
    assert pulse.pressed(0.2, True)                                          # 1 のままなら repeat_ms ごとに押し直す
    pulse.on_level(False, 0.25)
    assert not pulse.pressed(0.5, True)
    pulse.on_level(True, 1.0)
    assert not pulse.pressed(1.0, False) and not pulse.pressed(1.01, True)   # 前面でなければその立ち上がりは捨てる

    follow = k.Slot(slots[1])
    follow.on_level(True, 0.0)
    assert follow.pressed(1.0, True) and not follow.pressed(1.0, False)      # 前面から外れたら離す
    assert follow.check_timeout(10.0) and not follow.pressed(10.0, True)     # 10秒更新が無ければ離す

    toggle = k.Slot(slots[2])
    toggle.on_level(True, 0.0)
    toggle.on_level(True, 0.5)
    assert toggle.pressed(0.5, True)
    toggle.on_level(False, 1.0)
    toggle.on_level(True, 1.5)
    assert not toggle.pressed(1.5, True)
