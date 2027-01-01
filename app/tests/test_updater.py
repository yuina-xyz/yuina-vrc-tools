"""更新の取得・検証・適用(doc_v2/core/16_updater.md)と、フィード作成(doc_v2/build/06_update_feed.md §4)。"""
import argparse
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import tomllib
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_update_rules import envelope, feed_dict, public, tool

from core import bundled, paths
from core.applog import AppLog
from core.state import StateStore
from core.ui import first_run
from core.update_rules import DEV_CHANNEL, FeedError, Package, parse_time, plan_core, read_feed
from core.updater import Cancelled, UpdateError, Updater, extract_zip
from core.winproc import SingleInstance

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP / "tools"))
import publish_feed  # noqa: E402


def make_zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


def pkg(url, data):
    return Package(url, len(data), hashlib.sha256(data).hexdigest())


@pytest.fixture
def server():
    files, seen = {}, []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append((self.path, self.headers.get("Range"), self.headers.get("User-Agent")))
            data = files.get(self.path)
            if data is None:
                self.send_error(404)
                return
            start = 0
            if self.headers.get("Range"):
                start = int(self.headers["Range"].split("=")[1].rstrip("-"))
                self.send_response(206)
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            self.wfile.write(data[start:])

        def log_message(self, *a):
            pass
    s = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    s.files, s.seen, s.url = files, seen, f"http://127.0.0.1:{s.server_port}"
    yield s
    s.shutdown()
    s.server_close()


def updater(tmp_path, server=None, version="0.2.0", base="B1", keys=None):
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    return Updater(AppLog(None), "stable", root=root, work_dir=tmp_path / "update", keys=keys or {},
                   feed_url=(server.url if server else "") + "/{channel}.json",
                   info={"version": version, "base": base}, plugins_dir=tmp_path / "plugins")


def test_feed_is_verified_and_serial_never_goes_back(tmp_path, server):
    key = Ed25519PrivateKey.generate()
    u = updater(tmp_path, server, keys={"k1": public(key)})
    server.files["/stable.json"] = envelope(feed_dict(), key)
    assert u.fetch_feed().serial == 5
    server.files["/stable.json"] = envelope({**feed_dict(), "serial": 4}, key)
    with pytest.raises(FeedError):
        u.fetch_feed()
    again = updater(tmp_path, server, keys={"k1": public(key)})
    assert again.cached_feed().serial == 5                  # 起動し直しても覚えている
    assert updater(tmp_path, server, keys={"k1": public(Ed25519PrivateKey.generate())}).cached_feed() is None
    assert all(agent == "YuinaVrcTools" for _, _, agent in server.seen)


def test_last_update_is_the_newer_of_the_feed_and_the_build(tmp_path, server):
    key = Ed25519PrivateKey.generate()
    u = updater(tmp_path, server, keys={"k1": public(key)})
    assert u.last_update(None) is None
    u.built = parse_time("2027-01-10")
    server.files["/stable.json"] = envelope(feed_dict(published_at="2027-01-05T00:00:00Z"), key)
    assert u.last_update(u.fetch_feed()) == u.built         # 新しいインストーラーを入れれば、数え直しになる
    server.files["/stable.json"] = envelope(feed_dict(published_at="2027-02-01T00:00:00Z"), key)
    assert u.last_update(u.fetch_feed()) == parse_time("2027-02-01")
    u.channel = "preview"                                   # 系統を変えた直後につながらなくても、いきなり古くならない
    assert u.last_update(u.cached_feed()) == parse_time("2027-02-01")
    info = {"version": "0.2.0", "base": "B1", "build": "2026-09-13 (development)"}
    assert Updater(AppLog(None), "stable", work_dir=tmp_path, keys={}, info=info).built == parse_time("2026-09-13")


def test_server_time_is_used_when_the_pc_clock_is_wrong(tmp_path, server, monkeypatch):
    key = Ed25519PrivateKey.generate()
    u, real = updater(tmp_path, server, keys={"k1": public(key)}), time.time()
    server.files["/stable.json"] = envelope(feed_dict(), key)
    u.fetch_feed()
    monkeypatch.setattr("core.updater.time.time", lambda: real + 1e9)
    assert abs(u.now() - real) < 60
    assert updater(tmp_path).now() > real + 1e8             # つながらなければ PC の時計


def test_settings_are_copied_from_the_normal_edition(tmp_path, monkeypatch):
    src, dst = tmp_path / "normal", tmp_path / "dev"
    (src / "plugin_data" / "a").mkdir(parents=True)
    (src / "plugin_data" / "a" / "x.json").write_text("1")
    (src / "plugins" / "mine").mkdir(parents=True)
    dst.mkdir()
    (dst / "i18n").mkdir()                                  # 本体が先に作るフォルダ
    assert not first_run.wanted(src, dst)
    (src / "state.json").write_text('{"schema_version": 2}')
    assert first_run.wanted(src, dst)

    def fail(*a, **k):
        raise OSError("full")
    with monkeypatch.context() as m:
        m.setattr(first_run.shutil, "copy2", fail)
        with pytest.raises(OSError):
            first_run.copy_settings(src, dst)
    assert [d.name for d in dst.iterdir()] == ["i18n"]      # 途中で失敗したら、何も残さない
    first_run.copy_settings(src, dst)
    assert sorted(d.name for d in dst.iterdir()) == ["i18n", "plugin_data", "state.json"]
    assert (dst / "plugin_data" / "a" / "x.json").read_text() == "1" and (src / "state.json").exists()
    assert not first_run.wanted(src, dst)
    assert paths.normal_settings() is None                  # 通常版では尋ねない


