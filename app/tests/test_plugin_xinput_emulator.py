"""XInputエミュレータの判定部分(プロセスを起動しない)。"""

from plugin_loader import _load


# ---- XInputエミュレータ: 接続の保持 ----
def test_xinput_connection_hold():
    pad = _load("xinput_emulator", "pad_logic")
    h = pad.ConnectionHold("signal", 3)                    # 10秒未満は10秒へ引き上げる
    assert h.delay_s == 10
    assert not h.wanted(0)
    h.on_signal(True, 100)
    assert h.wanted(100)
    h.on_signal(False, 101)                                # 0 を受け取ってもすぐには切断しない
    assert h.wanted(109.9)
    assert h.remaining(105) == 5
    for s in range(110, 130):                              # 1秒ごとの 1 が届き続ければ切れない
        h.on_signal(True, s)
        assert h.wanted(s + 0.99)
    assert not h.wanted(129 + 10)
    assert pad.ConnectionHold("always").wanted(0)
