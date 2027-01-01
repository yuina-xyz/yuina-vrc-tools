"""起動の直前の確認(doc_v2/core/17_tool_guard.md)。"""
import json
import shutil
import sys
import time
from pathlib import Path

import pytest
from test_bundled import _plugin as make
from test_process import wait_for, write
from test_update_rules import feed_dict, tool

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import publish_feed  # noqa: E402

from core import bundled, paths  # noqa: E402
from core.applog import AppLog  # noqa: E402
from core.deps import PrepareError  # noqa: E402
from core.guard import ToolGuard, folder_hash  # noqa: E402
from core.localization import Localizer  # noqa: E402
from core.manifest import Manifest  # noqa: E402
from core.process import ProcessManager  # noqa: E402
from core.state import StateStore  # noqa: E402
from core.update_rules import read_feed  # noqa: E402


def feed(channel="stable", **kw):
    return read_feed({**feed_dict(**kw), "channel": channel}, channel)


def place(tmp_path, pid, version="0.1.0", body="print(1)"):
    folder = make(tmp_path / "src", pid, version, body)
    dst = tmp_path / "plugins" / pid
    dst.parent.mkdir(exist_ok=True)
    bundled.place(folder, dst, "feed")
    return Manifest(dir=dst, id=pid, version=version)


def refused(guard, m, ask=lambda *a: pytest.fail("asked")):
    with pytest.raises(PrepareError) as e:
        guard.check(m, ask)
    return e.value.msg.id


@pytest.fixture
def tampered(tmp_path):
    """更新情報に載っている heart_rate を、正しく入れたもの。"""
    m = place(tmp_path, "heart_rate")
    g = ToolGuard(tmp_path / "bundled")
    g.set_feed(feed(hashes={"heart_rate": {"0.1.0": [folder_hash(m.dir)], "0.2.0": ["a" * 64]}}))
    return g, m


def test_distributed_tool_starts_only_with_its_own_files(tampered):
    g, m = tampered
    g.check(m, None)
    (m.dir / "desktop.ini").write_text("x")
    (m.dir / "Thumbs.db").write_text("x")
    g.check(m, None)                                         # Windows が作るもの
    (m.dir / "extra.py").write_text("x")
    assert refused(g, m) == "plugin.tampered"
    (m.dir / "extra.py").unlink()
    g.check(m, None)
    (m.dir / "json.pyc").write_bytes(b"x")                   # 標準ライブラリより先に読み込まれる
    assert refused(g, m) == "plugin.tampered"


def test_record_made_again_does_not_hide_a_change(tampered):
    """中身を書き換えたうえで、本体の記録も作り直したもの。"""
    g, m = tampered
    (m.dir / "main.py").write_text("bad")
    (m.dir / bundled.RECORD).write_text(json.dumps({"hash": bundled.tree_hash(m.dir), "source": "feed"}))
    assert bundled.untouched(m.dir) and refused(g, m) == "plugin.tampered"


def test_compiled_files_are_removed_before_the_check(tampered):
    g, m = tampered
    for where in (m.dir, m.dir / "sub"):
        (where / "__pycache__").mkdir(parents=True)
        (where / "__pycache__" / "main.cpython-314.pyc").write_bytes(b"planted")
    g.check(m, None)
    assert not list(m.dir.rglob("*.pyc"))


def test_version_must_match_too(tampered):
    g, m = tampered
    m.version = "0.2.0"
    assert refused(g, m) == "plugin.tampered"


def test_bundled_copy_and_other_channels_are_trusted(tmp_path):
    """更新情報が無くても同梱版は動く。系統を変える前に入れたツールも、前の系統の更新情報で確かめる。"""
    m = place(tmp_path, "mixer")
    g = ToolGuard(tmp_path / "src")
    g.check(m, None)
    other = place(tmp_path, "recenter_guard")
    shutil.rmtree(tmp_path / "src" / "recenter_guard")
    assert refused(g, other) == "plugin.unverified" and g.name_error("recenter_guard").id == "plugin.unverified"
    g.remember(feed("preview", hashes={"recenter_guard": {"0.1.0": [folder_hash(other.dir)]}}))
    g.set_feed(feed())
    g.check(other, None)
    assert g.name_error("recenter_guard") is None and g.name_error("custom_x") is None
    assert g.name_error("my_tool").id == "plugin.not_distributed"


