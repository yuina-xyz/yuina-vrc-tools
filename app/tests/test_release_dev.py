"""開発版を出す道具(doc_v2/build/05_distribution.md §5.3)と、開発版の鍵(doc_v2/build/06_update_feed.md §1)。"""
import argparse
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_update_rules import public

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import key_store  # noqa: E402
import publish_feed  # noqa: E402
import release_dev as R  # noqa: E402

from core.update_rules import DEV_CHANNEL, verify  # noqa: E402


def _zip(files: dict) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for k, v in files.items():
            z.writestr(k, v)
    return b.getvalue()


def _tool(pid, version, code) -> dict:
    return {"plugin.toml": f'[plugin]\nid = "{pid}"\nname = "x"\nversion = "{version}"\nmin_core = "0.1.0"\n', "main.py": code,
            "changes.json": json.dumps([{"version": version, "en-GB": "x", "ja": "x"}])}


def _code(**kw) -> bytes:
    return _zip({f"plugins_bundled/{pid}/{name}": body for pid, spec in kw.items() for name, body in _tool(pid, *spec).items()})


def _tools(**kw) -> dict:
    return R.tool_state(_code(**kw), [])


def test_changed_tools_need_a_new_version():
    old = _tools(a=("0.1.0", "x"), b=("0.1.0", "x"), c=("0.1.0", "x"), d=("0.1.0", "x"))
    lines, bad = R.compare_tools(old, _tools(a=("0.1.0", "x"), b=("0.1.1", "y"), c=("0.1.0", "y"), e=("0.1.0", "x")))
    assert lines == ["b 0.1.0 → 0.1.1", "c 0.1.0 → 0.1.0", "d(無くなる)", "e 0.1.0(追加)"]
    assert len(bad) == 1 and bad[0].startswith("c ")


def test_tool_zips_win_over_the_bundled_copies():
    """本体を出した後にツールだけを出していれば、そちらと比べる。圧縮の違いは見ない。"""
    code = _code(a=("0.1.0", "x"), b=("0.1.0", "x"))
    assert R.tool_state(code, [_zip(_tool("b", "0.1.0", "x"))]) == R.tool_state(code, [])
    assert R.tool_state(code, [_zip(_tool("b", "0.1.1", "y")), _zip(_tool("c", "0.1.0", "z"))]) == _tools(
        a=("0.1.0", "x"), b=("0.1.1", "y"), c=("0.1.0", "z"))


def test_core_content_ignores_tools_and_build_time():
    def code(core, tool, build):
        return _zip({"core/main.py": core, "plugins_bundled/a/main.py": tool, "version.json": build})
    assert R.core_content(code("1", "1", "1")) == R.core_content(code("1", "2", "2")) != R.core_content(code("2", "1", "1"))


def test_handoff_titles():
    text = "## 書き方\n### <作業の題名>\n## 進行中の作業\n\n"
    assert R.in_progress(text + "なし\n") == []
    assert R.in_progress(text + "### 片付け(更新: 2027-01-01)\n- x\n") == ["片付け(更新: 2027-01-01)"]


def _git(folder, *args):
    subprocess.run(["git", "-C", str(folder), *args], check=True, capture_output=True)


def test_nothing_is_pushed_until_publish(tmp_path):
    seed, remote = tmp_path / "seed", tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    for k, v in (("user.name", "yuina"), ("user.email", "1+yuina@users.noreply.github.com")):
        _git(seed, "config", k, v)
    (seed / "a.txt").write_text("1")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "1")
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(remote))
    work = tmp_path / "work"
    for _ in range(2):                                       # 取り直せる
        R.clone("main", work, str(remote))
    assert R.commit(work, "same")["base"] == R.git(work, "rev-parse", "HEAD")        # 変わっていなければコミットしない
    (work / "a.txt").write_text("2")
    plan = R.commit(work, "2")
    assert R.git(remote, "rev-parse", "main") == plan["base"] != plan["head"]
    R.push(work, "main", plan)
    assert R.git(remote, "rev-parse", "main") == plan["head"]
    R.push(work, "main", plan)                               # やり直しても困らない

    (work / "a.txt").write_text("3")
    late = R.commit(work, "3")
    R.clone("main", tmp_path / "other", str(remote))
    (tmp_path / "other" / "b.txt").write_text("x")
    R.push(tmp_path / "other", "main", R.commit(tmp_path / "other", "x"))
    with pytest.raises(R.ReleaseError, match="変わっている"):    # 準備の後に、ほかの PC から公開された
        R.push(work, "main", late)

    _git(seed, "config", "user.email", "someone@example.com")
    _git(seed, "commit", "-q", "--allow-empty", "-m", "x")
    with pytest.raises(R.ReleaseError, match="匿名用"):
        R.clone("main", work, str(seed))


