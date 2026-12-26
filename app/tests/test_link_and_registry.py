import threading
import time
from multiprocessing import Pipe
from pathlib import Path

from core import linkmap
from core.applog import AppLog
from core.link import Counters, LinkDispatcher, SubscriberQueue
from core.manifest import load
from core.registry import Registry


class BlockedConn:
    """send_bytes が止まったままの相手。"""

    def __init__(self):
        self.release = threading.Event()
        self.sent = []

    def send_bytes(self, b):
        self.release.wait()
        self.sent.append(b)


def test_drop_oldest_when_queue_is_full():
    conn = BlockedConn()
    c = Counters()
    q = SubscriberQueue("slow", conn, c, depth=4)
    for i in range(10):
        q.put(bytes([i]))
    time.sleep(0.05)
    # 1件は送信スレッドが取り出して送信中。残りのキューは最新の4件だけ
    assert c.recv == 10
    assert c.dropped >= 5
    assert list(q.q)[-1] == bytes([9])
    conn.release.set()
    q.close()


def envelope(topic, payload=b"\0\0\0\0"):
    t = topic.encode()
    return bytes([len(t)]) + t + payload


def test_dispatcher_routes_excludes_self_and_reserved():
    log = AppLog(None)
    d = LinkDispatcher(log)
    pub_core, pub_plugin = Pipe()
    sub_core, sub_plugin = Pipe()
    d.attach("pub", pub_core)
    d.attach("sub", sub_core)
    d.set_routes({"sub": ["axis.out.pedal.*"], "pub": ["axis.out.pedal.*"]},
                 {"pub": ["axis.out.pedal.accelerator"]})
    pub_plugin.send_bytes(envelope("axis.out.pedal.accelerator"))
    pub_plugin.send_bytes(envelope("system.out.fake"))
    pub_plugin.send_bytes(envelope("axis.out.pedal.clutch"))
    assert sub_plugin.poll(2)
    raw = sub_plugin.recv_bytes()
    assert raw[0] == 3 and raw[1:4] == b"pub"
    assert sub_plugin.poll(2)
    assert b"axis.out.pedal.clutch" in sub_plugin.recv_bytes()
    assert not pub_plugin.poll(0.3)                         # 自己配送しない
    time.sleep(0.1)
    assert d.counters["pub"].sent == 3
    assert d.counters["sub"].recv == 2                      # system. は破棄
    texts = [e["text"] for e in log.ring]
    assert any("link.reserved_topic" in t for t in texts)
    assert any("link.undeclared_topic" in t for t in texts)
    d.close()


def _write_plugin(root: Path, pid: str, links: str) -> Path:
    d = root / pid
    d.mkdir(parents=True)
    (d / "plugin.toml").write_text(f"""
[plugin]
id = "{pid}"
name = "{pid}"
version = "1.0.0"
[process]
args = ["main.py"]
{links}
""", encoding="utf-8")
    return d


def test_registry_peers_and_runtime_scope(tmp_path):
    pedal = load(_write_plugin(tmp_path, "pedal", """
[links]
[[links.publish]]
topic = "axis.out.pedal.accelerator"
kind = "axis"
label = "Accelerator"
expect_peer = "warn"
"""))
    mixer = load(_write_plugin(tmp_path, "mixer", """
[links]
discovery = true
[[links.subscribe]]
topic = "axis.out.*"
kind = "axis"
dynamic = true
"""))
    r = Registry()
    r.set_manifests({"pedal": pedal, "mixer": mixer})
    r.set_running("pedal", True)
    port = pedal.ports[0]
    assert r.peers("pedal", port)[0] == "idle"
    assert [n.id for n in r.notices("pedal", str)] == ["link.peer_stopped_publish"]
    r.set_running("mixer", True)
    assert r.peers("pedal", port)[0] == "connected"
    assert r.notices("pedal", str) == []
    rejected = r.set_runtime("mixer", [], [{"topic": "axis.out.pedal.brake"}, {"topic": "button.out.x.y"}])
    assert rejected == ["button.out.x.y"]
    assert r.subscriptions()["mixer"] == ["axis.out.pedal.brake"]   # 動的な宣言は runtime で絞られる
    assert r.peers("pedal", port)[0] == "missing"                   # 稼働中の相手が絞り込んで外れた
    assert r.catalog("pedal", lambda b, i: b, str)[0]["topic"] == "axis.out.pedal.brake"