def test_download_resumes_and_verifies(tmp_path, server):
    u, data = updater(tmp_path, server), os.urandom(300_000)
    server.files["/x"] = data
    dest = tmp_path / "update" / "x.exe"
    dest.parent.mkdir()
    with pytest.raises(Cancelled):
        u.download(pkg(server.url + "/x", data), dest, cancelled=lambda: True)
    dest.with_name("x.exe.part").write_bytes(data[:1000])
    assert u.download(pkg(server.url + "/x", data), dest).read_bytes() == data
    assert server.seen[-1][1] == "bytes=1000-"
    n = len(server.seen)
    u.download(pkg(server.url + "/x", data), dest)
    assert len(server.seen) == n                            # 取得済みなら取り直さない

    for wrong in (os.urandom(300_000), data + b"more", data[:-1]):      # 中身違い・大きすぎ・足りない
        server.files["/x"] = wrong
        dest.unlink(missing_ok=True)
        with pytest.raises(UpdateError) as e:
            u.download(pkg(server.url + "/x", data), dest)
        assert e.value.msg_id == "update.verify_failed"
        assert not dest.exists() and not dest.with_name("x.exe.part").exists()
    with pytest.raises(UpdateError) as e:
        u.download(pkg(server.url + "/none", data), dest)
    assert e.value.msg_id == "update.download_failed"


@pytest.mark.parametrize("name", ["../evil.txt", "/evil.txt", "C:/evil.txt", "a/../../evil.txt"])
def test_archives_cannot_write_outside(tmp_path, name):
    f = tmp_path / "x.zip"
    f.write_bytes(make_zip({"ok.txt": "x", name: "x"}))
    with pytest.raises(UpdateError):
        extract_zip(f, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def _core_feed(server, code: bytes, version="0.3.0", base="B1"):
    server.files["/code"] = code
    feed = read_feed(feed_dict(version, base), "stable")
    core = feed.core.__class__(version, base, pkg(server.url + "/code", code), feed.core.installer)
    return feed.__class__("stable", 5, core, {}, (), ())


def _code_zip(version="0.3.0", base="B1"):
    return make_zip({"core/main.py": "new", "version.json": json.dumps({"version": version, "base": base}),
                     publish_feed.CORE_CHANGES: _changes(version)})


def _changes(version):
    return json.dumps([{"version": version, **_texts()}])


def test_code_is_staged_only_when_it_matches_the_feed(tmp_path, server):
    u = updater(tmp_path, server)
    u.fetch_core(u.plan_core(_core_feed(server, _code_zip())))
    assert (u.root / "app.new" / "core" / "main.py").read_text() == "new"
    for bad in (_code_zip(version="0.4.0"), _code_zip(base="B2")):
        with pytest.raises(UpdateError):
            u.fetch_core(u.plan_core(_core_feed(server, bad)))
        assert not (u.root / "app.new").exists()


def test_finish_backs_up_then_records_the_attempt(tmp_path, server, monkeypatch):
    monkeypatch.setattr(paths, "ROAMING", tmp_path / "roaming")
    monkeypatch.setattr(paths, "STATE_FILE", tmp_path / "roaming" / "state.json")
    monkeypatch.setattr(paths, "BACKUP_DIR", tmp_path / "roaming" / "backup")
    (tmp_path / "roaming" / "plugin_data" / "a").mkdir(parents=True)
    (tmp_path / "roaming" / "plugin_data" / "a" / "x.json").write_text("{}")
    paths.STATE_FILE.write_text("{}")
    for n in range(4):
        (paths.BACKUP_DIR / f"0.10.{n}-2026010{n + 1}-000000").mkdir(parents=True)
    u, calls = updater(tmp_path, server), []
    monkeypatch.setattr(u, "_spawn", calls.append)
    plan = u.plan_core(_core_feed(server, _code_zip()))
    u.fetch_core(plan)
    u.finish_core(plan)
    assert calls[0][1:] == ["--apply-update", "--wait-pid", str(os.getpid())]
    assert not updater(tmp_path).plan_core(_core_feed(server, _code_zip())).automatic   # 失敗しても繰り返さない
    kept = paths.backups()
    assert [d.name.split("-")[0] for d in kept] == ["0.2.0", "0.10.3", "0.10.2"]         # 版でなく日時の新しい順に3つ
    assert (kept[0] / "plugin_data" / "a" / "x.json").exists() and (kept[0] / "state.json").exists()

    monkeypatch.setattr(paths, "BACKUP_DIR", tmp_path / "roaming" / "state.json" / "nope")   # 控えを取れない
    with pytest.raises(UpdateError) as e:
        u.finish_core(plan)
    assert e.value.msg_id == "update.backup_failed" and len(calls) == 1


def test_large_update_checks_the_installer_again(tmp_path, server, monkeypatch):
    u, calls = updater(tmp_path, server, base="B0"), []
    monkeypatch.setattr(u, "_spawn", calls.append)
    plan = plan_core(read_feed(feed_dict(), "stable"), "0.2.0", "B0", {})
    assert plan.kind == "large" and not u.is_ready(plan)
    u.dir.mkdir()
    u.file_for(plan).write_bytes(b"0123456789")
    assert u.is_ready(plan)                                 # 大きさは合っている
    with pytest.raises(UpdateError):
        u.finish_core(plan)
    assert not calls and not u.file_for(plan).exists()


def test_downloads_are_cleaned_after_the_update(tmp_path):
    d = tmp_path / "update"
    d.mkdir()
    for n in ("core-0.3.0-aaaa.zip", "core-0.4.0-bbbb.exe.part"):
        (d / n).write_text("x")
    updater(tmp_path, version="0.3.0").note_start()
    assert [f.name for f in d.glob("core-*")] == ["core-0.4.0-bbbb.exe.part"]


def _plugin_zip(pid="heart_rate", version="0.2.0", body="new"):
    return make_zip({"plugin.toml": f'[plugin]\nid = "{pid}"\nname = "x"\nversion = "{version}"\n', "main.py": body})


def _tool_feed(server, data, version="0.2.0"):
    server.files["/tool"] = data
    f = read_feed(feed_dict(tools=[tool(version=version)]), "stable")
    t = f.tools["heart_rate"]
    f.tools["heart_rate"] = t.__class__(t.id, t.version, t.min_core, pkg(server.url + "/tool", data))
    return f


def test_tool_update_and_bundled_copy(tmp_path, server):
    u, log = updater(tmp_path, server), AppLog(None)
    src = tmp_path / "bundled" / "heart_rate"
    src.mkdir(parents=True)

    def bundle(version, body):
        (src / "plugin.toml").write_text(f'[plugin]\nid = "heart_rate"\nname = "x"\nversion = "{version}"\n')
        (src / "main.py").write_text(body)
        return bundled.deploy_bundled(log, src.parent, u.plugins_dir)
    dst = u.plugins_dir / "heart_rate"
    assert bundle("0.1.0", "old") == 1
    feed = _tool_feed(server, _plugin_zip())
    t, = u.plan_tools(feed)
    u.install_tool(t, u.fetch_tool(t))
    assert (dst / "main.py").read_text() == "new" and bundled.read_record(dst)[1] == "feed"
    assert u.plan_tools(feed) == []
    assert bundle("0.1.0", "old") == 0                      # 古い同梱版へ戻さない
    assert bundle("0.1.1", "changed") == 0
    assert (dst / "main.py").read_text() == "new"
    assert bundle("0.3.0", "bundled") == 1                  # 同梱版の方が新しくなったら置き換える
    assert bundled.read_record(dst)[1] == "bundled"

    (dst / "main.py").write_text("edited by user")
    assert u.plan_tools(_tool_feed(server, _plugin_zip(version="0.4.0"), "0.4.0")) == []
    (dst / bundled.RECORD).unlink()                         # 利用者が自分で置いたもの
    assert u.plan_tools(_tool_feed(server, _plugin_zip(version="0.4.0"), "0.4.0")) == []


def test_tool_archive_must_match_the_feed(tmp_path, server):
    u = updater(tmp_path, server)
    for bad in (_plugin_zip(pid="mixer"), _plugin_zip(version="0.2.1")):
        with pytest.raises(UpdateError):
            u.fetch_tool(_tool_feed(server, bad).tools["heart_rate"])
    assert not list((tmp_path / "update").glob("tool-*"))


def test_prune_keeps_only_the_current_plan(tmp_path, server):
    u = updater(tmp_path, server)
    feed = _tool_feed(server, _plugin_zip())
    plan, t = u.plan_core(feed), feed.tools["heart_rate"]
    keep = {u.file_for(plan).name, u.tool_file(t).name + ".part"}
    u.dir.mkdir(parents=True, exist_ok=True)
    for name in keep | {"core-0.2.9-000000000000.zip", "tool-heart_rate-0.1.9-000000000000.zip", "tool-x-0.1.0-0.zip.part"}:
        (u.dir / name).write_bytes(b"x")
    u.prune(plan, [t])
    assert {f.name for p in ("core-*", "tool-*") for f in u.dir.glob(p)} == keep


def test_newer_state_is_restored_from_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "BACKUP_DIR", tmp_path / "backup")
    for name, version, theme in (("0.2.0-20260101-000000", 2, "dark"), ("0.2.1-20260102-000000", 2, "light"),
                                 ("0.3.0-20260103-000000", 99, "dark")):
        (tmp_path / "backup" / name).mkdir(parents=True)
        (tmp_path / "backup" / name / "state.json").write_text(
            json.dumps({"schema_version": version, "window": {"theme": theme}}))
    f = tmp_path / "state.json"
    f.write_text('{"schema_version": 99}')
    s = StateStore(f, AppLog(None))
    s.load()
    assert s.window["theme"] == "light" and not s.reset_notice
    assert list(tmp_path.glob("state.json.corrupt-*"))


