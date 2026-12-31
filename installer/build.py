"""インストーラー・コードの zip・ツールの zip を dist\\ に作る(doc_v2/build/01_packaging.md §6)。

    python src\\installer\\build.py [--clean] [--fast] [--tool <id> | --dev [--code-only]]

--dev は開発用のアプリ(05_distribution.md §3.1)。インストーラーは公開側に置かないので、GitHub Actions では作らない。
--code-only は、更新用の zip だけを作る。

dist\\cache\\ に取得したもの、dist\\stage\\ にインストール後と同じ並びのフォルダを置く。
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
import zipfile
from base64 import urlsafe_b64encode
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parent
APP = SRC / "app"
DIST = (SRC.parent if (SRC.parent / "doc_v2").is_dir() else SRC) / "dist"      # 公開側は一番上が src\ の中身
CACHE = DIST / "cache"
STAGE = DIST / "stage"
LAUNCHER = SRC / "launcher"
ICON = APP / "core" / "data" / "icon.ico"
CONSTRAINTS = HERE / "constraints.txt"
CORE_REQUIREMENTS = APP / "core" / "requirements.txt"
sys.path.insert(0, str(APP))

from core import bundled  # noqa: E402

# 土台から削る規則。変えると土台の番号も変わる(§2.1)
# PySide6 は、本体が使う Qt の部品とその依存だけを残す。QtWebEngine が要る DLL は import 表からたどったもの
KEEP_PYSIDE6 = (
    "__init__.py", "_config.py", "_git_pyside_version.py", "support/*", "pyside6.abi3.dll", "msvcp140*.dll", "vcruntime140*.dll",
    *(f"Qt{x}.pyd" for x in ("Core", "Gui", "Widgets", "Network", "PrintSupport", "WebChannel", "WebEngineCore",
                             "WebEngineWidgets")),
    *(f"Qt6{x}.dll" for x in ("Core", "Gui", "Widgets", "Network", "OpenGL", "Positioning", "PrintSupport", "Qml", "QmlMeta",
                              "QmlModels", "QmlWorkerScript", "Quick", "QuickWidgets", "Svg", "WebChannel",
                              "WebEngineCore", "WebEngineWidgets")),
    "QtWebEngineProcess.exe",
    "plugins/platforms/qwindows.dll", "plugins/platforms/qoffscreen.dll", "plugins/styles/*",
    "plugins/iconengines/*", "plugins/imageformats/q[gijsw]*.dll", "plugins/tls/*", "plugins/networkinformation/*",
    "resources/*.pak", "resources/icudtl.dat", "resources/v8_context_snapshot.bin",
    "translations/qtwebengine_locales/en-US.pak", "translations/qtwebengine_locales/en-GB.pak",
    "translations/qtwebengine_locales/ja.pak",
)
DROP_PYSIDE6 = ("*.debug.pak",)
# ランタイムのフォルダからの相対パス
DROP_RUNTIME = ("Scripts", "include", "libs", "Lib/idlelib", "Lib/turtledemo", "Lib/site-packages/pip",
                "Lib/site-packages/pip-*.dist-info", "Lib/site-packages/PyWin32.chm", "Lib/site-packages/pythonwin",
                "Lib/site-packages/adodbapi", "Lib/site-packages/isapi", "Lib/site-packages/shiboken6/include",
                "Lib/site-packages/shiboken6/lib")

# wheel にライセンス文が入っていない、または使わない方の文しか無いもの → licenses\ のファイル
LICENSES = {"pyside6": ("LGPL-3.0", "GPL-3.0", "qt-notice", "qt-third-party"), "python-osc": ("python_osc",)}
IN_PYSIDE6 = ("pyside6-essentials", "pyside6-addons", "shiboken6")       # pyside6 にまとめて置く
# パッケージの中の、ほかの人の DLL の分。パッケージ自身の文に足す
MORE_LICENSES = {"openvr": ("openvr-sdk",), "vgamepad": ("ViGEmClient",)}
SOURCE = "https://github.com/yuina-xyz/yuina-vrc-tools/tree/{tag}"
ZIP_TIME = (2020, 1, 1, 0, 0, 0)         # 中身が同じなら zip も同じになるように固定する


class BuildError(Exception):
    pass


def say(text: str) -> None:
    print(text, flush=True)


def load_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def run(argv: list, **kw) -> None:
    r = subprocess.run([str(a) for a in argv], **kw)
    if r.returncode != 0:
        said = (r.stdout or b"")[-2000:].decode("mbcs", "replace").strip()       # 出力を受け取って呼んだときだけある
        raise BuildError(f"失敗しました (終了コード {r.returncode}): {' '.join(str(a) for a in argv)}" + (f"\n{said}" if said else ""))


def pip(runtime: Path, *args) -> None:
    """同梱ランタイム向けに pip を動かす。開発機の pip の設定は使わない。"""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("PIP_", "PYTHON"))}
    run([sys.executable, "-m", "pip", "--python", runtime / "python.exe", "--quiet", "--disable-pip-version-check", *args],
        env={**env, "PIP_CONFIG_FILE": "nul", "PYTHONNOUSERSITE": "1"})


def fetch(entry: dict) -> Path:
    """取得して検証する。検証済みのものは使い回す。"""
    dest = CACHE / urllib.request.unquote(entry["url"].rsplit("/", 1)[1])
    if dest.exists() and sha256(dest) == entry["sha256"]:
        return dest
    say(f"取得: {dest.name}")
    CACHE.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    with urllib.request.urlopen(entry["url"], timeout=60) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f)
    if sha256(part) != entry["sha256"]:
        part.unlink()
        raise BuildError(f"{dest.name} の sha256 が runtime.toml と違う")
    os.replace(part, dest)
    return dest


# ---- 版の固定 ------------------------------------------------------------------
def pins(*files: Path) -> dict[str, str]:
    out = {}
    for f in files:
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if line:
                name, _, version = line.partition("==")
                out[norm(name)] = version.strip()
    return out


def check_pinned(found: dict[str, str], allowed: dict[str, str]) -> None:
    """入ったものがすべて、書いてある版か。ローカル版(+以降)は見ない。"""
    bad = [f"{n}=={v}" for n, v in sorted(found.items()) if allowed.get(n) != v.split("+")[0]]
    if bad:
        raise BuildError("版を固定していない依存が入った。constraints.txt に足す: " + ", ".join(bad))


def wheel_versions(folder: Path) -> dict[str, str]:
    return {norm(f.name.split("-")[0]): f.name.split("-")[1] for f in folder.glob("*.whl")}


# ---- 土台 ----------------------------------------------------------------------
def rules_text() -> str:
    return json.dumps([KEEP_PYSIDE6, DROP_PYSIDE6, DROP_RUNTIME])


def base_id(python_sha: str, packages: dict[str, str], wheels: dict[str, str], launcher: bytes, rules: str) -> str:
    """土台の番号(01_packaging.md §2.1)。できあがったフォルダではなく、材料から計算する。"""
    text = json.dumps([python_sha, sorted(packages.items()), sorted(wheels.items()),
                       hashlib.sha256(launcher).hexdigest(), rules])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def tool_requirements(ids: list[str]) -> list[Path]:
    return [f for i in ids if (f := APP / "plugins" / i / "requirements.txt").exists()]


def inputs_key(standard: list[str]) -> str:
    """土台の材料になるファイルが前回と同じかを見る値。"""
    h = hashlib.sha256()
    for f in (Path(__file__), HERE / "runtime.toml", CONSTRAINTS, CORE_REQUIREMENTS, LAUNCHER / "YuinaVrcTools.cs",
              LAUNCHER / "build.ps1", ICON, *tool_requirements(standard)):
        h.update(f.name.encode() + b"\0" + f.read_bytes() + b"\0")
    return h.hexdigest()


def prune(root: Path, keep: tuple = ("*",), drop: tuple = ()) -> None:
    """root の中のファイルを、keep に合い drop に合わないものだけにする。空になったフォルダも消す。"""
    for f in [p for p in root.rglob("*") if p.is_file()]:
        rel = f.relative_to(root).as_posix()
        if not any(fnmatch.fnmatch(rel, k) for k in keep) or any(fnmatch.fnmatch(rel, d) for d in drop):
            f.unlink()
    for d in sorted((p for p in root.rglob("*") if p.is_dir()), reverse=True):
        if not any(d.iterdir()):
            d.rmdir()


def write_zip(dest: Path, files: dict[str, bytes | Path]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w") as z:
        for name in sorted(files):
            data = files[name]
            info = zipfile.ZipInfo(name, ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data if isinstance(data, bytes) else data.read_bytes())


def vgamepad_wheel(sdist: Path, version: str, dest_dir: Path) -> Path:
    """setup.py を動かさずに wheel を組み立てる。ドライバーのインストーラー(msi)は入れない(01_packaging.md §7.2)。"""
    local = f"{version}+nodriver"
    info = f"vgamepad-{local}.dist-info"
    files: dict[str, bytes] = {}
    with tarfile.open(sdist) as t:
        top = f"vgamepad-{version}/"
        for m in t.getmembers():
            name = m.name.removeprefix(top)
            if m.isfile() and name.startswith("vgamepad/") and not name.endswith(".msi"):
                files[name] = t.extractfile(m).read()
        meta = t.extractfile(top + "PKG-INFO").read().decode("utf-8")
        files[f"{info}/LICENSE"] = t.extractfile(top + "LICENSE").read()
    files[f"{info}/METADATA"] = re.sub(r"(?m)^Version: .*$", f"Version: {local}", meta, count=1).encode("utf-8")
    files[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: yuina-vrc-tools\nRoot-Is-Purelib: true\nTag: py3-none-win_amd64\n"
    record = "".join(f"{n},sha256={urlsafe_b64encode(hashlib.sha256(d).digest()).rstrip(b'=').decode()},{len(d)}\n"
                     for n, d in sorted(files.items()))
    files[f"{info}/RECORD"] = (record + f"{info}/RECORD,,\n").encode()
    dest = dest_dir / f"vgamepad-{local}-py3-none-win_amd64.whl"
    write_zip(dest, files)
    return dest


def collect_wheels(runtime: Path, requirements: list[Path], dest: Path, sources: dict) -> None:
    """requirements と、それが連れてくる依存の wheel を dest へ集める。"""
    if not requirements:
        return
    dest.mkdir(parents=True, exist_ok=True)
    allowed = pins(CONSTRAINTS, *requirements)
    if "vgamepad" in allowed:
        # 圧縮の結果は Python に入っている zlib で変わり、土台の番号まで変わる。作る PC によらないよう、同梱用の Python で組み立てる
        code = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import build\n"
                "build.vgamepad_wheel(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))")
        run([runtime / "python.exe", "-E", "-s", "-B", "-c", code, HERE, fetch(sources["vgamepad"]),
             sources["vgamepad"]["version"], dest])
    pip(runtime, "download", "--only-binary=:all:", "--find-links", dest, "--dest", dest, "-c", CONSTRAINTS,
        *(x for f in requirements for x in ("-r", f)))
    check_pinned(wheel_versions(dest), allowed)


def build_base(standard: list[str], clean: bool) -> dict:
    """dist\\stage\\base と起動用の exe。材料が同じなら前回のものを使う。"""
    final, key = STAGE / "base", inputs_key(standard)
    try:
        info = json.loads((final / "base.json").read_text(encoding="utf-8"))
        if not clean and info["inputs"] == key and (STAGE / "YuinaVrcTools.exe").exists():
            say("土台: 前回のものを使う")
            return info
    except (OSError, ValueError, KeyError):
        pass
    say("土台: 作る")
    sources = load_toml(HERE / "runtime.toml")
    archive = fetch(sources["python"])
    tmp = STAGE / "base.tmp"
    for d in (tmp, final):
        if d.exists():
            shutil.rmtree(d)
    (tmp / "runtime").mkdir(parents=True)
    with tarfile.open(archive) as t:
        t.extractall(tmp / "runtime", filter="data")
    runtime = tmp / "runtime" / "python"
    site = runtime / "Lib" / "site-packages"
    say("  本体の依存を入れる")
    pip(runtime, "install", "--only-binary=:all:", "--no-compile", "-c", CONSTRAINTS, "-r", CORE_REQUIREMENTS)
    packages = {norm(d.name): d.version for d in importlib.metadata.distributions(path=[str(site)])}
    packages.pop("pip", None)
    check_pinned(packages, pins(CORE_REQUIREMENTS, CONSTRAINTS))
    say("  標準ツールの依存を集める")
    collect_wheels(runtime, tool_requirements(standard), tmp / "wheels", sources)
    for pattern in DROP_RUNTIME:
        for p in runtime.glob(pattern):
            shutil.rmtree(p) if p.is_dir() else p.unlink()
    for cache in list(runtime.rglob("__pycache__")):
        shutil.rmtree(cache)
    prune(site / "PySide6", KEEP_PYSIDE6, DROP_PYSIDE6)
    say("  起動用の exe を作る")
    run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", LAUNCHER / "build.ps1",
         "-Out", STAGE / "YuinaVrcTools.exe"], stdout=subprocess.DEVNULL)
    info = {"base": base_id(sources["python"]["sha256"], packages, {f.name: sha256(f) for f in (tmp / "wheels").glob("*.whl")},
                            (LAUNCHER / "YuinaVrcTools.cs").read_bytes() + ICON.read_bytes(), rules_text()),
            "inputs": key}
    (tmp / "base.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    tmp.rename(final)
    return info


# ---- コード --------------------------------------------------------------------
def _license_name(name: str) -> bool:
    return any(k in name.rsplit("/", 1)[-1].lower() for k in ("licen", "copying", "notice", "authors"))


def collect_licenses(base: Path, dest: Path) -> None:
    """同梱する Python・パッケージ・wheel のライセンス文を、パッケージごとのフォルダへ集める。"""
    runtime = base / "runtime" / "python"
    texts: dict[str, dict[str, bytes]] = {"python": {"LICENSE.txt": (runtime / "LICENSE.txt").read_bytes()}}
    for d in importlib.metadata.distributions(path=[str(runtime / "Lib" / "site-packages")]):
        files = [(f.as_posix(), Path(f.locate())) for f in d.files or [] if ".dist-info/" in f.as_posix()]
        texts[norm(d.name)] = {n.split(".dist-info/", 1)[1]: p.read_bytes() for n, p in files if _license_name(n) and p.is_file()}
    for name in IN_PYSIDE6:
        texts.pop(name)
    for f in ("qt-notice.txt", "qt-third-party.txt"):    # PySide6 を上げたのに、文を作り直していない
        wanted = pins(CORE_REQUIREMENTS)["pyside6"]
        if wanted not in (HERE / "licenses" / f).read_text(encoding="utf-8"):
            raise BuildError(f"licenses\\{f} が PySide6 {wanted} のものではない")
    write_licenses({**texts, **wheel_licenses(base / "wheels")}, dest)


def wheel_licenses(folder: Path) -> dict[str, dict[str, bytes]]:
    texts = {}
    for w in sorted(folder.glob("*.whl")):
        with zipfile.ZipFile(w) as z:
            texts[norm(w.name.split("-")[0])] = {n.split(".dist-info/", 1)[1]: z.read(n) for n in z.namelist()
                                                 if ".dist-info/" in n and not n.endswith("/") and _license_name(n)}
    return texts


def write_licenses(texts: dict[str, dict[str, bytes]], dest: Path) -> None:
    def ours(names):
        return {f"{x}.txt": (HERE / "licenses" / f"{x}.txt").read_bytes() for x in names}
    for name in texts:
        if name in LICENSES:
            texts[name] = ours(LICENSES[name])
        texts[name].update(ours(MORE_LICENSES.get(name, ())))
    missing = [n for n, files in texts.items() if not files]
    if missing:
        raise BuildError("ライセンス文が見つからない。installer\\licenses\\ に置いて LICENSES に足す: " + ", ".join(missing))
    for name, files in texts.items():
        for rel, data in files.items():
            f = dest / name / rel.removeprefix("licenses/")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)


def write_own_license(dest: Path, tag: str) -> None:
    """このソフト自身のライセンスと、対応するソースの場所(05_distribution.md §2.1)。"""
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "LICENSE.txt").write_bytes((HERE / "licenses" / "GPL-3.0.txt").read_bytes())
    (dest / "SOURCE.txt").write_text(f"Yuina VRC tools. Copyright (C) 2026 yuina. Licensed under the GPL-3.0.\n"
                                     f"Source code: {SOURCE.format(tag=tag)}\n", encoding="utf-8")


def git(*args) -> str:
    r = subprocess.run(["git", "-C", str(SRC), *args], capture_output=True, text=True, encoding="utf-8")
    return r.stdout.strip() if r.returncode == 0 else ""


def build_app(tools: list[str], base: dict, dev: bool = False) -> str:
    """dist\\stage\\app と、小さい更新用の zip。版を返す。"""
    version = json.loads((APP / "version.json").read_text(encoding="utf-8"))["version"]
    say(f"コード: {version}")
    app = STAGE / "app"
    if app.exists():
        shutil.rmtree(app)
    shutil.copytree(APP / "core", app / "core", ignore=bundled.ignore_for(APP / "core"))
    for pid in tools:
        src = APP / "plugins" / pid
        shutil.copytree(src, app / "plugins_bundled" / pid, ignore=bundled.ignore_for(src))
    collect_licenses(STAGE / "base", app / "LICENSE")
    write_own_license(app / "LICENSE" / "yuina-vrc-tools", "main" if dev else f"v{version}")      # 開発用の版は、公開側にタグが無い
    commit = git("rev-parse", "--short=12", "HEAD")
    if commit and git("status", "--porcelain"):
        commit += "-dirty"
        say("  注意: コミットしていない変更が入っている")
    info = {"version": version, "build": datetime.now().strftime("%Y-%m-%d %H:%M"), "commit": commit, "base": base["base"],
            **({"dev": True} if dev else {})}
    (app / "version.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    write_zip(code_zip(dev), {f.relative_to(app).as_posix(): f for f in app.rglob("*") if f.is_file()})
    return version


def code_zip(dev: bool) -> Path:
    return DIST / ("YuinaVrcTools-Dev-code.zip" if dev else "YuinaVrcTools-code.zip")


def check_runtime() -> None:
    """削りすぎていないか。本体が使うものを、同梱ランタイムだけで読み込む。"""
    code = ("import sys; sys.path.insert(0, sys.argv[1])\n"
            "import PySide6.QtWebEngineWidgets, PySide6.QtWidgets, ensurepip, venv, ssl, sqlite3\n"
            "import core.winproc, core.updater, core.deps, core.ui.window\n"
            "from cryptography.hazmat.primitives.asymmetric import ed25519\n")
    run([STAGE / "base" / "runtime" / "python" / "python.exe", "-E", "-s", "-B", "-c", code, STAGE / "app"])


# ---- インストーラー ------------------------------------------------------------
def inno() -> Path:
    entry = load_toml(HERE / "runtime.toml")["innosetup"]
    folder = CACHE / f"innosetup-{entry['version']}"
    if not (folder / "ISCC.exe").exists():
        # /PORTABLE=1 はファイルを置くだけで、レジストリやスタートメニューを変えない
        run([fetch(entry), "/PORTABLE=1", "/CURRENTUSER", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/DIR={folder}"])
    return folder / "ISCC.exe"


def build_installer(version: str, fast: bool, dev: bool = False) -> Path:
    """dev は開発用のアプリとして入るもの(05_distribution.md §3.1)。"""
    say(f"{'開発用の' if dev else ''}インストーラー: 作る" + ("(弱い圧縮)" if fast else ""))
    run([inno(), "/Qp", f"/DAppVersion={version}", f"/DStage={STAGE}", f"/DOutDir={DIST}", *(["/DFast"] if fast else []),
         *(["/DDev"] if dev else []), HERE / "setup.iss"], creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS)
    return DIST / ("YuinaVrcTools-Dev-setup.exe" if dev else "YuinaVrcTools-setup.exe")


# ---- ツールの zip --------------------------------------------------------------
def build_tool(pid: str, dist: dict) -> Path:
    """追加ツール、または標準ツールをツールだけで更新するときの zip(05_distribution.md §4.1)。"""
    if pid not in dist["standard"] and pid not in dist["additional"]:
        raise BuildError(f"{pid} は distribution.toml で配ることになっていない")
    build_base(dist["standard"], False)
    src = APP / "plugins" / pid
    stage = STAGE / "tools" / pid
    if stage.exists():
        shutil.rmtree(stage)
    shutil.copytree(src, stage, ignore=bundled.ignore_for(src))
    collect_wheels(STAGE / "base" / "runtime" / "python", tool_requirements([pid]), stage / "wheels",
                   load_toml(HERE / "runtime.toml"))
    version = bundled.version_text(src)
    write_licenses(wheel_licenses(stage / "wheels"), stage / "licenses")
    write_own_license(stage / "licenses" / "yuina-vrc-tools", f"tool-{pid}-v{version}")
    out = DIST / f"{pid}-{version}.zip"
    write_zip(out, {f.relative_to(stage).as_posix(): f for f in stage.rglob("*") if f.is_file()})
    return out


def tool_of_tag(tag: str, dist: dict) -> str | None:
    """タグが指すもの。本体なら None、ツールなら id。タグの版が中身と違えば止める(05_distribution.md §5)。"""
    m = re.fullmatch(r"(?:tool-([a-z0-9_]+)-)?v(\d+\.\d+\.\d+)", tag)
    if m is None:
        raise BuildError(f"タグの書き方が違う: {tag}")
    pid, version = m.groups()
    if pid is None:
        actual = json.loads((APP / "version.json").read_text(encoding="utf-8"))["version"]
    elif pid in dist["standard"] or pid in dist["additional"]:
        actual = bundled.version_text(APP / "plugins" / pid)
    else:
        raise BuildError(f"{pid} は distribution.toml で配ることになっていない")
    if pid is not None and dist["additional"].get(pid) == ["dev"]:
        raise BuildError(f"{pid} は開発用のアプリだけに入れるもので、公開側では配らない")
    if actual != version:
        raise BuildError(f"タグ {tag} と中身の版 {actual} が違う")
    return pid


def main() -> int:
    ap = argparse.ArgumentParser(description="インストーラーとコードの zip を dist\\ に作る")
    ap.add_argument("--clean", action="store_true", help="土台を作り直す")
    ap.add_argument("--fast", action="store_true", help="圧縮を弱くして早く作る(試すとき用)")
    ap.add_argument("--tool", metavar="ID", help="ツールの zip を1つ作る")
    ap.add_argument("--dev", action="store_true", help="開発用のアプリを作る。インストーラーは公開側に置かない")
    ap.add_argument("--code-only", action="store_true", help="--dev で、更新用の zip だけを作る")
    ap.add_argument("--tag", help="タグに合うものを作る(GitHub Actions 用)")
    ap.add_argument("--fetch-inno", action="store_true", help="Inno Setup だけを用意する(インストーラーのテスト用)")
    a = ap.parse_args()
    if a.dev and (a.tag or a.tool):
        ap.error("--dev は --tag・--tool と一緒に使えない")
    if a.code_only and not a.dev:
        ap.error("--code-only は --dev と一緒に使う")
    dist = load_toml(APP / "distribution.toml")
    try:
        if a.fetch_inno:
            say(str(inno()))
            return 0
        if a.tag:
            a.tool = tool_of_tag(a.tag, dist)
        if a.tool:
            made = [build_tool(a.tool, dist)]
        else:
            base = build_base(dist["standard"], a.clean)
            tools = [*dist["standard"], *(p for p, where in dist["additional"].items() if a.dev and "dev" in where)]
            version = build_app(tools, base, a.dev)
            check_runtime()
            made = [code_zip(a.dev)] + ([] if a.code_only else [build_installer(version, a.fast, a.dev)])
    except (BuildError, OSError) as e:
        print(f"中止しました: {e}", file=sys.stderr)
        return 1
    for f in made:
        say(f"作成しました: {f} ({f.stat().st_size / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
