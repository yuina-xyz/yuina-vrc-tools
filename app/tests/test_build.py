"""ビルド(installer\\build.py)とインストーラー(setup.iss)。doc_v2/build/01_packaging.md §6・§7。"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core import APP_NAMES, DEV_MARK, deps, paths
from core.manifest import load
from core.winproc import SingleInstance

from test_updater import exes  # noqa: F401  起動用の exe と、起動されたことを書き残す身代わりの pythonw.exe

PROTOTYPE = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("yuina_build", PROTOTYPE / "installer" / "build.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


# ---- 部品 ----------------------------------------------------------------------
def test_base_id_depends_on_every_material():
    args = ["sha", {"a": "1", "b": "2"}, {"x.whl": "h"}, b"cs", "rules"]
    same = ["sha", {"b": "2", "a": "1"}, {"x.whl": "h"}, b"cs", "rules"]
    assert build.base_id(*args) == build.base_id(*same)
    for i, other in enumerate(["sha2", {"a": "1", "b": "3"}, {"x.whl": "h2"}, b"cs2", "rules2"]):
        assert build.base_id(*args[:i], other, *args[i + 1:]) != build.base_id(*args)


def test_unpinned_dependency_stops_the_build(tmp_path):
    f = tmp_path / "r.txt"
    f.write_text("Foo_Bar==1.0  # 説明\n\n# 注釈\n", encoding="utf-8")
    allowed = build.pins(f)
    build.check_pinned({"foo-bar": "1.0+local"}, allowed)
    for bad in ({"foo-bar": "1.1"}, {"other": "1.0"}):
        with pytest.raises(build.BuildError):
            build.check_pinned(bad, allowed)


def test_prune_keeps_only_listed_files(tmp_path):
    for n in ("keep.dll", "drop.dll", "resources/a.pak", "resources/a.debug.pak", "qml/x/y.qml"):
        (tmp_path / n).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / n).write_text("x")
    build.prune(tmp_path, ("keep.dll", "resources/*.pak"), ("*.debug.pak",))
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == ["keep.dll", "resources", "resources/a.pak"]


def test_vgamepad_wheel_has_no_driver_installer(tmp_path):
    sdist, top = tmp_path / "v.tar.gz", tmp_path / "vgamepad-0.1.0"
    for n in ("PKG-INFO", "LICENSE", "setup.py", "vgamepad/__init__.py", "vgamepad/win/install/x.msi"):
        (top / n).parent.mkdir(parents=True, exist_ok=True)
        (top / n).write_text("Metadata-Version: 2.1\nName: vgamepad\nVersion: 0.1.0\n" if n == "PKG-INFO" else "")
    with tarfile.open(sdist, "w:gz") as t:
        t.add(top, top.name)
    a = build.vgamepad_wheel(sdist, "0.1.0", tmp_path / "a")
    assert a.read_bytes() == build.vgamepad_wheel(sdist, "0.1.0", tmp_path / "b").read_bytes()     # 土台の番号が揺れない
    names = zipfile.ZipFile(a).namelist()
    assert "vgamepad/__init__.py" in names and not [n for n in names if n.endswith(".msi") or "setup.py" in n]
    # 利用者の PC と同じ入れ方で、requirements.txt の ==0.1.0 に合う
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--no-index",
                    "--find-links", str(a.parent), "--target", str(tmp_path / "t"), "vgamepad==0.1.0"], check=True)
    assert (tmp_path / "t" / "vgamepad" / "__init__.py").exists()


def test_bundled_wheels_come_first(tmp_path, monkeypatch):
    plugin = tmp_path / "p"
    (plugin / "wheels").mkdir(parents=True)
    (plugin / "plugin.toml").write_text('[plugin]\nid="p"\nname="p"\nversion="1.0.0"\n[process]\nargs=[]\n'
                                        '[dependencies]\nrequirements="requirements.txt"\n', encoding="utf-8")
    (plugin / "requirements.txt").write_text("x==1\n")
    monkeypatch.setattr(paths, "WHEELS_DIR", tmp_path / "base")
    calls, codes = [], []

    def run(argv, log, pid, failed="ERROR"):
        calls.append([str(a) for a in argv])
        return codes.pop(0), ""
    monkeypatch.setattr(deps, "_run", run)
    m, log = load(plugin), type("L", (), {"core": lambda *a: None})()

    codes[:] = [0]
    assert deps._install(m, m.requirements_path, log)[0] == 0
    assert "--no-index" in calls[0] and str(plugin / "wheels") in calls[0] and str(tmp_path / "base") not in calls[0]
    calls.clear()
    codes[:] = [1, 0]                                        # 足りなければ PyPI から
    assert deps._install(m, m.requirements_path, log)[0] == 0
    assert "--no-index" not in calls[1]


# ---- インストーラー ------------------------------------------------------------
APP_KEY = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\YuinaVrcTools-Trial_is1"
DEV_KEY = APP_KEY.replace("-Trial", "-Dev-Trial")


@pytest.fixture(scope="module")
def setup(tmp_path_factory, exes):                           # noqa: F811
    """中身がダミーで、別のアプリとして入る試験用のインストーラーを作る関数。"""
    entry = build.load_toml(build.HERE / "runtime.toml")["innosetup"]
    if not (build.CACHE / f"innosetup-{entry['version']}" / "ISCC.exe").exists():
        pytest.skip("Inno Setup がまだ無い(prototype\\build.ps1 を1回動かすと入る)")
    instance = SingleInstance()
    instance.release()
    if instance.already_running:
        pytest.skip("本体が動いている間は、インストーラーが入れ替えをしない")

    def make(version: str, body: str, *defines: str) -> Path:
        d = tmp_path_factory.mktemp("setup")
        stage = d / "stage"
        (stage / "app" / "core").mkdir(parents=True)
        (stage / "app" / "core" / "data").mkdir()
        (stage / "app" / "core" / "data" / "icon-dev.ico").write_bytes((PROTOTYPE / "app/core/data/icon-dev.ico").read_bytes())
        (stage / "app" / "core" / "main.py").write_text(body)
        (stage / "app" / "version.json").write_text(json.dumps({"version": version, "base": body}))
        (stage / "base" / "runtime" / "python").mkdir(parents=True)
        (stage / "base" / "base.json").write_text(json.dumps({"base": body}))
        (stage / "base" / "runtime" / "python" / "pythonw.exe").write_bytes((exes / "pythonw.exe").read_bytes())
        (stage / "YuinaVrcTools.exe").write_bytes((exes / "YuinaVrcTools.exe").read_bytes())
        build.run([build.inno(), "/Qp", "/DTrial", "/DFast", f"/DAppVersion={version}", f"/DStage={stage}", f"/DOutDir={d}",
                   *defines, build.HERE / "setup.iss"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return d / ("YuinaVrcTools-Dev-setup.exe" if "/DDev" in defines else "YuinaVrcTools-setup.exe")
    return make


def _wait(check, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.1)
    return False


def _folders(root: Path) -> list[str]:
    return sorted(d.name for d in root.iterdir() if d.is_dir())


@pytest.mark.slow
def test_installer(tmp_path, setup):
    root, home = tmp_path / "日本語 フォルダ", tmp_path / "home"
    env = {**os.environ, "YUINA_VRC_TOOLS_HOME": str(home)}
    v1, v2 = setup("0.1.0", "v1"), setup("0.2.0", "v2")
    started, main = root / "started.txt", root / "app" / "core" / "main.py"

    def install(exe, *args):
        log = tmp_path / "setup.log"
        return subprocess.run([str(exe), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/DIR={root}", f"/LOG={log}", *args],
                              env=env, timeout=90).returncode

    try:
        assert install(v1, "/MERGETASKS=!desktopicon") == 0
        assert main.read_text() == "v1" and _folders(root) == ["app", "base"]
        assert not started.exists()                          # 画面なしで入れただけなら起動しない
        (root / "app" / "removed_later.txt").write_text("x")

        # 使用中のファイルがあれば、何も変えずに前の版を起動する
        def kept_v1():
            assert _wait(started.exists) and _wait(lambda: started.read_text() == "v1")
            assert main.read_text() == "v1" and json.loads((root / "base" / "base.json").read_text())["base"] == "v1"
            assert _wait(lambda: _folders(root) == ["app", "base"]) and not (root / "YuinaVrcTools.exe.new").exists()
            started.unlink()
        with open(root / "app" / "removed_later.txt"):
            assert install(v2, "/WAITPID=999999") != 0
        kept_v1()
        # 展開している間に使われ始めたときも同じ
        with ThreadPoolExecutor() as pool:
            result = pool.submit(install, v2, "/WAITPID=999999", "/TESTPAUSE=2000")
            assert _wait((root / "YuinaVrcTools.exe.new").exists)
            with open(root / "app" / "removed_later.txt"):
                assert result.result() != 0
        kept_v1()

        # 更新: 本体の終了を待ってから入れ替え、起動する
        waiting = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(2)"])
        assert install(v2, f"/WAITPID={waiting.pid}") == 0
        assert waiting.poll() is not None
        assert _wait(started.exists) and _wait(lambda: started.read_text() == "v2")
        assert _folders(root) == ["app", "base"] and not (root / "app" / "removed_later.txt").exists()
        started.unlink()

        # アンインストール: 設定は既定で残り、選んだときだけ消える
        def uninstall(*args):
            subprocess.run([str(root / "unins000.exe"), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", *args], env=env,
                           timeout=60, check=True)
            assert _wait(lambda: not root.exists())
        for d in ("roaming", "local"):
            (home / d).mkdir(parents=True, exist_ok=True)
            (home / d / "keep.txt").write_text("x")
        uninstall()
        assert install(v2, "/MERGETASKS=!desktopicon") == 0  # 遅れて消えていないかも見るため、入れ直してから確かめる
        assert (home / "roaming" / "keep.txt").exists() and (home / "local" / "keep.txt").exists()
        uninstall("/DELETEDATA=1")
        # 設定が消えるのは、プログラムのフォルダが消えた少し後
        assert _wait(lambda: not (home / "roaming").exists() and not (home / "local").exists())
    finally:
        if (root / "unins000.exe").exists():
            subprocess.run([str(root / "unins000.exe"), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], env=env, timeout=60)
    assert subprocess.run(["reg", "query", APP_KEY], capture_output=True).returncode != 0


@pytest.mark.slow
def test_dev_installer_is_a_separate_app(tmp_path, setup):
    """開発用のインストーラーは、通常版と別のアプリとして入り、目印を置く。片方を消しても、もう片方に触れない。"""
    env = {**os.environ, "YUINA_VRC_TOOLS_HOME": str(tmp_path / "home")}
    normal, dev = tmp_path / "normal", tmp_path / "dev"
    quiet = ("/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART")

    def install(exe, root, *args):
        subprocess.run([str(exe), *quiet, f"/DIR={root}", *args], env=env, timeout=90, check=True)

    def registered(key):
        return subprocess.run(["reg", "query", key], capture_output=True).returncode == 0
    try:
        install(setup("0.1.0", "n1"), normal, "/MERGETASKS=!desktopicon")
        install(setup("0.2.0", "d1", "/DDev"), dev, "/MERGETASKS=!desktopicon")
        assert registered(APP_KEY) and registered(DEV_KEY)
        assert (dev / DEV_MARK).exists() and not (normal / DEV_MARK).exists()
        install(setup("0.3.0", "d2", "/DDev"), dev, "/WAITPID=999999")       # 更新しても目印が残る
        assert _wait((dev / "started.txt").exists)
        assert (dev / DEV_MARK).exists() and (dev / "app/core/main.py").read_text() == "d2"
        (dev / "started.txt").unlink()                       # 身代わりが書いたもの。残るとフォルダが消えない
        assert (normal / "app/core/main.py").read_text() == "n1"
        subprocess.run([str(dev / "unins000.exe"), *quiet], env=env, timeout=60, check=True)
        assert _wait(lambda: not dev.exists()) and not registered(DEV_KEY)
        assert (normal / "app/core/main.py").exists() and registered(APP_KEY)
    finally:
        for root in (normal, dev):
            if (root / "unins000.exe").exists():
                subprocess.run([str(root / "unins000.exe"), *quiet], env=env, timeout=60)


def test_edition_is_decided_by_the_mark(tmp_path):
    """同じコードが、目印の有無だけで名前と保存先を変える。"""
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "import core.paths as p, core.winproc as w\n"
            "print(p.ROAMING.name, p.LOCAL.name, p.ICON_FILE.name, w.APP_ID, w.MUTEX_NAME, sep='|')\n")
    shutil.copytree(PROTOTYPE / "app" / "core", tmp_path / "app" / "core", ignore=shutil.ignore_patterns("__pycache__"))
    env = {k: v for k, v in os.environ.items() if k != "YUINA_VRC_TOOLS_HOME"}

    def seen():
        return subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path / "app")], env=env, check=True,
                              capture_output=True, text=True).stdout.strip().split("|")
    normal = seen()
    (tmp_path / DEV_MARK).write_text("")
    dev = seen()
    assert normal[:4] == ["YuinaVrcTools", "YuinaVrcTools", "icon.ico", "yuina.YuinaVrcTools"]
    assert dev[:4] == ["YuinaVrcTools-Dev", "YuinaVrcTools-Dev", "icon-dev.ico", "yuina.YuinaVrcTools.Dev"]
    assert normal[4] == dev[4]                               # 同時には動かさない


def test_dev_only_plugin_runs_only_in_the_dev_app(tmp_path, monkeypatch):
    folder = tmp_path / "wip"
    folder.mkdir()
    toml = '[plugin]\nid = "wip"\nname = "W"\nversion = "0.1.0"\n{}[process]\nargs = ["main.py"]\n'
    (folder / "plugin.toml").write_text(toml.format("dev_only = true\n"))
    assert load(folder).error is None                        # 開発環境
    monkeypatch.setattr(paths, "installed", lambda: True)
    assert load(folder).error.id == "plugin.dev_only"        # 通常版
    monkeypatch.setattr("core.manifest.DEV", True)
    assert load(folder).error is None                        # 開発用のアプリ
    monkeypatch.setattr("core.manifest.DEV", False)
    (folder / "plugin.toml").write_text(toml.format(""))
    assert load(folder).error is None                        # 印の無いもの(ほかの人のプラグインなど)は関係ない


def test_public_tag_cannot_build_dev_only_tools():
    dist = build.load_toml(build.APP / "distribution.toml")
    with pytest.raises(build.BuildError, match="公開側では配らない"):
        build.tool_of_tag(f"tool-video_stream-v{build.bundled.version_text(build.APP / 'plugins' / 'video_stream')}", dist)


def test_edition_names_match_everywhere():
    iss = (PROTOTYPE / "installer" / "setup.iss").read_text(encoding="utf-8")
    cs = (PROTOTYPE / "launcher" / "YuinaVrcTools.cs").read_text(encoding="utf-8")
    assert all(f'#define Name "{n}"' in iss and f'"{n}"' in cs for n in APP_NAMES)
    assert (PROTOTYPE / "installer" / DEV_MARK).exists()
    assert f'Source: "{DEV_MARK}"' in iss and f'"{DEV_MARK}"' in cs