def test_channel_depends_on_the_edition(tmp_path, monkeypatch):
    f = tmp_path / "state.json"
    # 通常版は開発者版を受け取らない(0.1.1 までに選んでいた人は安定版に戻る)
    for stored, want in (({"channel": "dev"}, "stable"), ({"channel": "dev", "dev_unlocked": True}, "stable"),
                         ({"channel": "preview"}, "preview"), ({"channel": "x"}, "stable"), (None, "stable")):
        f.write_text(json.dumps({"schema_version": 2, "update": stored}))
        s = StateStore(f)
        s.load()
        assert s.update == {"channel": want}
    monkeypatch.setattr("core.state.DEV", True)              # 開発用のアプリは、いつも開発者版
    assert StateStore(tmp_path / "none.json").update == {"channel": "dev"}
    s.load()
    assert s.update == {"channel": "dev"}


# ---- 起動用の exe -------------------------------------------------------------
STUB = """using System; using System.IO; using System.Diagnostics;
class P { static void Main(string[] a) {
  string root = Directory.GetCurrentDirectory();
  File.WriteAllText(Path.Combine(root, "started.txt"), File.ReadAllText(a[a.Length - 1])); } }"""


@pytest.fixture(scope="module")
def exes(tmp_path_factory):
    d = tmp_path_factory.mktemp("exe")
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    build = APP.parent / "launcher" / "build.ps1"
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(build),
                    "-Out", str(d / "YuinaVrcTools.exe")], check=True, capture_output=True)
    (d / "stub.cs").write_text(STUB)
    subprocess.run([str(csc), "/nologo", "/target:winexe", f"/out:{d / 'pythonw.exe'}", str(d / "stub.cs")],
                   check=True, capture_output=True)
    return d


