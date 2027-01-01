"""プロセス起動を伴うテスト(pytest -m "not slow" で除外できる)。起動と異常検知だけを見る。"""

import re
import time
from pathlib import Path

import pytest

from core import paths
from core.applog import AppLog
from core.localization import Localizer, Msg
from core.process import ProcessManager

MOCK = (Path(__file__).parent / "mock_plugins" / "mock_plugin.py").as_posix()


def write(pid, mode, extra="", links="", more=""):
    d = paths.PLUGINS_DIR / pid
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.toml").write_text(f"""
[plugin]
id = "{pid}"
name = "{pid}"
version = "0.0.1"
[process]
args = ["{MOCK}", "--mode", "{mode}"{more}]
{extra}
[ui]
mode = "none"
{links}
""", encoding="utf-8")


def wait_for(pm, pid, pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        p = pm.snapshot["plugins"].get(pid)
        if p and pred(p):
            return p
        time.sleep(0.1)
    raise AssertionError(f"{pid}: {pm.snapshot['plugins'].get(pid)}")


@pytest.fixture(scope="module")
def pm():
    write("silent", "silent", "restart_on_crash = false")
    write("crash", "crash", "restart_on_crash = true")
    write("hang", "hang", "shutdown_timeout_ms = 1000")
    write("attention", "attention")
    write("attention_crash", "attention_crash", "restart_on_crash = false")
    write("violator", "violator", "", """
[links]
[[links.publish]]
topic = "axis.out.pedal.*"
kind = "axis"
""")
    write("media", "media")
    write("settings", "settings")
    write("flooder", "flood", "restart_on_crash = false", """
[links]
[[links.publish]]
topic = "axis.out.pedal.*"
kind = "axis"
""")
    log = AppLog(None)
    manager = ProcessManager(log, Localizer([paths.CORE_I18N_DIR]), "dark", "en-GB")
    manager.scan()
    time.sleep(0.5)
    for pid in ("silent", "crash", "hang", "violator", "attention", "attention_crash", "media", "settings",
                "flooder"):
        manager.start(pid)
    yield manager
    manager.shutdown_all(5)


@pytest.mark.slow
def test_hello_timeout(pm):
    p = wait_for(pm, "silent", lambda p: p["state"] == "error", 60)
    assert p["error"].id == "plugin.hello_timeout"


@pytest.mark.slow
def test_crash_is_restarted_with_backoff(pm):
    p = wait_for(pm, "crash", lambda p: p["attempts"] >= 2, 60)
    assert p["state"] in ("starting", "running", "error")


@pytest.mark.slow
def test_hang_is_force_stopped(pm):
    wait_for(pm, "hang", lambda p: p["state"] == "running", 60)
    pm.stop("hang")
    wait_for(pm, "hang", lambda p: p["state"] == "idle" and not p["stopping"], 5)
    texts = [e["text"] for e in pm.log.ring]
    assert any("plugin.shutdown_timeout" in t for t in texts)


@pytest.mark.slow
def test_activity_and_badge_are_cleared_by_stop(pm):
    p = wait_for(pm, "attention", lambda p: p["state"] == "running" and p["badge"], 60)
    assert p["activity"] == {"label": "Streaming", "stale": False}
    assert p["badge"] == {"kind": "message", "count": 2, "label": ""}
    notices = wait_for(pm, "attention", lambda p: p["plugin_notices"], 10)["plugin_notices"]
    assert notices[:2] == [{"text": "Battery low", "level": "warn"}, {"text": "Odd", "level": "normal"}]
    assert len(notices) == 10                        # 空の文言・不正な要素は捨て、上限で切る
    pm.stop("attention")
    wait_for(pm, "attention", lambda p: p["state"] == "idle" and p["activity"] is None and p["badge"] is None
             and p["plugin_notices"] == [], 10)


@pytest.mark.slow
def test_activity_stays_as_unknown_after_crash_until_restart(pm):
    p = wait_for(pm, "attention_crash", lambda p: p["state"] == "error", 60)
    assert p["activity"]["stale"] is True
    assert p["badge"] is None
    pm.start("attention_crash")                      # 起動し直すと前回の活動は引き継がない
    wait_for(pm, "attention_crash", lambda p: p["activity"] is None or not p["activity"]["stale"], 10)


@pytest.mark.slow
def test_violations_are_rejected(pm):
    wait_for(pm, "violator", lambda p: p["state"] == "running", 60)
    time.sleep(1.5)
    texts = [e["text"] for e in pm.log.ring]
    assert any("link.reserved_topic" in t for t in texts)
    assert any("link.out_of_scope" in t for t in texts)


@pytest.mark.slow
def test_media_is_reported_and_muted_on_request(pm):
    p = wait_for(pm, "media", lambda p: p["state"] == "running" and p["media"], 60)
    # 重複した種類は先の1件、未知の種類・不正な要素は捨てる。表示は決まった順に並べる
    assert p["media"] == [{"kind": "audio", "muted": False, "label": ""}, {"kind": "mic", "muted": True, "label": ""}]
    pm.request_mute("media", "audio", True)
    pm.request_mute("media", "screen", True)          # 使っていない種類は送らない
    p = wait_for(pm, "media", lambda p: p["media"][0]["muted"], 10)
    assert p["media"][1]["muted"] is True
    pm.stop("media")
    wait_for(pm, "media", lambda p: p["state"] == "idle" and p["media"] == [], 10)


@pytest.mark.slow
def test_upstream_flood_is_force_stopped(pm):
    p = wait_for(pm, "flooder", lambda p: p["state"] == "error", 60)
    assert p["error"].id == "plugin.flood_stopped"
    assert dict(p["error"].params)["limit"] == 5000


@pytest.mark.slow
def test_tool_settings_are_exchanged_with_the_plugin(pm):
    """プラグインの設定画面からの「一覧に表示」「自動起動」の操作(plugin/03_control_channel/to_core.md §1)。"""
    wait_for(pm, "settings", lambda p: p["state"] == "running", 60)
    end = time.monotonic() + 10
    reqs = []
    while time.monotonic() < end and len(reqs) < 2:
        reqs = [r for r in pm.snapshot["tool_requests"] if r["plugin"] == "settings"]
        time.sleep(0.1)
    # 不正な listed は積まれず、error が返る
    assert [{k: v for k, v in r.items() if k != "id"} for r in reqs] ==         [{"plugin": "settings", "listed": False}, {"plugin": "settings", "autostart": True}]
    pm.ack_tool_requests(max(r["id"] for r in reqs))
    wait_for(pm, "settings", lambda p: not [r for r in pm.snapshot["tool_requests"] if r["plugin"] == "settings"], 5)

    pm.set_tool_settings({"settings": {"listed": True, "autostart": False}}, {"head": "Launcher settings"})
    p = wait_for(pm, "settings", lambda p: "('type', 'tool_settings')" in (p["last_log"] or ""), 10)
    assert "'listed', True" in p["last_log"] and "'autostart', False" in p["last_log"]
    assert "Launcher settings" in p["last_log"]


@pytest.mark.slow
def test_last_publish_before_exit_reaches_the_relay(tmp_path):
    """終了直前の publish が、最後に止める中継役へ届く(02_process_lifecycle.md §5・§5.1)。

    停止要求と同時に配送を止めても、中継役を同時に止めても、この確認は通らない。
    """
    out = tmp_path / "echo.txt"
    write("relay", "echo", "shutdown_last = true", """
