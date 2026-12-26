import os
import re
import subprocess
from pathlib import Path

import pytest

from core import deps
from core.manifest import load

TAR = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"


class NullLog:
    def core(self, *_args):
        pass


class Prog:
    id = "tool"


def _plugin(tmp_path, archive):
    d = tmp_path / "p"
    d.mkdir()
    (d / "plugin.toml").write_text(
        '[plugin]\nid="p"\nname="p"\nversion="1.0.0"\n[process]\nargs=[]\n'
        '[[external_programs]]\nid="tool"\nurl="https://example.com/tool.x"\nsha256="AB"\narchive="%s"\n' % archive,
        encoding="utf-8")
    return load(d)


def test_manifest_accepts_7z(tmp_path):
    m = _plugin(tmp_path, "7z")
    assert m.error is None
    assert m.external_programs[0].archive == "7z"


def test_manifest_rejects_unknown_archive(tmp_path):
    assert _plugin(tmp_path, "rar").error.id == "plugin.manifest_invalid"


def _make_7z(tmp_path) -> Path:
    src = tmp_path / "src"
    (src / "doc").mkdir(parents=True)
    (src / "tool.exe").write_bytes(b"MZ" + bytes(100))
    (src / "doc" / "readme.txt").write_text("hi", encoding="utf-8")
    archive = tmp_path / ".tool.download"
    r = subprocess.run([str(TAR), "-a", "--format", "7zip", "-cf", str(archive), "-C", str(src), "."],
                       capture_output=True)
    if r.returncode != 0:
        pytest.skip("この Windows の tar.exe は 7z を扱えない")
    return archive


def test_extract_7z(tmp_path):
    archive = _make_7z(tmp_path)
    dest = tmp_path / "bin"
    dest.mkdir()
    deps._extract_7z(Prog(), archive, dest, NullLog(), "p")
    assert (dest / "tool.exe").read_bytes()[:2] == b"MZ"
    assert (dest / "doc" / "readme.txt").read_text(encoding="utf-8") == "hi"


def test_extract_7z_failure_reports_message(tmp_path):
    archive = tmp_path / ".tool.download"
    archive.write_bytes(b"not an archive")
    dest = tmp_path / "bin"
    dest.mkdir()
    with pytest.raises(deps.PrepareError) as e:
        deps._extract_7z(Prog(), archive, dest, NullLog(), "p")
    assert e.value.msg.id == "deps.extract_failed"
    assert not archive.exists()


def _pins(path: Path) -> dict:
    lines = (x.split("#")[0].strip() for x in path.read_text(encoding="utf-8").splitlines())
    return {re.split(r"[=<>!~]", x)[0].lower(): x for x in lines if x}


APP = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("req", [APP / "core" / "requirements.txt", *sorted(APP.glob("plugins/*/requirements.txt"))],
                         ids=lambda p: p.parent.name)
def test_requirements_are_pinned_like_the_dev_environment(req):
    """版を固定し、開発環境で確かめた版とそろえる(doc_v2/plugin/10_dependencies.md §2.1)。"""
    dev = _pins(APP.parent / "requirements-dev.txt")
    for name, line in _pins(req).items():
        assert "==" in line, f"{line}: 版が固定されていない"
        assert line.lower() == dev[name].lower()