def _install(root: Path, exes: Path, base="B1"):
    def code(name, body, b):
        (root / name / "core").mkdir(parents=True)
        (root / name / "core" / "main.py").write_text(body)
        (root / name / "version.json").write_text(json.dumps({"version": "1", "base": b}))
    (root / "base" / "runtime" / "python").mkdir(parents=True)
    (root / "base" / "base.json").write_text(json.dumps({"base": base}))
    (root / "base" / "runtime" / "python" / "pythonw.exe").write_bytes((exes / "pythonw.exe").read_bytes())
    (root / "YuinaVrcTools.exe").write_bytes((exes / "YuinaVrcTools.exe").read_bytes())
    return code


def _launch(root: Path, *args):
    env = {**os.environ, "YUINA_VRC_TOOLS_HOME": str(root / "home")}
    assert subprocess.run([str(root / "YuinaVrcTools.exe"), *args], env=env, timeout=60).returncode == 0
    for _ in range(100):
        if (root / "started.txt").exists():
            time.sleep(0.1)
            text = (root / "started.txt").read_text()
            (root / "started.txt").unlink()
            return text
        time.sleep(0.05)
    raise AssertionError("not started")


@pytest.mark.slow
def test_launcher_swaps_and_recovers(tmp_path, exes):
    instance = SingleInstance()
    instance.release()
    if instance.already_running:
        pytest.skip("本体が動いている間は、起動用の exe が入れ替えをしない")
    root = tmp_path / "日本語 フォルダ"
    code = _install(root, exes)
    code("app", "v1", "B1")
    assert _launch(root) == "v1"

    code("app.new", "v2", "B1")
    waiting = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5)"])
    began = time.monotonic()
    assert _launch(root, "--apply-update", "--wait-pid", str(waiting.pid)) == "v2"
    assert time.monotonic() - began > 1                     # 本体の終了を待った
    assert not (root / "app.old").exists() and not (root / "app.new").exists()

    code("app.new", "v3", "B2")                             # 土台が合わないものは入れない
    assert _launch(root, "--apply-update") == "v2"

    (root / "app").rename(root / "app.old")                 # 名前を変える途中で止まった
    assert _launch(root) == "v2"
    (root / "app").rename(root / "app.old")                 # 片方だけ新しくなった
    code("app", "v4", "B9")
    assert _launch(root) == "v2"
    assert sorted(d.name for d in root.iterdir() if d.is_dir()) == ["app", "base", "home"]


# ---- フィード作成 --------------------------------------------------------------
def _texts(s="x"):
    return {"en-GB": s, "ja": s}


def test_distribution_covers_every_plugin():
    d = publish_feed.distribution()
    delivered, found = {*d["standard"], *d["additional"]}, {p.parent.name for p in (APP / "plugins").glob("*/plugin.toml")}
    assert delivered <= found                                # 公開用のリポジトリには、配らないものが無い
    assert found <= delivered | set(d["excluded"]["tools"])


def test_dev_only_tools_are_marked():
    """開発用のアプリだけのツールと、まだ配らないものには印がある。ほかには無い。"""
    d = publish_feed.distribution()
    dev = {p for p, where in d["additional"].items() if where == ["dev"]} | set(d["excluded"]["tools"])
    for p in (APP / "plugins").glob("*/plugin.toml"):
        marked = tomllib.loads(p.read_text(encoding="utf-8"))["plugin"].get("dev_only") is True
        assert marked == (p.parent.name in dev), p.parent.name


