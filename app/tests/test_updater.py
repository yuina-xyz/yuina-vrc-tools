"""更新の取得・検証・適用(doc_v2/core/16_updater.md)と、フィード作成(doc_v2/build/06_update_feed.md §4)。"""
import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_update_rules import envelope, feed_dict, public, tool

from core import bundled, paths
from core.applog import AppLog
from core.state import StateStore
from core.update_rules import FeedError, Package, plan_core, read_feed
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
    return make_zip({"core/main.py": "new", "version.json": json.dumps({"version": version, "base": base})})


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


def test_dev_channel_needs_unlocking(tmp_path):
    f = tmp_path / "state.json"
    for stored, want in (({"channel": "dev"}, "stable"), ({"channel": "dev", "dev_unlocked": True}, "dev"),
                         ({"channel": "preview"}, "preview"), ({"channel": "x"}, "stable"), (None, "stable")):
        f.write_text(json.dumps({"schema_version": 2, "update": stored}))
        s = StateStore(f)
        s.load()
        assert s.update["channel"] == want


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
    (tmp_path / "notes.json").write_text(json.dumps({"core": _texts(), "video_stream": _texts(), "mixer": _texts()}))

    def get(url):
        name = url.rsplit("/", 1)[1]
        if name.endswith("-setup.exe"):
            return b"setup"
        if name.endswith("-code.zip"):
            return _code_zip(url.split("/v")[-1].split("/")[0])
        pid, version = name[:-4].rsplit("-", 1)
        return make_zip({"plugin.toml": f'[plugin]\nid = "{pid}"\nname = "N"\nname_i18n = {{ ja = "名" }}\n'
                                        f'description = "D"\ndescription_i18n = {{ ja = "説" }}\nversion = "{version}"\n'})

    def run(channel, **kw):
        a = argparse.Namespace(**{**dict(channel=channel, site=tmp_path, key="k1", source=None, core=None, tool=[],
                                         min_core=None, remove_tool=[], notes=tmp_path / "notes.json", news=None,
                                         blocked=None), **kw})
        return publish_feed.make(a, keys, private, get)
    assert run("dev", core="0.2.0", tool=["video_stream=0.1.1", "mixer=0.1.1"])["serial"] == 1
    assert run("dev")["serial"] == 2
    promoted = run("stable", source="dev")
    assert [t["id"] for t in promoted["tools"]] == ["mixer"]                         # 開発者版だけのツールは載せない
    feed = read_feed(publish_feed.verify((tmp_path / "feed/v1/stable.json").read_bytes(), keys), "stable")
    assert feed.core.version == "0.2.0" and feed.core.base == "B1"
    before = (tmp_path / "feed/v1/stable.json").read_bytes()
    for bad in (dict(core="0.1.0"), dict(core="0.3.0"), dict(tool=["video_stream=0.1.1"])):
        with pytest.raises(publish_feed.PublishError):       # 版が下がる・開発者版より新しい・配らない系統
            run("stable", **bad)
    (tmp_path / "blocked.json").write_text(json.dumps([{"id": "core", "min": "0.1.0", "max": "0.2.0", "reason": _texts()}]))
    with pytest.raises(publish_feed.PublishError):           # 逃げ先が無い
        run("stable", blocked=tmp_path / "blocked.json")
    (tmp_path / "news.json").write_text(json.dumps([{"date": "2027-01-01", "title": {"ja": "x"}, "body": _texts()}]))
    with pytest.raises(publish_feed.PublishError):           # 英語が無い
        run("stable", news=tmp_path / "news.json")
    assert (tmp_path / "feed/v1/stable.json").read_bytes() == before
