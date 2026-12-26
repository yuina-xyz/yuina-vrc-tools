"""OSCモニタの判定部分(プロセスを起動しない)。"""

from plugin_loader import FakeClock, _load


# ---- OSCモニタ: 回/秒・回/分は区切りごとに確定する ----
def test_osc_monitor_windows():
    book_mod = _load("osc_monitor", "book")
    clock = FakeClock(1000.0)
    book = book_mod.Book(clock)
    for _ in range(3):
        book.add("/a", b"/a\0\0,i\0\0\0\0\0\1", "x")
    clock.now = 1001.2
    rows, _ = book.snapshot("", set(), 1.0)
    assert rows[0]["per_sec"] == 3 and rows[0]["per_min"] is None      # 最初の1分が終わるまでは未確定
    clock.now = 1002.5
    assert book.snapshot("", set(), 1.0)[0][0]["per_sec"] == 0          # 直前の1秒には届いていない
    clock.now = 1030.0
    book.add("/a", b"/a\0\0,i\0\0\0\0\0\1", "x")
    clock.now = 1061.0
    rows, _ = book.snapshot("", {"/a"}, 1.0)
    assert rows[0]["per_min"] == 4 and rows[0]["fav"]
    clock.now = 1125.0                                                   # 3分目: 2分目には届いていない
    assert book.snapshot("", set(), 1.0)[0][0]["per_min"] == 0