def test_publish_feed_end_to_end(tmp_path):
    keys_file = tmp_path / "keys.json"
    keys_file.write_text('{"k1": "", "k2": ""}')
    publish_feed.keygen("k1", tmp_path / "k1.pem", "secret", keys_file)
    with pytest.raises(publish_feed.PublishError):
        publish_feed.keygen("k1", tmp_path / "other.pem", "secret", keys_file)       # 使っている鍵を替えない
    with pytest.raises(publish_feed.PublishError):
        publish_feed.load_private(tmp_path / "k1.pem", "wrong")
    private = publish_feed.load_private(tmp_path / "k1.pem", "secret")
    keys = {"k1": json.loads(keys_file.read_text())["k1"]}
    publish_feed.check_key("k1", private, keys)
    with pytest.raises(publish_feed.PublishError):           # 別の鍵と取り違えた
        publish_feed.check_key("k2", private, {**keys, "k2": "x"})

    def get(url):
        name = url.rsplit("/", 1)[1]
        if name.endswith("-setup.exe"):
            return b"setup"
        if name.endswith("-code.zip"):
            return _code_zip(url.split("/v")[-1].split("/")[0])
        pid, version = name[:-4].rsplit("-", 1)
        return make_zip({"plugin.toml": f'[plugin]\nid = "{pid}"\nname = "N"\nname_i18n = {{ ja = "名" }}\n'
                                        f'description = "D"\ndescription_i18n = {{ ja = "説" }}\nversion = "{version}"\nmin_core = "0.1.0"\n',
                         "changes.json": _changes(version if pid != "heart_rate" else "0.0.1")})

    def run(channel, **kw):
        a = argparse.Namespace(**{**dict(channel=channel, site=tmp_path, key="k1", source=None, core=None, tool=[],
                                         tool_zip=[], retire=[], hand_over=[], block=[], unblock=[], reason=None, news=None, remove_news=[],
                                         blocked=None, zip=None, warn_days=None, stop_days=None, custom_stop=None, custom_resume=False), **kw})
        return (publish_feed.refresh if channel is None else publish_feed.make)(
            *((a, keys, private) if channel is None else (a, keys, private, get)))
    assert run("preview", core="0.2.0", tool=["recenter_guard=0.1.1", "mixer=0.1.1"])["serial"] == 1
    assert run("preview")["serial"] == 2
    promoted = run("stable", source="preview")
    assert [t["id"] for t in promoted["tools"]] == ["mixer"]                         # 先行版だけのツールは載せない
    feed = read_feed(publish_feed.verify((tmp_path / "feed/v1/stable.json").read_bytes(), keys), "stable")
    assert feed.core.version == "0.2.0" and feed.core.base == "B1"
    assert feed.core.installer.url.endswith("/YuinaVrcTools-setup.exe")
    assert feed.core.notes == feed.tools["mixer"].notes == _texts()                        # 変更点は zip の更新履歴から取る
    with pytest.raises(publish_feed.PublishError, match="変更点が無い"):
        run("preview", tool=["heart_rate=0.1.1"])
    before = (tmp_path / "feed/v1/stable.json").read_bytes()
    for bad in (dict(core="0.1.0"), dict(core="0.3.0"), dict(tool=["recenter_guard=0.1.1"])):
        with pytest.raises(publish_feed.PublishError):       # 版が下がる・先行版より新しい・配らない系統
            run("stable", **bad)
    with pytest.raises(publish_feed.PublishError):           # 開発中の版は、公開側のフィードに載せない
        run("dev", source="preview")
    assert run("dev", source="stable")["tools"] == promoted["tools"]
    (tmp_path / "blocked.json").write_text(json.dumps([{"id": "core", "min": "0.1.0", "max": "0.2.0", "reason": _texts()}]))
    with pytest.raises(publish_feed.PublishError):           # 逃げ先が無い
        run("stable", blocked=tmp_path / "blocked.json")
    def news(*rows):
        f = tmp_path / "news.json"
        f.write_text(json.dumps([{"id": "a", "date": "2027-01-01", "title": _texts(), "body": _texts(), **r} for r in rows]))
        return f
    for bad in ({"title": {"ja": "x"}}, {"id": None}, {"id": "A b"}, {"date": "2027-1"}, {"important": "yes"}):
        with pytest.raises(publish_feed.PublishError):       # 英語が無い・id や日付の形が違う
            run("stable", news=news(bad))
    with pytest.raises(publish_feed.PublishError, match="重なっている"):
        run("stable", news=news({}, {}))
    with pytest.raises(publish_feed.PublishError, match="取り下げる"):
        run("stable", remove_news=["a"])
    assert (tmp_path / "feed/v1/stable.json").read_bytes() == before
    run("stable", news=news({}))
    made = run("stable", news=news({"id": "b", "date": "2027-01-02", "important": True}))
    assert [n["id"] for n in made["news"]] == ["b", "a"]     # 前からあるものは残る
    assert [n["id"] for n in run("stable", remove_news=["a"])["news"]] == ["b"]

    # 開発用のアプリ。zip は手元のものを使い、公開側へ写す
    def dev(version, base="B1", more=None, **kw):
        f = tmp_path / f"dev{len(list(tmp_path.glob('dev*.zip')))}.zip"
        info = {"version": version, "base": base, "commit": "abc", "dev": True, **kw}
        f.write_bytes(make_zip({"version.json": json.dumps(info), "plugins_bundled/a/plugin.toml": '[plugin]\nversion = "0.1.0"\n',
                                publish_feed.CORE_CHANGES: _changes(version), **(more or {})}))
        return f
    for bad in (dict(), dict(core="0.2.0"), dict(source="stable"), dict(zip=dev("0.1.0")), dict(zip=dev("0.3.0", commit="a-dirty")),
                dict(zip=dev("0.3.0", dev=False)), dict(zip=dev("0.3.0"), tool=["mixer=0.1.1"])):
        with pytest.raises(publish_feed.PublishError):       # zip が無い・先行版より古い・未コミット・通常版の zip など
            run(DEV_CHANNEL, **bad)
    with pytest.raises(publish_feed.PublishError):
        run("stable", zip=dev("0.3.0"))
    assert not (tmp_path / "feed/v1" / DEV_CHANNEL).exists()
    for n in range(4):
        made = run(DEV_CHANNEL, zip=dev(f"0.3.{n}"))
    assert [r["version"] for r in made["releases"]] == ["0.3.0", "0.3.1", "0.3.2", "0.3.3"]
    zips = sorted((tmp_path / "feed/v1" / DEV_CHANNEL).iterdir())
    assert [f.name[-9:] for f in zips] == ["0.3.0.zip", "0.3.1.zip", "0.3.2.zip", "0.3.3.zip"]
    assert hashlib.sha256(zips[-1].read_bytes()).hexdigest() == made["core"]["code"]["sha256"]
    assert made["core"]["code"]["url"].endswith(f"/feed/v1/{DEV_CHANNEL}/{zips[-1].name}") and "installer" not in made["core"]
    with pytest.raises(publish_feed.PublishError):           # 同じ番号のまま中身を変えない
        run(DEV_CHANNEL, zip=dev("0.3.3", base="B2"))

    # ツールは、本体とは別の zip で1つずつ配る。標準ツールは、本体に入っているものと同じ中身を必ず載せる
    def tool(pid, version, body="1", core="0.3.0"):
        f = tmp_path / f"{pid}-{version}-{body}" / f"{pid}-{version}.zip"
        f.parent.mkdir(exist_ok=True)
        toml = f'[plugin]\nid = "{pid}"\nname = "N"\nname_i18n = {{ ja = "名" }}\ndescription = "D"\n'
        toml += f'description_i18n = {{ ja = "説" }}\nversion = "{version}"\n' + (f'min_core = "{core}"\n' if core else "")
        files = {"plugin.toml": toml, "changes.json": _changes(version), "main.py": body}
        f.write_bytes(make_zip(files))
        return f, {f"plugins_bundled/{pid}/{k}": v for k, v in files.items()}
    mixer, inside = tool("mixer", "0.2.0")
    for bad in (dict(), dict(tool_zip=[tool("mixer", "0.2.0", "2")[0]]), dict(tool_zip=[tool("mixer", "0.1.9")[0]])):
        with pytest.raises(publish_feed.PublishError, match="mixer"):      # 載せていない・中身が違う・古い
            run(DEV_CHANNEL, zip=dev("0.3.4", more=inside), **bad)
    with pytest.raises(publish_feed.PublishError, match="min_core"):
        run(DEV_CHANNEL, tool_zip=[tool("video_stream", "0.2.0", core="")[0]])
    run(DEV_CHANNEL, zip=dev("0.3.4", more=inside), tool_zip=[mixer, tool("video_stream", "0.2.0")[0]])
    with pytest.raises(publish_feed.PublishError, match="上がっていない"):
        run(DEV_CHANNEL, tool_zip=[tool("mixer", "0.2.0", "2")[0]])
    for n in range(1, 4):
        made = run(DEV_CHANNEL, tool_zip=[tool("mixer", f"0.2.{n}")[0], tool("video_stream", "0.2.0")[0]])      # ツールだけを出す
    assert made["core"]["version"] == "0.3.4" and len(made["releases"]) == 5
    feed = read_feed(publish_feed.verify((tmp_path / f"feed/v1/{DEV_CHANNEL}.json").read_bytes(), keys), DEV_CHANNEL)
    assert {t.id: (t.version, t.min_core) for t in feed.tools.values()} == {"mixer": ("0.2.3", "0.3.0"),
                                                                            "video_stream": ("0.2.0", "0.3.0")}
    names = {f.name for f in (tmp_path / "feed/v1" / DEV_CHANNEL).iterdir()}
    assert {n for n in names if n[0] != "Y"} == {"video_stream-0.2.0.zip", *(f"mixer-0.2.{n}.zip" for n in range(4))}
    for t in feed.tools.values():
        data = (tmp_path / "feed/v1" / DEV_CHANNEL / t.package.url.rsplit("/", 1)[1]).read_bytes()
        assert t.package.url.startswith(publish_feed.PAGES) and hashlib.sha256(data).hexdigest() == t.package.sha256

    # 選べる過去の版。次の版が出た日を残し、zip も選べる間は残す
    assert [d["version"] for d in made["past"]["mixer"]] == ["0.2.2", "0.2.1", "0.2.0"]
    assert set(made["ended"]["core"]) == {"0.3.0", "0.3.1", "0.3.2", "0.3.3"} and made["ended"]["core"]["0.3.0"].startswith("20")
    assert made["core"]["released_at"] and "core" in made["past"]
    assert {d["code"]["url"].rsplit("/", 1)[1] for d in made["past"]["core"]} <= names

    # 日付だけを新しくする
    old = {f.stem: publish_feed.verify(f.read_bytes(), keys) for f in (tmp_path / "feed/v1").glob("*.json")}
    assert set(old) == {"stable", "preview", DEV_CHANNEL, "dev"}
    for new in run(None):
        was = old[new["channel"]]
        assert new["serial"] == was["serial"] + 1 and new["published_at"] >= was["published_at"]
        assert {**new, "serial": 0, "published_at": 0} == {**was, "serial": 0, "published_at": 0}
    assert all(f["expiry"] == {"warn_days": 200, "stop_days": 400} for f in run(None, warn_days=200, stop_days=400))
    assert run("stable")["expiry"]["stop_days"] == 400       # 次からも引き継ぐ
    for warn, stop in ((None, 300), (10, 30), (300, 200), (100, 9999)):
        with pytest.raises(publish_feed.PublishError):
            run(None, warn_days=warn, stop_days=stop)

    # 中身のハッシュは、配った版をすべて残す。zip を消した後も、古い版のままの人のツールを起動できるように
    made = run(DEV_CHANNEL)
    assert set(made["hashes"]["mixer"]) == {f"0.2.{n}" for n in range(4)}
    assert made["hashes"]["a"] == {"0.1.0": made["hashes"]["a"]["0.1.0"]}         # 本体に入っているもの
    assert set(run("stable")["hashes"]["mixer"]) == {"0.1.1"} and "recenter_guard" in run("stable")["hashes"]
    forgot = {**made, "hashes": {k: v for k, v in made["hashes"].items() if k != "mixer"}}
    found = publish_feed.problems(forgot, made, {}, publish_feed.distribution())
    assert any("起動できなくなる" in x for x in found) and any("消えている" in x for x in found)
    extra = tmp_path / "x" / "video_stream-0.2.1.zip"
    extra.parent.mkdir()
    with zipfile.ZipFile(tool("video_stream", "0.2.1")[0]) as z:
        extra.write_bytes(make_zip({**{n: z.read(n) for n in z.namelist()}, "old.pyc": b"x"}))
    with pytest.raises(publish_feed.PublishError, match="残らない"):
        run(DEV_CHANNEL, tool_zip=[extra])

    # カスタムツールをすべて止める・解除する
    (tmp_path / "reason.json").write_text(json.dumps(_texts("danger")))
    assert all(f["custom_stop"] == {"reason": _texts("danger")} for f in run(None, custom_stop=tmp_path / "reason.json"))
    assert run("preview")["custom_stop"] and not any("custom_stop" in f for f in run(None, custom_resume=True))

    # 使用停止の指定と、配布の終了。安定版を変えると、先行版も一緒に作り直す
    reason = tmp_path / "reason.json"
    for bad in (dict(block=["mixer=0.1.0"]), dict(block=["mixer"], reason=reason), dict(retire=["mixer"]), dict(retire=["nope"], reason=reason)):
        with pytest.raises(publish_feed.PublishError):
            run("stable", **bad)
    row = {"id": "mixer", "min": "0.0.1", "max": "0.1.0", "reason": _texts("danger")}
    assert all(row in f["blocked"] for f in run(None, block=["mixer=0.0.1-0.1.0"], reason=reason))
    assert not any(b["id"] == "mixer" for f in run(None, unblock=["mixer"]) for b in f["blocked"])
    serial = json.loads(base64.b64decode(json.loads((tmp_path / "feed/v1/preview.json").read_bytes())["payload"]))["serial"]
    made = run("stable", retire=["mixer"], reason=reason)
    assert made["tools"] == [] and made["retired"]["mixer"]["reason"] == _texts("danger") and "mixer" in made["hashes"]
    preview = publish_feed.verify((tmp_path / "feed/v1/preview.json").read_bytes(), keys)
    assert preview["serial"] == serial + 1 and "mixer" not in preview["steady"] and "mixer" in {t["id"] for t in preview["tools"]}
    assert run("stable")["retired"].keys() == {"mixer"} and run("stable", tool=["mixer=0.1.1"])["retired"] == {}