[links]
[[links.subscribe]]
topic = "axis.out.pedal.*"
kind = "axis"
""", f', "--out", "{out.as_posix()}"')
    write("farewell", "farewell", "", """
[links]
[[links.publish]]
topic = "axis.out.pedal.brake"
kind = "axis"
""", ', "--topic", "axis.out.pedal.brake"')
    manager = ProcessManager(AppLog(None), Localizer([paths.CORE_I18N_DIR]), "dark", "en-GB")
    manager.scan()
    for pid in ("relay", "farewell"):
        manager.start(pid)
        wait_for(manager, pid, lambda p: p["state"] == "running", 60)
    assert out.read_text(encoding="utf-8") == ""     # 稼働中は何も流れない(受け側がファイルを開くだけ)
    manager.shutdown_all(10)
    rows = [ln.split("\t")[:2] for ln in out.read_text(encoding="utf-8").splitlines()]
    assert rows == [["farewell", "axis.out.pedal.brake"]]


@pytest.mark.slow
def test_replace_and_block_while_running():
    """動いているツールの入れ替え(16_updater.md §4.3)と、使用停止の版(§5)。"""
    write("swapped", "settings")
    toml = paths.PLUGINS_DIR / "swapped" / "plugin.toml"
    log = AppLog(None)
    m = ProcessManager(log, Localizer([paths.CORE_I18N_DIR]), "dark", "en-GB")
    m.block_rule = lambda pid, version: (Msg.of("update.tool_blocked"), "bad build") if (pid, version) == ("swapped", "0.0.3") else None
    try:
        m.scan()
        time.sleep(0.5)
        m.start("swapped")
        first = wait_for(m, "swapped", lambda p: p["state"] == "running", 60)["proc_pid"]

        def swap(version, fail=False):
            ended = []
            alive = []

            def work():
                alive.append(m.plugins["swapped"].alive)
                if fail:
                    raise OSError("locked")
                toml.write_text(re.sub(r'version = "[\d.]+"', f'version = "{version}"', toml.read_text(encoding="utf-8")),
                                encoding="utf-8")
            m.replace_plugin("swapped", work, ended.append)
            end = time.monotonic() + 20
            while not ended and time.monotonic() < end:
                time.sleep(0.05)
            assert alive == [False]                          # 止まってから入れ替える
            return ended[0]
        assert swap("0.0.2") is None
        p = wait_for(m, "swapped", lambda p: p["state"] == "running" and p["proc_pid"] != first, 60)
        assert p["manifest"].version == "0.0.2"
        assert isinstance(swap("0.0.9", fail=True), OSError)
        p = wait_for(m, "swapped", lambda q: q["state"] == "running" and q["proc_pid"] != p["proc_pid"], 60)
        assert p["manifest"].version == "0.0.2"             # 失敗しても、動いていたものは起動し直す
        assert swap("0.0.3") is None
        p = wait_for(m, "swapped", lambda p: p["state"] == "error", 20)
        assert p["error"].id == "update.tool_blocked" and p["error_detail"] == "bad build"
        assert swap("0.0.4") is None
        wait_for(m, "swapped", lambda p: p["state"] == "idle", 20)
    finally:
        m.shutdown_all(5)
