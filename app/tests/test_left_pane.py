from core.localization import Msg
from core.state import StateStore
from core.ui.model import AppModel, shown_in_left_pane, sticky_in_left_pane


def snap(state="running", activity=None, badge=None):
    return {"state": state, "activity": activity, "badge": badge}


def test_running_listed_tools_are_shown():
    """通常表示に出るのは、稼働中(起動中を含む)で「一覧に表示」が入っているツールだけ(§6.1)。"""
    assert shown_in_left_pane(snap("running"), hidden=False, show_all=False)
    assert shown_in_left_pane(snap("starting"), hidden=False, show_all=False)
    assert not shown_in_left_pane(snap("idle"), hidden=False, show_all=False)


def test_hidden_or_stopped_tools_are_shown_only_with_strong_notices():
    assert not shown_in_left_pane(snap("running"), hidden=True, show_all=False)
    assert not shown_in_left_pane(snap("idle"), hidden=True, show_all=False)
    assert shown_in_left_pane(snap("error"), hidden=True, show_all=False)
    assert shown_in_left_pane(snap(activity={"label": "", "stale": False}), hidden=True, show_all=False)
    assert shown_in_left_pane(snap("error", activity={"label": "", "stale": True}), True, False)
    assert shown_in_left_pane(snap(badge={"kind": "message", "count": 1, "label": ""}), hidden=True, show_all=False)


def test_show_all_ignores_the_state_and_the_hidden_setting():
    assert shown_in_left_pane(snap("idle"), hidden=True, show_all=True)
    assert shown_in_left_pane(snap("idle"), hidden=False, show_all=True)


class _Model:
    """Qt を起動せずに AppModel の判定だけを使う。"""
    notice_msgs = AppModel.notice_msgs
    activity_text = AppModel.activity_text
    badge_text = AppModel.badge_text
    row_notices = AppModel.row_notices
    display_state = AppModel.display_state

    def tr(self, msg, **_kw):
        return msg.raw if isinstance(msg, Msg) and not msg.id else getattr(msg, "id", msg)


def plugin(**kw):
    p = {"state": "running", "error": None, "plugin_warn": None, "dropping": 0, "notices": [], "activity": None,
         "badge": None, "plugin_notices": []}
    p.update(kw)
    return p


def test_notices_are_ordered_by_severity():
    m = _Model()
    p = plugin(plugin_warn="COM port missing", activity={"label": "Live", "stale": False},
               badge={"kind": "message", "count": 2, "label": "2 unread"},
               plugin_notices=[{"text": "done", "level": "success"}, {"text": "hi", "level": "info"},
                               {"text": "boom", "level": "error"}, {"text": "low", "level": "warn"},
                               {"text": "plain", "level": "normal"}])
    got = [(m.tr(msg), tone) for msg, tone in m.row_notices(p)]
    assert got == [("boom", "error"), ("COM port missing", "warn"), ("low", "warn"), ("Live", "live"),
                   ("2 unread", "badge"), ("hi", "info"), ("done", "success"), ("plain", "")]


def test_warn_or_error_notices_turn_the_mark_yellow():
    m = _Model()
    assert m.display_state(plugin(plugin_notices=[{"text": "x", "level": "info"}])) == "ok"
    assert m.display_state(plugin(plugin_notices=[{"text": "x", "level": "warn"}])) == "warn"
    assert m.display_state(plugin(plugin_notices=[{"text": "x", "level": "error"}])) == "warn"


def test_notice_rotate_setting_is_validated(tmp_path):
    f = tmp_path / "state.json"
    f.write_text('{"schema_version": 1, "window": {"notice_rotate_sec": 7}}', encoding="utf-8")
    s = StateStore(f)
    s.load()
    assert s.window["notice_rotate_sec"] == 3
    f.write_text('{"schema_version": 1, "window": {"notice_rotate_sec": 0}}', encoding="utf-8")
    s.load()
    assert s.window["notice_rotate_sec"] == 0