def _fake(version, **kw):
    return {"id": "mixer", "version": version, "min_core": "0.1.0", "url": f"https://example.com/mixer-{version}.zip",
            "size": 1, "sha256": "0" * 64, **kw}


def _feed(when, core="0.3.0", mixer="0.1.0", **kw):
    url = {"url": f"https://example.com/c-{core}.zip", "size": 1, "sha256": "0" * 64}
    return {"published_at": when, "core": {"version": core, "base": "B1", "code": url}, "tools": [_fake(mixer)], "hashes": {}, **kw}


def test_history_keeps_selectable_versions_and_every_date():
    a = _feed("2027-01-01T00:00:00Z")
    publish_feed.history(a, None)
    b = _feed("2027-02-01T00:00:00Z", "0.3.1", "0.2.0", hashes={"mixer": {"0.0.9": "x", "0.1.0": "x", "0.2.0": "x"}})
    publish_feed.history(b, a)
    assert [d["version"] for d in b["past"]["core"]] == ["0.3.0"] and b["core"]["released_at"] == "2027-02-01T00:00:00Z"
    assert b["ended"]["mixer"] == {"0.1.0": "2027-02-01T00:00:00Z", "0.0.9": "2027-02-01T00:00:00Z"}
    c = _feed("2027-09-01T00:00:00Z", "0.3.1", "0.3.0")
    publish_feed.history(c, b)
    assert "core" not in c["past"] and c["ended"]["core"] == b["ended"]["core"]           # 選べなくなっても、日付は残る
    assert c["core"]["released_at"] == b["core"]["released_at"]
    assert [d["version"] for d in c["past"]["mixer"]] == ["0.2.0"]
    old = _feed("2027-01-01T00:00:00Z", "0.2.6", releases=[{"version": "0.2.5", "released_at": "2026-12-01T00:00:00Z"},
                                                           {"version": "0.2.6", "released_at": "2026-12-20T00:00:00Z"}])
    d = _feed("2027-01-02T00:00:00Z", "0.2.7")
    publish_feed.history(d, old)                             # この仕組みより前の本体は選べないが、期限は数える
    assert d["ended"]["core"] == {"0.2.5": "2026-12-20T00:00:00Z", "0.2.6": "2027-01-02T00:00:00Z"} and "core" not in d["past"]