def test_custom_tool_needs_the_switch_and_consent(tmp_path):
    m = place(tmp_path, "custom_x")
    g = ToolGuard(tmp_path / "none", reason_text=lambda t: t.get("ja", ""))
    assert refused(g, m) == "custom.off"
    g.allow_custom = True
    asked = []
    assert refused(g, m, lambda *a: asked.append(a)) == "custom.declined"
    g.check(m, lambda *a: asked.append(a) or True)
    assert asked == [(folder_hash(m.dir), False)] * 2
    g.consents = {"custom_x": asked[0][0]}
    g.check(m, None)                                         # 同じ中身なら聞かない
    (m.dir / "main.py").write_text("changed")
    assert refused(g, m, lambda content, changed: asked.append(changed)) == "custom.declined" and asked[-1] is True
    g.set_feed(feed(custom_stop={"reason": {"en-GB": "x", "ja": "危険"}}))
    with pytest.raises(PrepareError) as e:                   # 止められている間は、同意も求めない
        g.check(m, None)
    assert e.value.msg.id == "custom.stopped" and e.value.detail == "危険"
    g.set_feed(feed(custom_stop={}))                         # 理由が読めなくても止める
    assert refused(g, m) == "custom.stopped"
    g.set_feed(feed())
    assert g.custom_stop() is None


def test_feed_cannot_distribute_a_custom_name():
    f = feed(tools=[tool("custom_x"), tool("heart_rate")], hashes={"a": {"0.1.0": ["a" * 64, "zz"], "x": ["a" * 64]}, "b": 1})
    assert set(f.tools) == {"heart_rate"} and f.hashes == {"a": {"0.1.0": frozenset({"a" * 64})}}


@pytest.mark.parametrize("pid", publish_feed.distribution()["standard"] + list(publish_feed.distribution()["additional"]))
def test_every_distributed_tool_keeps_its_hash_when_installed(tmp_path, pid):
    """公開する道具が zip から数える値と、入れた後に本体が数える値が、実際のツールで同じになる。"""
    staged = tmp_path / "staged"
    src = paths.BUNDLED_PLUGINS_DIR / pid
    shutil.copytree(src, staged, ignore=bundled.ignore_for(src))
    files = {f.relative_to(staged).as_posix(): f.read_bytes() for f in staged.rglob("*") if f.is_file()}
    bundled.place(staged, tmp_path / "installed", "feed")
    assert publish_feed.content_hash(files) == folder_hash(tmp_path / "installed")
    assert all(map(bundled.distributable, files))


def test_settings_are_kept(tmp_path):
    s = StateStore(tmp_path / "state.json")
    s.load()
    assert s.custom_tools == {"enabled": False}
    s.custom_tools["enabled"] = True
    s.tool("custom_x")["custom_consent"] = "abc"
    s.save_now()
    again = StateStore(tmp_path / "state.json")
    again.load()
    assert again.custom_tools == {"enabled": True} and again.custom_consents() == {"custom_x": "abc"}


@pytest.mark.slow
def test_through_the_process_manager(tmp_path):
    """読み込み → 起動の拒否 → 同意 → 稼働。自動起動は、ツールからの求めではオンにならない。"""
    for pid in ("custom_ok", "heart_rate", "stranger"):
        write(pid, "settings")
    m = ProcessManager(AppLog(None), Localizer([paths.CORE_I18N_DIR]), "dark", "en-GB")
    m.guard = ToolGuard(tmp_path / "none", allow_custom=True)
    m.guard.set_feed(feed(hashes={"heart_rate": {"0.0.1": ["a" * 64]}}))
    try:
        m.scan()
        assert wait_for(m, "stranger", lambda p: p["state"] == "error", 10)["error"].id == "plugin.not_distributed"
        m.start("heart_rate")
        assert wait_for(m, "heart_rate", lambda p: p["state"] == "error", 10)["error"].id == "plugin.tampered"
        m.start("custom_ok")
        wait_for(m, "custom_ok", lambda p: m.snapshot["questions"], 10)
        q = m.snapshot["questions"][0]
        assert q["kind"] == "custom" and q["content"] == folder_hash(paths.PLUGINS_DIR / "custom_ok") and not q["changed"]
        m.answer(q["id"], True)
        wait_for(m, "custom_ok", lambda p: p["state"] == "running", 60)
        time.sleep(1)                                        # ツールが起動してすぐ送る要求が届くのを待つ
        assert [{k: v for k, v in r.items() if k != "id"} for r in m.snapshot["tool_requests"]] == [
            {"plugin": "custom_ok", "listed": False}]
        m.scan()
        wait_for(m, "heart_rate", lambda p: p["state"] == "idle", 10)      # 再読み込みで、もう一度起動できる
    finally:
        m.shutdown_all(5)
        for pid in ("custom_ok", "heart_rate", "stranger"):
            shutil.rmtree(paths.PLUGINS_DIR / pid, ignore_errors=True)
