"""公開用のリポジトリへの書き出し(doc_v2/build/05_distribution.md §2)と、リリースのタグ。"""
import re
import subprocess
import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP / "tools"))
sys.path.insert(0, str(APP.parent / "installer"))

import build  # noqa: E402
import export_public as ex  # noqa: E402

SITE = APP.parent / "site"
DIST = {"standard": ["mixer"], "additional": {"video_stream": ["dev"]}, "excluded": {"tools": ["dummy"]}}


def test_only_allowed_places_are_in_scope():
    ok = ["app/core/ui/x.py", "app/plugins/mixer/main.py", "app/plugins/video_stream/web/a.js", "app/plugins/_shared/a.py"]
    no = ["app/plugins/dummy/main.py", "server/app.py", "share/README.md", "README.md", "app/README.md", "app/new.txt",
          "app/tests/test_plugin_dummy.py"]
    assert ex.in_scope(ok + no, DIST) == sorted(ok)


def test_unlisted_file_is_reported():
    assert ex.list_problems(["a", "b"], ["b", "c"]) == ["一覧に無い: a", "一覧にあるが、無くなったか公開の範囲の外: c"]
    assert not ex.list_problems(["a"], ["a"])


@pytest.mark.parametrize("data", [
    b"-----BEGIN ENCRYPTED " + b"PRIVATE KEY-----", b"x C:\\Users" + b"\\someone\\dev", b"C:/cloud" + b"/x",
    ("D:\\Users" + "\\someone\\a.pdb").encode("utf-16-le"), b"me@" + b"icloud.com", b"image-share" + b"-t1.example",
    b"ghp_" + b"a" * 36])
def test_private_content_is_found(data):
    assert ex.content_problems("f", data)


def test_ordinary_content_passes():
    assert not ex.content_problems("installer/licenses/x.txt", b"someone@" + b"gmail.com")
    assert not ex.content_problems("f", rb"C:\Users\<name>\x %APPDATA% a@example.com C:\Users\Public\x")


def test_public_folder_is_overlaid():
    tree = ex.build_tree(["public/README.md", "app/a.py", ex.LICENSE], lambda n: n.encode())
    assert tree["README.md"] == b"public/README.md" and tree["LICENSE"] == ex.LICENSE.encode()
    with pytest.raises(ex.ExportError):
        ex.build_tree(["public/build.ps1", "build.ps1", ex.LICENSE], lambda n: b"")


def test_target_must_be_the_public_repository(tmp_path):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)
    git("init")
    git("remote", "add", "origin", "https://github.com/yuina-xyz/yuina-vrc-tools-dev.git")
    git("config", "user.email", "1+x@users.noreply.github.com")
    with pytest.raises(ex.ExportError, match="origin"):      # 開発用へは書き出さない
        ex.check_target(tmp_path)
    git("remote", "set-url", "origin", "https://github.com/yuina-xyz/yuina-vrc-tools.git")
    ex.check_target(tmp_path)
    git("config", "user.email", "me@example.com")
    with pytest.raises(ex.ExportError, match="匿名"):
        ex.check_target(tmp_path)
    git("config", "user.email", "1+x@users.noreply.github.com")
    (tmp_path / "left.txt").write_text("x")
    with pytest.raises(ex.ExportError, match="コミットしていない"):
        ex.check_target(tmp_path)


def test_site_goes_to_the_pages_branch_and_keeps_the_feed(tmp_path):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)
    git("init", "-b", "main")
    git("remote", "add", "origin", "https://github.com/yuina-xyz/yuina-vrc-tools.git")
    git("config", "user.email", "1+x@users.noreply.github.com")
    with pytest.raises(ex.ExportError, match="gh-pages"):
        ex.check_target(tmp_path, ex.PAGES_BRANCH)
    git("symbolic-ref", "HEAD", "refs/heads/gh-pages")
    ex.check_target(tmp_path, ex.PAGES_BRANCH)
    with pytest.raises(ex.ExportError, match="gh-pages"):    # コードを Pages へ書き出さない
        ex.check_target(tmp_path)
    (tmp_path / "feed/v1").mkdir(parents=True)
    (tmp_path / "feed/v1/stable.json").write_text("{}")
    (tmp_path / "old.html").write_text("x")
    git("add", "-A")
    ex.publish(tmp_path, {"index.html": b"1"}, keep=ex.FEED)
    assert (tmp_path / "feed/v1/stable.json").exists() and (tmp_path / "index.html").exists()
    assert not (tmp_path / "old.html").exists()


def test_unfilled_marks_stop_the_site():
    assert ex.site_problems({"index.html": b'<a href="{{BOOTH_URL}}">'}) and ex.site_problems({"feed/v1/stable.json": b""})
    assert not ex.site_problems({"index.html": b"ok", "style.css": b"a { b: c; }"})


@pytest.mark.skipif(not SITE.exists(), reason="ダウンロードページの原本は開発用のリポジトリだけにある")
def test_site_links_and_languages():
    pages = {n: (SITE / n).read_text(encoding="utf-8") for n in ("index.html", "en/index.html")}
    ids = {n: re.findall(r'\bid="([^"]+)"', t) for n, t in pages.items()}
    assert ids["index.html"] == ids["en/index.html"]         # 日英で同じ節がある
    outside = {n: re.findall(r'href="(https://github\.com/[^"]+)"', t) for n, t in pages.items()}
    assert outside["index.html"] == outside["en/index.html"]
    for n, t in pages.items():
        for link in re.findall(r'(?:href|src)="([^"]+)"', t):
            if link.startswith("#"):
                assert link[1:] in ids[n], link
            elif not link.startswith(("https://", "{{")):
                target = (SITE / n).parent / link
                assert target.is_file() or (target / "index.html").is_file(), link


def test_write_removes_what_is_no_longer_public(tmp_path):
    (tmp_path / "old.txt").write_text("x")
    ex.write_tree(tmp_path, {"a/b.txt": b"1"}, ["old.txt"])
    assert not (tmp_path / "old.txt").exists() and (tmp_path / "a/b.txt").read_bytes() == b"1"


def test_tag_must_match_the_version():
    dist = build.load_toml(APP / "distribution.toml")
    core = build.json.loads((APP / "version.json").read_text(encoding="utf-8"))["version"]
    tool = build.bundled.version_text(APP / "plugins" / "heart_rate")
    assert build.tool_of_tag(f"v{core}", dist) is None
    assert build.tool_of_tag(f"tool-heart_rate-v{tool}", dist) == "heart_rate"
    for bad in ("v99.0.0", "tool-heart_rate-v99.0.0", f"tool-dummy_notify-v{tool}", f"v{core}-dev", "main"):
        with pytest.raises(build.BuildError):
            build.tool_of_tag(bad, dist)
