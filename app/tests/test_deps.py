import hashlib
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

from core import deps, manifest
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


def _delivered() -> list[Path]:
    d = tomllib.loads((APP / "distribution.toml").read_text(encoding="utf-8"))
    return [APP / "plugins" / p for p in (*d["standard"], *d["additional"])]


@pytest.mark.parametrize("folder", _delivered(), ids=lambda p: p.name)
def test_delivered_tools_lock_every_dependency(folder):
    """配るツールは、必要な本体の版と、連れてくるものも含めた依存の版とハッシュを書く(plugin/10_dependencies.md §2.3)。"""
    m, req = load(folder), folder / "requirements.txt"
    assert m.min_core and m.error is None
    if not req.exists():
        assert m.lock is None
        return
    lines = [x for x in m.requirements_path.read_text(encoding="ascii").splitlines() if not x.startswith("#")]
    locked = dict(re.fullmatch(r"([a-z0-9-]+)==(\S+) --hash=sha256:[0-9a-f]{64}", x).groups() for x in lines)
    pins = {re.sub(r"[-_.]+", "-", n): v.split("==")[1] for f in (req, APP.parent / "installer" / "constraints.txt")
            for n, v in _pins(f).items()}
    wanted = {re.sub(r"[-_.]+", "-", n) for n in _pins(req)}
    assert wanted <= set(locked), "tools\\lock_deps.py を動かす"
    assert {n: v.split("+")[0] for n, v in locked.items()} == {n: pins.get(n) for n in locked}, "tools\\lock_deps.py を動かす"
    for w in folder.glob("wheels/*.whl"):                    # 自分で持っている wheel が、書いてあるハッシュと同じ
        assert hashlib.sha256(w.read_bytes()).hexdigest() in m.requirements_path.read_text(encoding="ascii")


def test_plugin_needs_a_new_enough_core(tmp_path, monkeypatch):
    f = tmp_path / "p" / "plugin.toml"
    f.parent.mkdir()
    monkeypatch.setattr(manifest, "core_version", lambda: "0.10.0")

    def error(value, extra=""):
        f.write_text(f'[plugin]\nid="p"\nname="p"\nversion="1.0.0"\nmin_core="{value}"\n[process]\nargs=[]\n{extra}', encoding="utf-8")
        e = load(f.parent).error
        return e and e.id
    assert error("0.9.0") is None and error("0.10.0") is None
    assert error("0.10.1") == "plugin.core_too_old"
    assert error("new") == error("0.1.0", '[dependencies]\nlock="none.txt"\n') == "plugin.manifest_invalid"


@pytest.mark.parametrize("req", [APP / "core" / "requirements.txt", *sorted(APP.glob("plugins/*/requirements.txt"))],
                         ids=lambda p: p.parent.name)
def test_requirements_are_pinned_like_the_dev_environment(req):
    """版を固定し、開発環境で確かめた版とそろえる(doc_v2/plugin/10_dependencies.md §2.1)。"""
    dev = _pins(APP.parent / "requirements-dev.txt")
    for name, line in _pins(req).items():
        assert "==" in line, f"{line}: 版が固定されていない"
        assert line.lower() == dev[name].lower()