def test_preview_follows_the_stable_dates():
    stable = _feed("2027-01-01T00:00:00Z")
    publish_feed.history(stable, None)
    before = _feed("2027-01-01T00:00:00Z")
    publish_feed.history(before, None, stable)
    preview = _feed("2027-02-01T00:00:00Z", "0.4.0")
    publish_feed.history(preview, before, stable)
    assert preview["steady"]["core"] == "0.3.0" and "core" not in preview["ended"]
    assert [d["version"] for d in preview["past"]["core"]] == ["0.3.0"]
    newer = _feed("2027-05-01T00:00:00Z", "0.4.0")
    publish_feed.history(newer, stable)
    after = {**preview, "published_at": "2027-05-01T00:00:00Z"}
    publish_feed.history(after, preview, newer)
    assert after["steady"]["core"] == "0.4.0" and after["ended"]["core"] == {"0.3.0": "2027-05-01T00:00:00Z"}


@pytest.fixture
def roaming(tmp_path, monkeypatch):
    """設定と控えの置き場所を、一時フォルダにする。"""
    home = tmp_path / "roaming"
    home.mkdir()
    monkeypatch.setattr(paths, "ROAMING", home)
    monkeypatch.setattr(paths, "STATE_FILE", home / "state.json")
    monkeypatch.setattr(paths, "BACKUP_DIR", home / "backup")
    monkeypatch.setattr(paths, "data_dir", lambda pid: home / "plugin_data" / pid)
    return home


def _past_core(version="0.2.7", current="0.3.0", when="2027-01-01T00:00:00Z"):
    return read_feed(feed_dict(current, past={"core": [{"version": version, "base": "B1", "code": feed_dict()["core"]["code"],
                                                        "installer": feed_dict()["core"]["installer"]}]},
                               ended={"core": {version: when}}), "stable")


