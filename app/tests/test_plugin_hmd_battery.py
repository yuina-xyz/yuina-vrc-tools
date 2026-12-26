"""HMDバッテリーの判定部分(プロセスを起動しない)。"""

from plugin_loader import _load


# ---- HMDバッテリー ----
def test_hmd_battery_drop_detection():
    b = _load("hmd_battery", "battery_logic")
    d = b.DropDetector(step_pct=5, window_min=10, rise_pct=2, thresholds=(20, 10))
    kinds = lambda events: [e["kind"] for e in events]                                # noqa: E731
    assert d.update(83, 0) == []
    assert d.update(79.5, 60) == []                        # 80 を初めて下回った: 起点にするだけ
    assert d.update(80.2, 90) == []                        # 1% 未満の揺れは充電とみなさない
    assert d.update(79.9, 120) == []                       # 同じ区切りをまた下回っても数えない
    ev = d.update(74.8, 60 + 7 * 60)                       # 7分で次の区切り
    assert kinds(ev) == ["drop"] and ev[0]["boundary"] == 75 and ev[0]["minutes"] == 7.0
    assert d.update(69, 60 + 7 * 60 + 11 * 60) == []       # 11分かかった: ゆっくりなので通知しない
    assert kinds(d.update(64, 60 + 7 * 60 + 11 * 60 + 5 * 60)) == ["drop"]    # 起点は直前の区切り
    assert kinds(d.update(59.5, 60 + 23 * 60 + 4 * 60)) == ["drop"]           # 知らせた後も同じ基準で続ける

    assert kinds(d.update(67, 2000)) == ["charging"]       # 最低値から 2% 以上増えた: 数え直す
    assert d.update(64.9, 2100) == []                      # 充電後に初めて下回った区切りは起点
    assert kinds(d.update(59.9, 2200)) == ["drop"]

    d = b.DropDetector(thresholds=(20, 10))
    assert kinds(d.update(21, 0)) == []
    ev = d.update(19.5, 1000)
    assert kinds(ev) == ["threshold"] and ev[0]["threshold"] == 20
    assert d.update(19, 1010) == []                        # しきい値は1回だけ
    assert d.update(8, 5000)[-1]["threshold"] == 10
    d.update(25, 6000)                                     # 充電で上回ったしきい値はまた通知できる
    assert d.update(19, 9000)[-1]["threshold"] == 20

    d = b.DropDetector(thresholds=(20, 10))
    assert d.update(8, 0) == [{"kind": "threshold", "pct": 8, "threshold": 10}]   # 起動時に既に下回っていたら低い方だけ
    assert d.pending_thresholds() == []

    d = b.DropDetector(drop_enabled=False, thresholds=())                          # 速さの通知を使わない
    d.update(81, 0)
    d.update(79, 60)
    assert d.update(74, 120) == [] and d.next_boundary() == 70                    # 目盛りは数え続ける

    assert b.DropDetector().thresholds == (30, 20, 10)                            # 既定の通知ライン


def test_hmd_battery_no_value_warning():
    b = _load("hmd_battery", "battery_logic")
    w = b.NoValueWatch(60)
    assert not w.warn(1000)                                # SteamVR を待っている間は警告にしない
    w.start(0)
    w.update(False, 30)
    assert not w.warn(30)                                  # 接続直後は取れないことがある
    w.update(False, 60)
    assert w.warn(60)
    w.update(True, 70)
    assert not w.warn(70)
    w.update(False, 80)
    assert not w.warn(129) and w.warn(130)                 # 最後に取れた時刻から数える
    w.stop()
    assert not w.warn(500)
