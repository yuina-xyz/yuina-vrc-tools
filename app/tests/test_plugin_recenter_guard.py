"""正面リセット補償の判定部分(プロセスを起動しない)。"""

import math

from plugin_loader import _load


# ---- 正面リセット補償 ----
def _yaw_pose(deg, x=0.0, y=0.0, z=0.0):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return [[c, 0.0, s, x], [0.0, 1.0, 0.0, y], [-s, 0.0, c, z]]


def test_recenter_guard_pose_math():
    g = _load("recenter_guard", "guard_logic")
    a, b = _yaw_pose(30, 1.0, 0.2, -0.5), _yaw_pose(-50, 0.3, 0.0, 0.4)
    ident = g.mul(a, g.inverse(a))
    assert all(abs(ident[i][j] - (1.0 if i == j else 0.0)) < 1e-9 for i in range(3) for j in range(4))
    d = g.diff(a, b)
    assert abs(d.yaw_deg - -80) < 1e-6 and abs(d.angle_deg - 80) < 1e-6 and abs(d.dy - -0.2) < 1e-9
    assert abs(g.diff(_yaw_pose(170), _yaw_pose(-170)).yaw_deg - 20) < 1e-6          # ±180° をまたいでも近い向き
    assert not g.diff(a, a).significant()


def test_recenter_guard_restores_after_reset():
    g = _load("recenter_guard", "guard_logic")
    written = []
    ok = {"value": True}
    guard = g.Guard(lambda s: written.append(s) or ok["value"])
    before = g.Sample(0, _yaw_pose(0), _yaw_pose(0, y=-1.2))
    sample = lambda t, p=before: g.Sample(t, p.standing, p.seated)                    # noqa: E731
    for t in (0.0, 0.5, 1.0):
        assert guard.tick(t, sample(t)) == []
    assert not guard.can_undo

    moved = g.Sample(0, _yaw_pose(60, 0.5), _yaw_pose(60, 0.5, -1.2))
    guard.reset_signalled(1.01)
    assert guard.tick(1.05, sample(1.05, moved)) == []                                # 反映を待つ
    ev = guard.tick(1.12, sample(1.12, moved))
    assert [e.name for e in ev] == ["recenter_restored"] and abs(ev[0].diff.yaw_deg - 60) < 1e-6
    assert written[-1].standing == before.standing and guard.detected == 1 and guard.restored == 1
    assert guard.can_undo and guard.last.name == "recenter_restored"

    # 自分の書き戻しでも合図が来る。ずれが無ければ反響として数えない
    guard.reset_signalled(1.15)
    assert guard.tick(1.3, sample(1.3)) == [] and guard.detected == 1
    # 書き戻した後に差が残っていたら知らせる
    assert [e.name for e in guard.tick(1.5, sample(1.5, moved))] == ["restore_mismatched"]

    # 反響の時間を過ぎた「ずれのない」リセットは記録する
    for t in (5.0, 5.5):                                   # 1.5 の「ずれた」値が3秒の履歴から外れるまで待つ
        guard.tick(t, sample(t))
    guard.reset_signalled(6.0)
    assert [e.name for e in guard.tick(6.2, sample(6.2))] == ["recenter_unchanged"] and guard.detected == 2

    # 合図の無い変化(OVR Advanced Settings の移動など)は受け入れる
    n = len(written)
    for t in (7.0, 7.5, 8.0):
        assert guard.tick(t, sample(t, moved)) == []
    assert len(written) == n


def test_recenter_guard_manual_and_failure():
    g = _load("recenter_guard", "guard_logic")
    ok = {"value": True}
    guard = g.Guard(lambda s: ok["value"], auto_restore=False)
    a = g.Sample(0, _yaw_pose(0), _yaw_pose(0))
    b = g.Sample(0, _yaw_pose(90), _yaw_pose(90))
    guard.tick(0.0, g.Sample(0.0, a.standing, a.seated))
    guard.reset_signalled(0.5)
    assert [e.name for e in guard.tick(0.7, g.Sample(0.7, b.standing, b.seated))] == ["recenter_kept"]
    assert guard.restored == 0 and guard.can_undo
    assert guard.undo(1.0).name == "recenter_undone" and guard.last_undone and guard.restored == 1

    guard = g.Guard(lambda s: ok["value"])
    ok["value"] = False
    guard.tick(0.0, g.Sample(0.0, a.standing, a.seated))
    guard.reset_signalled(0.5)
    assert [e.name for e in guard.tick(0.7, g.Sample(0.7, b.standing, b.seated))] == ["recenter_restore_failed"]
    assert guard.undo(1.0).name == "recenter_undo_failed"
    assert g.Guard(lambda s: True).undo(0) is None                                     # 取り消せるものが無い