def test_activity_blink_setting_is_validated(tmp_path):
    f = tmp_path / "state.json"
    f.write_text('{"schema_version": 2, "window": {}}', encoding="utf-8")
    s = StateStore(f)
    s.load()
    assert s.window["activity_blink_ms"] == 1600                   # 既存の state.json にキーが無ければ既定値
    for raw, expected in (("300", 1600), ("true", 1600), ("0", 0), ("3200", 3200), ("1200", 1600)):
        f.write_text('{"schema_version": 2, "window": {"activity_blink_ms": %s}}' % raw, encoding="utf-8")
        s.load()
        assert s.window["activity_blink_ms"] == expected


def test_activity_blink_v1_keeps_the_chosen_speed(tmp_path):
    f = tmp_path / "state.json"
    s = StateStore(f)
    for old, new in ((1200, 3200), (800, 1600), (500, 800), (0, 0)):
        f.write_text('{"schema_version": 1, "window": {"activity_blink_ms": %d}}' % old, encoding="utf-8")
        s.load()
        assert s.data["schema_version"] == 2
        assert s.window["activity_blink_ms"] == new


def test_media_keeps_hidden_tools_visible_and_sticky():
    media = [{"kind": "mic", "muted": True, "label": ""}]
    assert shown_in_left_pane(dict(snap("running"), media=media), hidden=True, show_all=False)
    assert not shown_in_left_pane(dict(snap("running"), media=[]), hidden=True, show_all=False)
    assert sticky_in_left_pane(dict(snap("running"), media=media))
    assert sticky_in_left_pane(snap("error", activity={"label": "", "stale": True}))
    assert not sticky_in_left_pane(dict(snap("running", badge={"kind": "message", "count": 1, "label": ""}), media=[]))


class _OrderModel:
    """Qt を起動せずに並べ替えと「本体での扱い」の判定だけを使う。"""
    is_listed = AppModel.is_listed
    order = AppModel.order
    move = AppModel.move
    tool_settings = AppModel.tool_settings

    class _Signal:
        def emit(self):
            pass
    changed = _Signal()

    def __init__(self, state, ids):
        self.state, self.ids, self.scroll_to = state, ids, None

    def plugins(self):
        return {pid: {} for pid in self.ids}


def _order_model(tmp_path, ids, hidden=()):
    state = StateStore(tmp_path / "state.json")
    for pid in ids:
        state.register_plugin(pid, autostart_default=False)
        state.tool(pid)["hidden"] = pid in hidden
    return _OrderModel(state, ids)


def test_move_swaps_with_the_next_tool_including_hidden_ones(tmp_path):
    """隠したツールを飛ばさず、1段ずつ入れ替える(11_ui_left_pane/list.md §1)。"""
    m = _order_model(tmp_path, ["a", "hidden", "b"], hidden=["hidden"])
    assert m.move("b", -1)                              # 隠した hidden と入れ替わる
    assert m.order() == ["a", "b", "hidden"]
    assert m.scroll_to == "b"                           # 左ペインは移動先が見える位置までスクロールする
    assert m.move("b", -1)
    assert m.order() == ["b", "a", "hidden"]


def test_move_stops_at_the_ends(tmp_path):
    m = _order_model(tmp_path, ["a", "b"])
    assert not m.move("a", -1)
    assert not m.move("b", 1)
    assert m.order() == ["a", "b"]


def test_hidden_tools_can_be_moved_too(tmp_path):
    """「一覧に表示」が OFF でも順番を変えられる(../plugin/09_webview_ui/views.md §1.2)。"""
    m = _order_model(tmp_path, ["a", "b"], hidden=["a"])
    assert m.move("a", 1)
    assert m.order() == ["b", "a"]


def test_tool_settings_carry_no_order(tmp_path):
    """並べ替えは本体側だけで行うので、順番はプラグインへ渡さない(plugin/09_webview_ui/views.md §1.2)。"""
    m = _order_model(tmp_path, ["a", "hidden", "b"], hidden=["hidden"])
    got = m.tool_settings()
    assert got["a"] == {"listed": True, "autostart": False}
    assert got["hidden"] == {"listed": False, "autostart": False}
    assert got["b"] == {"listed": True, "autostart": False}