def test_linkmap_groups_dynamic_ports(tmp_path):
    bridge = load(_write_plugin(tmp_path, "bridge", """
[links]
[[links.publish]]
topic = "osc.out.vrc/*"
kind = "osc"
dynamic = true
[[links.subscribe]]
topic = "osc.in.vrc"
kind = "osc"
"""))
    monitor = load(_write_plugin(tmp_path, "monitor", """
[links]
[[links.subscribe]]
topic = "osc.out.vrc/*"
kind = "osc"
"""))
    r = Registry()
    r.set_manifests({"bridge": bridge, "monitor": monitor})
    r.set_running("monitor", True)

    def rows(pid):
        return [(p, *r.peers(pid, p)[:1], [(x.pid, x.count, x.running) for x in r.peers(pid, p)[1]])
                for p in r.effective_ports(pid)]

    stopped = linkmap.build(bridge.ports, rows("bridge"), "bridge" in r.runtime)
    assert [(x.port.topic, x.group, x.count) for x in stopped] == [("osc.out.vrc/*", True, None), ("osc.in.vrc", False, None)]
    assert stopped[0].state == "connected"

    r.set_running("bridge", True)
    r.set_runtime("bridge", [{"topic": f"osc.out.vrc/avatar/parameters/P{i}", "kind": "osc"} for i in range(3)], [])
    few = linkmap.build(bridge.ports, rows("bridge"), True)
    assert few[0].count == 3 and len(few[0].children) == 3
    assert [(p.pid, p.count) for p in few[0].peers] == [("monitor", 3)]

    many = [{"topic": f"osc.out.vrc/avatar/parameters/P{i}", "kind": "osc"} for i in range(linkmap.EXPAND_MAX + 1)]
    r.set_runtime("bridge", many, [])
    folded = linkmap.build(bridge.ports, rows("bridge"), True)
    assert len(folded) == 2 and folded[0].count == linkmap.EXPAND_MAX + 1 and folded[0].children == []


def test_manifest_errors(tmp_path):
    bad = tmp_path / "Bad"
    bad.mkdir()
    (bad / "plugin.toml").write_text('[plugin]\nid="Bad"\nname="x"\nversion="1"\n[process]\nargs=[]\n', encoding="utf-8")
    assert load(bad).error.id == "plugin.id_invalid"
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "plugin.toml").write_text("[plugin", encoding="utf-8")
    assert load(broken).error.id == "plugin.manifest_invalid"
    api = _write_plugin(tmp_path, "future", "")
    text = (api / "plugin.toml").read_text(encoding="utf-8").replace('version = "1.0.0"', 'version = "1.0.0"\napi_version = 2')
    (api / "plugin.toml").write_text(text, encoding="utf-8")
    assert load(api).error.id == "plugin.api_version_unsupported"


def test_slimevr_sees_osc_bridge_before_parameters_arrive():
    """OSCブリッジは受信したアドレスだけを ports で報告する。SlimeVR操作はパラメータの相手数ではなく、
    ブリッジの固定トピック state.out.vrc.osc の link_status でブリッジの有無を判断する。"""
    plugins = Path(__file__).resolve().parent.parent / "plugins"
    r = Registry()
    r.set_manifests({pid: load(plugins / pid) for pid in ("osc_bridge", "slimevr_control")})
    for pid in ("osc_bridge", "slimevr_control"):
        r.set_running(pid, True)
    r.set_runtime("slimevr_control", [], [{"topic": "osc.out.vrc/avatar/parameters/SlimeVR/Profile", "kind": "osc"}])
    # VRChat からは別のパラメータしか届いていない
    r.set_runtime("osc_bridge", [{"topic": "osc.out.vrc/avatar/parameters/VelocityX", "kind": "osc"}], [])
    status = r.link_status("slimevr_control")["subscribe"]
    assert status["osc.out.vrc/avatar/parameters/SlimeVR/Profile"]["peers"] == 0
    assert status["state.out.vrc.osc"]["state"] == "connected"

    r.set_running("osc_bridge", False)
    assert r.link_status("slimevr_control")["subscribe"]["state.out.vrc.osc"]["state"] == "idle"


def test_linkmap_is_reused_until_the_registry_changes(tmp_path):
    """毎秒10回渡す連携マップは、構成が変わったときだけ作り直す(core/process.py の _current_linkmap)。"""
    from core.process import ProcessManager
    pub = load(_write_plugin(tmp_path, "pub", '[links]\n[[links.publish]]\ntopic = "axis.out.pedal.brake"\nkind = "axis"\n'))
    sub = load(_write_plugin(tmp_path, "sub", '[links]\n[[links.subscribe]]\ntopic = "axis.out.pedal.*"\nkind = "axis"\n'))
    pm = ProcessManager.__new__(ProcessManager)          # スレッドを動かさず、組み立てだけを見る
    pm.registry, pm._linkmap, pm._linkmap_rev = Registry(), {}, -1
    pm.registry.set_manifests({"pub": pub, "sub": sub})
    pm.registry.set_running("pub", True)
    first = pm._current_linkmap()
    assert first["pub"]["rows"][0][1] == "idle"
    assert pm._current_linkmap() is first
    pm.registry.set_running("sub", True)
    assert pm._current_linkmap()["pub"]["rows"][0][1] == "connected"
