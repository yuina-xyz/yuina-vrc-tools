"""標準プラグインの配置と更新(doc_v2/build/01_packaging.md §4)。

標準プラグインは「最初から入っている」だけで、入れた後の扱いは追加ツールと同じ。同梱版は起動時に次のように使う。
- 一度も配置していない ...................... コピーする
- 配置したことがあるのに無い ................ 利用者が削除したもの。戻さない(「ツールを追加」から入れ直せる)
- 同梱版の version が新しい ................. 置き換える。手が加えられていれば置き換えず、ログへ警告する
- それ以外 .................................. 何もしない
- 同梱をやめたもの(RETIRED) ................ 手が加えられていなければ取り除く
開発環境では、版を上げずに直したものも試せるように、中身が変わっただけでも置き換える。

配置したときの中身のハッシュ・版・入れた経路を `<plugin>\\.installed.json` に、配置したことのある id を `.bundled.json` に記録する。
経路は `bundled`(同梱版を置いた)か `feed`(更新情報から入れた。core/16_updater.md §4.3)。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import tomllib
from pathlib import Path

from . import paths

RECORD = ".installed.json"
GIVEN = ".bundled.json"              # プラグインフォルダの直下に置く。配置したことのある標準プラグインの id
OLD_RECORD = ".bundled.sha256"       # 以前の記録。ハッシュだけを持つ。経路が bundled の記録として読む
# 同梱をやめた標準プラグイン。配置先に残っていて手が加えられていなければ、起動時に取り除く(設定は残す)
RETIRED = ("analog_mixer", "digital_mixer")
# 配らないもの(実行時のデータ・ビルドの中間物)。開発中のフォルダには残っている。
SKIP_NAMES = ("__pycache__", ".pytest_cache", "_data", "_cache")
SKIP_PATHS = (("native", "build"),)
# Windows が勝手に作るもの。手を加えたことにしない
INERT = ("desktop.ini", "thumbs.db")


def inert(name: str) -> bool:
    return name.lower() in INERT


def _skipped(parts: tuple[str, ...]) -> bool:
    return any(x in SKIP_NAMES for x in parts) or any(parts[:len(s)] == s for s in SKIP_PATHS)


def ignore_for(src: Path):
    """shutil.copytree の ignore。配らないものを除く(ビルドの installer\\build.py も使う)。"""
    def ignore(folder: str, names: list[str]) -> set[str]:
        parts = Path(folder).relative_to(src).parts
        return {n for n in names if n in (RECORD, OLD_RECORD) or n.endswith(".pyc") or inert(n) or _skipped((*parts, n))}
    return ignore


def distributable(rel: str) -> bool:
    """配置したときに残るファイルか(/ 区切りの相対パス)。残らないものを配ると、中身が配ったものと違うことになる。"""
    parts = tuple(rel.split("/"))
    return not (parts[-1] in (RECORD, OLD_RECORD) or rel.endswith(".pyc") or inert(parts[-1]) or _skipped(parts))


def tree_hash(folder: Path, everything: bool = False) -> str:
    """配るファイルのハッシュ。everything=True は、配らないものを決める前の数え方(古い記録との照合用)。"""
    h = hashlib.sha256()
    for f in sorted(p for p in folder.rglob("*") if p.is_file()):
        rel = f.relative_to(folder)
        if rel.name in (RECORD, OLD_RECORD) or inert(rel.name) or "__pycache__" in rel.parts or f.suffix == ".pyc":
            continue
        if not everything and _skipped(rel.parts):
            continue
        h.update(rel.as_posix().encode("utf-8") + b"\0")
        h.update(f.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def _untouched(dst: Path, recorded: str) -> bool:
    """配置したあとで手が加えられていないか。"""
    return recorded in (tree_hash(dst), tree_hash(dst, everything=True))


def read_record(folder: Path) -> tuple[str, str] | None:
    """(配置したときのハッシュ, 経路)。記録が無ければ None(利用者が置いたもの)。"""
    try:
        data = json.loads((folder / RECORD).read_text(encoding="utf-8"))
        return str(data["hash"]), "feed" if data.get("source") == "feed" else "bundled"
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    try:
        return (folder / OLD_RECORD).read_text(encoding="ascii").strip(), "bundled"
    except (OSError, ValueError):
        return None


def untouched(folder: Path) -> bool:
    """本体が入れたもので、手が加えられていないか。更新してよいのはこのときだけ。"""
    record = read_record(folder)
    return record is not None and _untouched(folder, record[0])


def _plugin_table(folder: Path) -> dict:
    try:
        with open(folder / "plugin.toml", "rb") as f:
            table = tomllib.load(f).get("plugin")
    except (OSError, ValueError):
        return {}
    return table if isinstance(table, dict) else {}


def id_of(folder: Path) -> str:
    return str(_plugin_table(folder).get("id", ""))


def version_text(folder: Path) -> str:
    return str(_plugin_table(folder).get("version", ""))


def version_tuple(text: str) -> tuple:
    if not text:
        return ()
    return tuple(int(x) if x.isdigit() else 0 for x in text.split("+")[0].split("-")[0].split("."))


def version_of(folder: Path) -> tuple:
    return version_tuple(version_text(folder))


def place(src: Path, dst: Path, source: str) -> None:
    """配置先を消す前に、隣の一時フォルダへ新しい版をそろえてから入れ替える。

    先に配置先を消すと、コピーに失敗したときにそのプラグインが空のフォルダとして残ってしまう。
    前回異常終了したプラグインのプロセスがファイルを掴んでいると実際に起きる。
    """
    staging = dst.with_name(dst.name + ".new")
    old = dst.with_name(dst.name + ".old")
    shutil.rmtree(staging, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    shutil.copytree(src, staging, ignore=ignore_for(src))
    record = {"hash": tree_hash(staging), "version": version_text(staging), "source": source}
    (staging / RECORD).write_text(json.dumps(record), encoding="utf-8")
    try:
        if dst.exists():
            dst.rename(old)              # 使えるままの旧版を退避する(消さない)
        staging.rename(dst)
    except OSError:
        shutil.rmtree(staging, ignore_errors=True)
        if old.exists() and not dst.exists():
            old.rename(dst)              # 入れ替えに失敗したら旧版へ戻す
        raise
    shutil.rmtree(old, ignore_errors=True)


def bundled_ids() -> list[str]:
    folder = paths.BUNDLED_PLUGINS_DIR
    return sorted(d.name for d in folder.iterdir() if (d / "plugin.toml").exists()) if folder.exists() else []


def redeploy(pid: str, bundled_dir: Path | None = None, plugins_dir: Path | None = None) -> None:
    """手を加えた分も含めて、同梱版で置き換える。ツールを止めてから呼ぶ。失敗したら旧版のまま OSError。"""
    place((bundled_dir or paths.BUNDLED_PLUGINS_DIR) / pid, (plugins_dir or paths.PLUGINS_DIR) / pid, "bundled")


def _given(plugins_dir: Path) -> set[str]:
    try:
        data = json.loads((plugins_dir / GIVEN).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {x for x in data if isinstance(x, str)} if isinstance(data, list) else set()


def _wants(src: Path, dst: Path, by_content: bool) -> bool:
    """配置済みのものを、同梱版で置き換えたいか。"""
    recorded, source = read_record(dst) or (None, "")
    if by_content and source == "bundled":
        return recorded != tree_hash(src)
    return version_of(src) > version_of(dst)


def deploy_bundled(log, bundled_dir: Path | None = None, plugins_dir: Path | None = None,
                   by_content: bool | None = None) -> int:
    """配置・更新したプラグインの数を返す。by_content は、中身が変わっただけでも置き換えるか(既定では開発環境だけ)。"""
    by_content = not paths.installed() if by_content is None else by_content
    bundled_dir = bundled_dir or paths.BUNDLED_PLUGINS_DIR
    plugins_dir = plugins_dir or paths.PLUGINS_DIR
    if not bundled_dir.exists():
        return 0
    plugins_dir.mkdir(parents=True, exist_ok=True)
    for leftover in plugins_dir.glob("*.new"):        # 前回の入れ替えが中断して残ったもの
        shutil.rmtree(leftover, ignore_errors=True)
    for leftover in plugins_dir.glob("*.old"):
        target = leftover.with_suffix("")
        if not target.exists():                       # 旧版しか残っていなければ戻す
            leftover.rename(target)
        else:
            shutil.rmtree(leftover, ignore_errors=True)
    count = 0
    for pid in RETIRED:
        dst = plugins_dir / pid
        if not dst.is_dir() or (bundled_dir / pid).exists():
            continue
        record = read_record(dst)
        if record is not None and not _untouched(dst, record[0]):
            log.core("WARN", "process", f"retired standard plugin '{pid}' was kept because its files have been changed")
            continue
        shutil.rmtree(dst, ignore_errors=True)
        log.core("INFO", "process", f"removed retired standard plugin '{pid}'")
    before = _given(plugins_dir)
    given = set(before)
    for src in sorted(bundled_dir.iterdir()):
        if not (src / "plugin.toml").exists():
            continue
        dst = plugins_dir / src.name
        action = "deployed"
        if not dst.exists() and src.name in given:
            continue
        if dst.exists():
            given.add(src.name)
            if not _wants(src, dst, by_content):
                continue
            record = read_record(dst)
            if record is not None and not _untouched(dst, record[0]):
                log.core("WARN", "process", f"standard plugin '{src.name}' was not updated because its files "
                                            f"have been changed; use 'Redeploy standard plugins' to replace them")
                continue
            action = "updated"
        try:
            place(src, dst, "bundled")
        except OSError as e:
            log.core("ERROR", "process", f"could not deploy standard plugin '{src.name}': {e}")
            continue
        count += 1
        given.add(src.name)
        log.core("INFO", "process", f"{action} standard plugin '{src.name}'")
    if given != before:
        try:
            (plugins_dir / GIVEN).write_text(json.dumps(sorted(given)), encoding="utf-8")
        except OSError as e:                          # 書けなくても使える。削除したものが次の起動で戻るだけ
            log.core("WARN", "process", f"could not write {GIVEN}: {e}")
    return count
