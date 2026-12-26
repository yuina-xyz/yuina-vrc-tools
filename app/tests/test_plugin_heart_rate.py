"""Bluetooth Heart Rateの判定部分(プロセスを起動しない)。"""

from plugin_loader import _load


# ---- Bluetooth Heart Rate ----
def test_heart_rate_backoff_watchdog_and_health():
    h = _load("heart_rate", "hr_logic")
    b = h.Backoff(2, 30)
    assert [b.next() for _ in range(7)] == [2, 4, 8, 16, 30, 30, 30]                 # 倍々に増やして上限で止める
    b.reset()
    assert b.next() == 2

    d = h.Device("A", "")
    assert d.silent_for(100) == 0                                                     # 未接続なら数えない
    d.on_connected(100)
    assert d.silent_for(160) == 60                                                    # 接続してから通知が無い
    d.on_measurement(None, False, 150, 60)                                            # 使えない値でも通知は届いている
    assert d.silent_for(160) == 10
    d.on_disconnected()
    assert d.silent_for(500) == 0

    health = h.Health(0)
    assert not health.warn(False, 59, 60)                                             # 起動直後は接続を待つ
    assert health.warn(False, 60, 60)
    assert not health.warn(True, 61, 60)
    health.restart(100)                                                               # デバイスを追加したら待ち直す
    assert not health.warn(False, 130, 60) and health.warn(False, 160, 60)


def test_heart_rate_parse_and_select():
    h = _load("heart_rate", "hr_logic")
    assert h.parse_measurement(bytes([0x00, 72])) == (72, None)
    assert h.parse_measurement(bytes([0x01, 0x2C, 0x01])) == (300, None)             # uint16
    assert h.parse_measurement(bytes([0x06, 80])) == (80, True)                      # 接触あり
    assert h.parse_measurement(bytes([0x04, 80])) == (80, False)
    assert h.clamp_bpm(300) == 255

    a, b = h.Device("A", "chest"), h.Device("B", "watch")
    sel = h.Selector(timeout_s=15, switch_delay_s=5)
    for d in (a, b):
        d.connected = True
    b.on_measurement(70, None, 0, 15)
    assert sel.choose([a, b], 0) is b                                                # 上位が値を出していなければ下位
    a.on_measurement(80, False, 1, 15)
    assert sel.choose([a, b], 1) is b                                                # 接触なしの値は使わない
    a.on_measurement(80, True, 2, 15)
    assert sel.choose([a, b], 3) is b                                                # 上位が戻っても5秒は待つ
    a.on_measurement(81, True, 7, 15)
    assert sel.choose([a, b], 7) is a
    a.on_measurement(0, True, 8, 15)                                                 # 0 は使わない(直前の値は期限まで有効)
    b.on_measurement(70, None, 20, 15)
    assert sel.choose([a, b], 23) is b                                               # a は途切れたので即座に切り替える
    b.on_disconnected()
    assert sel.choose([a, b], 24) is None


def test_heart_rate_signal_strength():
    h = _load("heart_rate", "hr_logic")
    d = h.Device("A", "")
    assert d.signal(0) is None                                                        # 広告をまだ受け取っていない
    d.on_advert(-62, 10)
    d.on_advert(None, 20)                                                             # RSSI の無い広告は前の値を残す
    assert d.signal(40) == -62
    assert d.signal(41) is None                                                       # 30秒届かなければ不明
    d.on_disconnected()
    d.on_advert(-80, 50)
    assert d.signal(50) == -80                                                        # 切断しても広告の値は使う
    assert [h.rssi_level(x) for x in (None, -40, -65, -66, -75, -76, -85, -86, -110)] == [0, 4, 4, 3, 3, 2, 2, 1, 1]