def test_choosing_an_old_core_pins_it_and_restores_its_settings(tmp_path, monkeypatch, roaming):
    u, calls = updater(tmp_path, version="0.3.0"), []
    monkeypatch.setattr(u, "_spawn", calls.append)
    u.note_start()
    saved = paths.BACKUP_DIR / "0.2.7-20260101-000000"
    saved.mkdir(parents=True)
    (saved / "state.json").write_text('{"theme": "old", "news": ["a"], "update": {"channel": "stable"}}')
    now = {"theme": "new", "news": ["a", "b"], "update": {"channel": "preview"}}
    paths.STATE_FILE.write_text(json.dumps(now))
    plan = u.plan_switch(_past_core().past["core"][0])
    u.finish_core(plan, pin=True, settings=u.core_settings("0.2.7"))
    assert json.loads(paths.STATE_FILE.read_text()) == {**now, "theme": "old"} and len(calls) == 1   # 系統と既読は今のもの
    back = updater(tmp_path, version="0.2.7")
    assert back.note_start() == {"switched_from": "0.3.0"} and back.pins == {"core": "0.2.7"}
    assert not back.plan_core(_past_core()).automatic

    monkeypatch.setattr(u, "_spawn", calls.append)          # 替わらなかったときは、設定も固定も元に戻る
    paths.STATE_FILE.write_text(json.dumps(now))
    u.status = {"last_run": "0.3.0"}
    monkeypatch.setattr(u, "version", "0.3.1")              # 控えの名前は秒までなので、重ならないようにする
    u.finish_core(plan, pin=True, settings=saved / "state.json")
    monkeypatch.setattr(u, "version", "0.3.2")
    same = updater(tmp_path, version="0.3.1")
    found = same.note_start()
    assert found["failed"] == "0.2.7" and found["state_reverted"] and not same.pins
    assert json.loads(paths.STATE_FILE.read_text()) == now

    u.status = {"last_run": "0.3.0"}
    monkeypatch.setattr(u, "_spawn", lambda argv: (_ for _ in ()).throw(OSError("x")))
    with pytest.raises(UpdateError):
        u.finish_core(plan, pin=True, settings=saved / "state.json")
    assert not u.pins and "attempted" not in u.status and json.loads(paths.STATE_FILE.read_text()) == now


def test_pins_end_with_the_limit_a_block_or_a_manual_change(tmp_path, monkeypatch):
    u = updater(tmp_path, version="0.2.7")
    feed = _past_core()
    t0 = feed.ended["core"]["0.2.7"]
    u.set_pin("core", "0.2.7")
    u.set_pin("mixer", "0.1.0")
    monkeypatch.setattr(u, "now", lambda: t0 + 179 * 86400)
    assert u.check_pins(feed) == [] and u.pins == {"core": "0.2.7"}          # 入っていないツールの固定は、黙って外す
    assert [(t, v, e.left) for t, v, e in u.old_pins(feed)] == [("core", "0.2.7", 1)] and u.old_pins(None)
    monkeypatch.setattr(u, "now", lambda: t0 + 180 * 86400)
    assert u.check_pins(feed) == ["core"] and not u.pins and u.plan_core(feed).automatic
    u.set_pin("core", "0.2.7")
    blocked = read_feed(feed_dict(blocked=[{"id": "core", "min": "0.2.0", "max": "0.2.9"}]), "stable")
    assert u.check_pins(blocked) == ["core"]


def test_tool_settings_come_back_with_the_old_version(tmp_path, server, monkeypatch, roaming):
    u, data = updater(tmp_path, server), paths.data_dir("heart_rate")

    def put(version, **kw):
        feed = _tool_feed(server, _plugin_zip(version=version, body=version), version)
        t = feed.tools["heart_rate"]
        u.install_tool(t, u.fetch_tool(t), **kw)
    put("0.2.0")
    data.mkdir(parents=True)
    (data / "c.json").write_text("for 0.2.0")
    put("0.3.0")
    (data / "c.json").write_text("for 0.3.0")
    u.set_pin("heart_rate", "0.3.0")
    assert u.plan_tools(_tool_feed(server, _plugin_zip(version="0.4.0"), "0.4.0")) == []       # 固定中は上げない
    place = bundled.place
    monkeypatch.setattr(bundled, "place", lambda *a, **kw: (_ for _ in ()).throw(OSError("in use")))
    with pytest.raises(UpdateError):
        put("0.2.0", settings=u.tool_settings("heart_rate", "0.2.0"))
    assert (data / "c.json").read_text() == "for 0.3.0" and u.installed_version("heart_rate") == "0.3.0"
    monkeypatch.setattr(bundled, "place", place)
    put("0.2.0", settings=u.tool_settings("heart_rate", "0.2.0"))
    assert (data / "c.json").read_text() == "for 0.2.0" and u.installed_version("heart_rate") == "0.2.0"
    assert (u.tool_settings("heart_rate", "0.3.0") / "c.json").read_text() == "for 0.3.0"
    assert sorted(p.name for p in data.parent.iterdir()) == ["heart_rate"]                     # 途中のものが残らない
    feed = read_feed(feed_dict(tools=[tool(version="0.3.0")], ended={"heart_rate": {"0.2.0": "2020-01-01T00:00:00Z"}}), "stable")
    u.prune_tool_backups(feed)
    assert u.tool_settings("heart_rate", "0.2.0") is None and u.tool_settings("heart_rate", "0.3.0")


def test_kept_tools_use_the_other_channel(tmp_path, server):
    key = Ed25519PrivateKey.generate()
    u = updater(tmp_path, server, keys={"k1": public(key)})
    server.files["/stable.json"] = envelope(feed_dict(), key)
    server.files["/preview.json"] = envelope({**feed_dict(tools=[tool()]), "channel": "preview"}, key)
    assert u.fetch_feed().kept == {}
    folder = u.plugins_dir / "heart_rate"
    folder.mkdir(parents=True)
    (folder / "plugin.toml").write_text('[plugin]\nid = "heart_rate"\nname = "x"\nversion = "0.1.0"\n')
    assert u.fetch_feed().kept == {"heart_rate": "preview"}
    server.files.clear()
    assert u.cached_feed().tools["heart_rate"].version == "0.2.0"
