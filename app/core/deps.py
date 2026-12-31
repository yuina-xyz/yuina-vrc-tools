"""venv・依存パッケージ・外部プログラムの準備(doc_v2/plugin/10_dependencies.md, build/01_packaging.md §5)。

準備ワーカーのスレッドで実行する。GUI とのやり取り(同意ダイアログ)はコールバックで行う。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from . import paths
from .localization import Msg
from .manifest import Manifest
from .winproc import CREATE_NO_WINDOW

MARKER = ".installed_hash"
FAILED = ".prepare_failed"


class PrepareError(Exception):
    def __init__(self, msg: Msg, detail: str = "") -> None:
        super().__init__(detail)
        self.msg = msg
        self.detail = detail


def venv_python(pid: str) -> Path:
    return paths.venv_dir(pid) / "Scripts" / "python.exe"


def resolve_exec(exec_name: str) -> Path | str:
    if exec_name == "python":
        return paths.base_python()
    if exec_name == "pythonw":
        return paths.base_python().with_name("pythonw.exe")
    return exec_name


def requirements_hash(m: Manifest) -> str:
    req = m.requirements_path
    if req is None or not req.exists():
        return "none"
    return hashlib.sha256(req.read_bytes()).hexdigest()


def _home_matches(venv: Path, base: Path | str) -> bool:
    """ベースの Python の場所と版が、いまのものと同じか。

    同梱ランタイムは上げても場所が変わらないので、版(3.14 までの2桁)も比べる。本体は同じランタイムで動いている。
    """
    try:
        pairs = (line.partition("=") for line in (venv / "pyvenv.cfg").read_text(encoding="utf-8").splitlines())
        cfg = {key.strip().lower(): value.strip() for key, _, value in pairs}
    except OSError:
        return False
    if "home" not in cfg or Path(cfg["home"]).resolve() != Path(base).resolve().parent:
        return False
    if Path(base) != paths.base_python():
        return True
    return cfg.get("version", "").split(".")[:2] == [str(x) for x in sys.version_info[:2]]


def needs_prepare(m: Manifest) -> bool:
    """スキャン時の判定。ネットワークアクセスはしない。"""
    venv = paths.venv_dir(m.id)
    if not venv_python(m.id).exists() or (venv / FAILED).exists():
        return True
    base = resolve_exec(m.exec)
    if isinstance(base, Path) and not _home_matches(venv, base):
        return True
    try:
        return (venv / MARKER).read_text(encoding="utf-8").strip() != requirements_hash(m)
    except OSError:
        return True


def missing_programs(m: Manifest) -> list:
    """未取得のもの。印(取得したときのハッシュ)が今の宣言と違うもの(URL・版を変えたとき)も取り直す。"""
    return [p for p in m.external_programs if _program_hash(m.id, p) != p.sha256]


def _program_hash(pid: str, prog) -> str:
    try:
        return _program_marker(pid, prog).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _program_marker(pid: str, prog) -> Path:
    return paths.cache_dir(pid) / "bin" / f".{prog.id}.sha256"


def prepare(m: Manifest, log, on_phase, ask_consent, cancelled) -> None:
    """必要な準備をすべて行う。失敗したら PrepareError。"""
    if needs_prepare(m):
        _prepare_venv(m, log, on_phase, cancelled)
    for prog in missing_programs(m):
        if cancelled():
            return
        _fetch_program(m, prog, log, on_phase, ask_consent)


def _run(argv: list, log, pid: str, failed: str = "ERROR") -> tuple[int, str]:
    log.core("INFO", "process", f"[{pid}] $ {' '.join(str(a) for a in argv)}")
    r = subprocess.run([str(a) for a in argv], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       creationflags=CREATE_NO_WINDOW)
    out = (r.stdout or "") + (r.stderr or "")
    for line in out.splitlines()[-40:]:
        log.core("DEBUG" if r.returncode == 0 else failed, "process", f"[{pid}] {line}")
    return r.returncode, out


def _install(m: Manifest, req: Path, log) -> tuple[int, str]:
    """同梱した wheel だけで入れ、足りなければ PyPI から入れる(plugin/10_dependencies.md §3.1)。

    固定した一覧(lock)があるツールでは、どちらから入れるときもハッシュを確かめ、合わないものは入れない。
    """
    pip = [venv_python(m.id), "-m", "pip", "install", "--disable-pip-version-check"]
    if m.lock:
        pip += ["--require-hashes", "--only-binary=:all:"]
    wheels = [d for d in (paths.WHEELS_DIR, m.dir / "wheels") if d.is_dir()]
    links = [x for d in wheels for x in ("--find-links", d)]
    if wheels:
        code, out = _run([*pip, "--no-index", *links, "-r", req], log, m.id, failed="DEBUG")
        if code == 0:
            return code, out
        log.core("INFO", "process", f"plugin '{m.id}': bundled wheels are not enough; using PyPI")
    return _run([*pip, *links, "-r", req], log, m.id)      # PyPI に無いもの(直した vgamepad)は、ここでも同梱から取る


def _prepare_venv(m: Manifest, log, on_phase, cancelled) -> None:
    venv = paths.venv_dir(m.id)
    base = resolve_exec(m.exec)
    rebuild = venv.exists() and ((venv / FAILED).exists() or
                                 (isinstance(base, Path) and not _home_matches(venv, base)))
    if rebuild:
        on_phase(Msg.of("deps.venv_rebuilding"))
        log.core("INFO", "process", f"plugin '{m.id}': rebuilding venv", "deps.venv_rebuilding")
        shutil.rmtree(venv, ignore_errors=True)
    else:
        on_phase(Msg.of("deps.preparing"))
    venv.parent.mkdir(parents=True, exist_ok=True)
    try:
        if not venv_python(m.id).exists():
            code, out = _run([base, "-m", "venv", venv], log, m.id)
            if code != 0:
                _mark_failed(venv)
                raise PrepareError(Msg.of("deps.venv_failed"), _tail(out))
        if cancelled():
            return
        req = m.requirements_path
        if req is not None and req.exists():
            code, out = _install(m, req, log)
            if code != 0:
                _mark_failed(venv)
                raise PrepareError(Msg.of("deps.pip_failed"), _tail(out))
    except FileNotFoundError as e:
        _mark_failed(venv)
        raise PrepareError(Msg.of("plugin.exec_not_found", exec=str(base)), str(e)) from e
    (venv / MARKER).write_text(requirements_hash(m), encoding="utf-8")
    (venv / FAILED).unlink(missing_ok=True)


def _mark_failed(venv: Path) -> None:
    try:
        venv.mkdir(parents=True, exist_ok=True)
        (venv / FAILED).write_text("1", encoding="utf-8")
    except OSError:
        pass


def _tail(out: str, n: int = 3) -> str:
    lines = [x for x in out.splitlines() if x.strip()]
    return " / ".join(lines[-n:])


def _consents(pid: str) -> dict:
    """permission_data\\<id>.json の external_programs(同じ URL・ハッシュなら再確認しない)。"""
    try:
        data = json.loads(paths.permission_file(pid).read_text(encoding="utf-8"))
        return data.get("external_programs", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_consent(pid: str, prog) -> None:
    f = paths.permission_file(pid)
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("external_programs", {})[prog.id] = {"url": prog.url, "sha256": prog.sha256}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _extract_7z(prog, archive: Path, dest: Path, log, pid: str) -> None:
    """Windows 付属の tar.exe(libarchive)で展開する。7z を読めるのは Windows 11 23H2 以降の版だけ。"""
    tar = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
    if not tar.exists():
        raise PrepareError(Msg.of("deps.extract_failed", id=prog.id), f"{tar} not found")
    code, out = _run([tar, "-xf", archive, "-C", dest], log, pid)
    if code != 0:
        archive.unlink(missing_ok=True)
        raise PrepareError(Msg.of("deps.extract_failed", id=prog.id), _tail(out))


def _fetch_program(m: Manifest, prog, log, on_phase, ask_consent) -> None:
    known = _consents(m.id).get(prog.id)
    if known != {"url": prog.url, "sha256": prog.sha256}:
        if not ask_consent(m, prog):
            raise PrepareError(Msg.of("deps.download_failed", id=prog.id), "download was not allowed")
        _save_consent(m.id, prog)
    on_phase(Msg.of("deps.downloading", id=prog.id))
    bin_dir = paths.cache_dir(m.id) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    tmp = bin_dir / f".{prog.id}.download"
    try:
        with urllib.request.urlopen(prog.url, timeout=60) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise PrepareError(Msg.of("deps.download_failed", id=prog.id), str(e)) from e
    digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
    if digest != prog.sha256:
        tmp.unlink(missing_ok=True)
        raise PrepareError(Msg.of("deps.hash_mismatch", id=prog.id), f"expected {prog.sha256}, got {digest}")
    if prog.archive == "zip":
        with zipfile.ZipFile(tmp) as z:
            z.extractall(bin_dir)
        tmp.unlink()
    elif prog.archive == "7z":
        _extract_7z(prog, tmp, bin_dir, log, m.id)
        tmp.unlink()
    else:
        ext = Path(urllib.parse.urlparse(prog.url).path).suffix
        tmp.replace(bin_dir / f"{prog.id}{ext}")
    _program_marker(m.id, prog).write_text(prog.sha256, encoding="utf-8")
    log.core("INFO", "process", f"plugin '{m.id}': fetched external program '{prog.id}'")
