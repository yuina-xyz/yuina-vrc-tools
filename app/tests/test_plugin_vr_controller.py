"""VRコントローラーの判定部分(プロセスを起動しない)。"""

import json

from plugin_loader import PLUGINS, _load


# ---- VRコントローラー ----
def test_vr_controller_decode():
    c = _load("vr_controller", "controller_logic")
    a = lambda n: c.action("right", n)                                                    # noqa: E731
    analog = {a("trigger"): (True, 0.6234, 0.0), a("grip"): (True, 1.2, 0.0), a("stick"): (True, 0.25, -1.5)}
    digital = {a("a"): (True, True), a("b"): (True, False), a("stick_click"): (False, True)}
    v = c.decode("right", analog, digital)
    assert v == {"trigger": 0.623, "grip": 1.0, "stick_x": 0.25, "stick_y": -1.0, "stick_click": 0, "a": 1, "b": 0}
    # 有効でないアクション・取れなかったアクション・NaN は中立
    v = c.decode("left", {c.action("left", "trigger"): (False, 0.9, 0.0), c.action("left", "stick"): (True, float("nan"), 0.5)}, {})
    assert v == {**c.neutral("left"), "stick_y": 0.5}
    assert set(c.neutral("left")) == set(v) and not any(c.neutral("left").values())

    assert c.topic("left", "trigger") == "axis.out.controller.left_trigger"
    assert c.topic("right", "a") == "button.out.controller.right_a"
    assert c.action("left", "stick") == "/actions/main/in/left_stick"


def test_vr_controller_action_manifest():
    c = _load("vr_controller", "controller_logic")
    folder = PLUGINS / "vr_controller" / "steamvr"
    manifest = json.loads((folder / "actions.json").read_text(encoding="utf-8"))
    declared = {x["name"]: x["type"] for x in manifest["actions"]}
    expected = {name: kind for h in c.HANDS for kind, names in c.actions(h).items() for name in names}
    assert declared == expected
    for loc in manifest["localization"]:                                                  # バインド画面の表示名
        assert set(expected) <= set(loc)
    for b in manifest["default_bindings"]:
        binding = json.loads((folder / b["binding_url"]).read_text(encoding="utf-8"))
        outputs = {i["output"] for src in binding["bindings"][c.ACTION_SET]["sources"] for i in src["inputs"].values()}
        assert outputs == set(expected)                                                   # 全アクションに既定の割り当てがある


def test_vr_controller_topics_match_manifest():
    import tomllib
    c = _load("vr_controller", "controller_logic")
    manifest = tomllib.loads((PLUGINS / "vr_controller" / "plugin.toml").read_text(encoding="utf-8"))
    declared = [p["topic"] for p in manifest["links"]["publish"]]
    assert declared == [*c.all_topics(), "state.out.controller.status"]


def test_vr_controller_sender_keepalive():
    c = _load("vr_controller", "controller_logic")
    s = c.Sender(keepalive_s=1.0)
    assert s.due("t", 0.5, 0.0)
    assert not s.due("t", 0.5, 0.5)                        # 変わらなければ送らない
    assert s.due("t", 0.6, 0.6)                            # 変わったら即座に送る
    assert not s.due("t", 0.6, 1.5)
    assert s.due("t", 0.6, 1.6)                            # 変わらなくても1秒ごとに送る