def test_publish_needs_the_prepared_version(tmp_path, monkeypatch):
    monkeypatch.setattr(R, "PLAN", tmp_path / "plan.json")
    monkeypatch.setattr(R, "push", lambda *a: pytest.fail("公開してはいけない"))
    with pytest.raises(R.ReleaseError, match="先に prepare"):
        R.publish(argparse.Namespace(name="0.3.0"))
    R.PLAN.write_text(json.dumps({"name": "0.3.0"}))
    with pytest.raises(R.ReleaseError, match="0.3.0"):
        R.publish(argparse.Namespace(name="0.3.1"))


def test_dev_key_is_kept_on_this_pc(tmp_path, monkeypatch):
    pytest.importorskip("win32crypt")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    with pytest.raises(key_store.KeyStoreError, match="importkey"):
        key_store.load("d1")
    key = Ed25519PrivateKey.generate()
    path = key_store.save("d1", key)
    assert key.private_bytes_raw() not in path.read_bytes()
    assert public(key_store.load("d1")) == public(key)
    path.write_bytes(b"broken")
    with pytest.raises(key_store.KeyStoreError):
        key_store.load("d1")
    with pytest.raises(publish_feed.PublishError):           # 通常版の鍵は、必ずファイルとパスフレーズで開く
        publish_feed.signing_key(argparse.Namespace(key="k1", key_file=None))


def test_dev_key_signs_only_after_the_published_version_knows_it(tmp_path):
    keys_file = tmp_path / "keys.json"
    keys_file.write_text('{"k1": "", "d1": ""}')
    k1 = publish_feed.keygen("k1", tmp_path / "k1.pem", "p", keys_file)
    publish_feed.keygen("d1", tmp_path / "old.pem", "p", keys_file)
    d1 = publish_feed.keygen("d1", tmp_path / "d1.pem", "p", keys_file, replace=True)     # 漏れたときは作り直せる
    with pytest.raises(publish_feed.PublishError):
        publish_feed.keygen("k1", tmp_path / "k1b.pem", "p", keys_file, replace=True)
    keys = json.loads(keys_file.read_text())

    def make(version, key, private, known):
        f = tmp_path / f"{version}.zip"
        notes = json.dumps([{"version": version, "en-GB": "x", "ja": "x"}])
        f.write_bytes(_zip({"version.json": json.dumps({"version": version, "base": "B", "commit": "a", "dev": True}),
                            "plugins_bundled/a/plugin.toml": '[plugin]\nversion = "0.1.0"\n', publish_feed.CORE_CHANGES: notes,
                            publish_feed.KEYS_IN_ZIP: json.dumps(keys if known else {"k1": keys["k1"]})}))
        return publish_feed.make(argparse.Namespace(
            channel=DEV_CHANNEL, site=tmp_path, key=key, source=None, core=None, tool=[], tool_zip=[], retire=[], hand_over=[], block=[], unblock=[], reason=None,
            news=None, remove_news=[], blocked=None, zip=f, warn_days=None, stop_days=None, custom_stop=None, custom_resume=False), keys, private)
    make("0.3.0", "k1", k1, known=False)
    with pytest.raises(publish_feed.PublishError, match="知らない"):
        make("0.3.1", "d1", d1, known=True)
    make("0.3.1", "k1", k1, known=True)
    with pytest.raises(publish_feed.PublishError, match="入っていない"):
        make("0.3.2", "d1", d1, known=False)
    make("0.3.2", "d1", d1, known=True)
    assert verify((tmp_path / f"feed/v1/{DEV_CHANNEL}.json").read_bytes(), keys)["core"]["version"] == "0.3.2"
