"""OSC転送の判定部分(プロセスを起動しない)。"""

from plugin_loader import _load


# ---- OSC転送 ----
def test_osc_forward_validation():
    f = _load("osc_forward", "forward_logic")
    cfg = f.normalize({"inputs": [{"id": "a", "port": 9010}, {"id": "b", "port": 9010}, {"id": "c", "port": 9001},
                                  {"id": "d", "port": "x", "bind": "10.0.0.1"}],
                       "outputs": [{"id": "o1", "host": "127.0.0.1", "port": 9011},
                                   {"id": "o2", "host": "localhost", "port": 9010},
                                   {"id": "o3", "host": "192.168.1.5", "port": 9010},
                                   {"id": "o4", "host": "127.0.0.1", "port": 9012, "from_vrchat": False},
                                   {"id": "o5", "host": "bad host", "port": 9013}]})
    assert cfg["inputs"][3]["bind"] == "127.0.0.1"
    assert cfg["outputs"][0]["from_vrchat"] and cfg["outputs"][0]["to_vrchat"]        # 既定で両方を送る
    cfg["outputs"][3]["to_vrchat"] = False
    errors = f.validate(cfg, (9001, 9000))
    assert errors == {"b": "error.port_duplicate", "c": "error.bridge_port", "d": "error.port_range",
                      "o2": "error.loop", "o4": "error.no_source", "o5": "error.host"}
    assert [s["topic"] for s in f.subscriptions(cfg)] == ["osc.out.vrc/*", "osc.in.vrc"]
    for o in cfg["outputs"]:
        o["to_vrchat"] = False
    assert f.subscriptions(cfg) == [{"topic": "osc.out.vrc/*", "kind": "osc"}]
    for o in cfg["outputs"]:
        o["enabled"] = False
    assert f.subscriptions(cfg) == []
