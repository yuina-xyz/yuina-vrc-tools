import json
import re

from core import paths
from core.applog import AppLog
from core.localization import Localizer, Msg
from core.state import StateStore
from core.ui.model import MEDIA_KINDS, STATS_VIEWS, TABS

SOURCE_ID = re.compile(r"""["']((?:app|plugin|deps|link|ui|perm|update)\.[a-z_]+)["']""")


def test_state_roundtrip_and_autostart_default(tmp_path):
    s = StateStore(tmp_path / "state.json")
    s.load()
    s.register_plugin("osc_bridge", True)
    s.tool("osc_bridge")["autostart"] = False
    s.register_plugin("osc_bridge", True)                  # ユーザーの変更を上書きしない
    assert s.save_now()
    s2 = StateStore(tmp_path / "state.json")
    s2.load()
    assert s2.tool("osc_bridge")["autostart"] is False
    assert s2.data["tools_order"] == ["osc_bridge"]
    assert not (tmp_path / "state.json.tmp").exists()


def test_state_corrupt_is_quarantined(tmp_path):
    f = tmp_path / "state.json"
    f.write_text("{ not json", encoding="utf-8")
    s = StateStore(f, AppLog(None))
    s.load()
    assert s.reset_notice
    assert list(tmp_path.glob("state.json.corrupt-*"))
    assert json.loads(f.read_text(encoding="utf-8"))["schema_version"] == 2


def test_state_newer_schema_starts_fresh(tmp_path):
    f = tmp_path / "state.json"
    f.write_text('{"schema_version": 99, "tools": {"x": {}}}', encoding="utf-8")
    s = StateStore(f, AppLog(None))
    s.load()
    assert s.data["tools"] == {}


def _files():
    return sorted(paths.CORE_I18N_DIR.glob("messages.*.json"))


def _placeholders(text):
    return set(re.findall(r"\{(\w+)\}", text))


def test_language_files_are_consistent():
    files = {f.name[len("messages."):-len(".json")]: f for f in _files()}
    assert "en-GB" in files and "ja" in files
    assert "en" not in files
    base = json.loads(files["en-GB"].read_bytes().decode("utf-8"))
    for tag, f in files.items():
        raw = f.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f
        data = json.loads(raw.decode("utf-8"))
        assert data["_meta"]["tag"] == tag and data["_meta"]["display_name"]
        for key, entry in data.items():
            if key == "_meta":
                continue
            assert key in base, f"{tag}: unknown key {key}"
            for part in ("text", "hint"):
                if part in entry and part in base[key]:
                    assert _placeholders(entry[part]) == _placeholders(base[key][part]), f"{tag}: {key}.{part}"


def test_source_message_ids_exist_in_base_language():
    base = json.loads((paths.CORE_I18N_DIR / "messages.en-GB.json").read_text(encoding="utf-8"))
    missing = set()
    for py in paths.CORE_DIR.rglob("*.py"):
        for m in SOURCE_ID.finditer(py.read_text(encoding="utf-8")):
            if m.group(1) not in base and m.group(1) not in ("plugin.toml", "app.new"):
                missing.add(f"{py.name}: {m.group(1)}")
    for state in ("idle", "starting", "ok", "warn", "error"):
        assert f"ui.state_{state}" in base
    for tab in TABS:
        assert f"ui.tab_{tab}" in base
    for view in STATS_VIEWS:
        assert f"ui.view_{view}" in base
    for kind in MEDIA_KINDS:
        assert f"ui.media_{kind}" in base
    assert not missing, sorted(missing)


def test_fallback_chain():
    loc = Localizer([paths.CORE_I18N_DIR])
    loc.set_current("en-GB-x-owo")
    assert loc.chain() == ["en-gb-x-owo", "en-gb"]
    assert loc.tr(Msg.of("plugin.hello_timeout", ms=5000)).startswith("Nyo stawtup")
    assert loc.hint("plugin.hello_timeout") == "Pwease check the pwugin's log."
    assert loc.tr(Msg.of("plugin.exec_not_found", exec="C:/x.exe")) == "Executable not found (C:/x.exe)"
    loc.set_current("en-US")                                # 無い言語は en-GB
    assert loc.current == "en-GB"
    loc.set_current("ja")
    assert loc.pick("USB Pedals", {"ja": "USBペダル"}) == "USBペダル"
    assert loc.tr("no.such_key") == "no.such_key"
    assert loc.tr(Msg.of("plugin.hello_timeout")) == "起動確認に応答しませんでした ({ms}ms)"
