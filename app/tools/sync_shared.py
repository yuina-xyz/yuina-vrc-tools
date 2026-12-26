r"""共通のファイルを原本から配り直す(doc_v2/AI_GUIDE.md §3)。

2種類を配る。

1. **全プラグイン共通のファイル**(原本は `plugins\_shared\`)。
   `web\common.js` など、全プラグインが同じ内容で同梱するもの。
   `xsoverlay.py` は使うプラグインだけが持つので、既に置いてあるところにだけ配る。
2. **同じ中身のプラグインの組**(`dummy_notify` → `dummy_notify_2` 〜 `_4`)。
   `plugin.toml` だけが違い、他のファイルは原本からコピーする。

プラグインは1つずつ配布・削除できる独立したフォルダでなければならないため、
共通の置き場所を参照させず、どちらも実体をコピーしている。

    python prototype\app\tools\sync_shared.py            配り直す
    python prototype\app\tools\sync_shared.py --check     ずれを報告するだけ(直さない)
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

PLUGINS = Path(__file__).resolve().parent.parent / "plugins"
SHARED = PLUGINS / "_shared"

# 原本からの相対パス。プラグイン側も同じ位置に置く
FILES = ("launcher_client.py", "web/common.js", "web/common.css", "web/tokens.css")
# 使うプラグインだけが持つもの。既に置いてあるプラグインにだけ配る
OPTIONAL_FILES = ("xsoverlay.py",)

# 原本のプラグイン -> 中身をそろえるコピー先。plugin.toml だけは各自のものを残す
CLONES = {"dummy_notify": ("dummy_notify_2", "dummy_notify_3", "dummy_notify_4")}
CLONE_KEEP = ("plugin.toml", ".installed.json", ".bundled.sha256")


def plugin_dirs() -> list[Path]:
    return sorted(d for d in PLUGINS.iterdir()
                  if d.is_dir() and not d.name.startswith(("_", ".")) and (d / "plugin.toml").exists())


def _files_of(folder: Path) -> list[str]:
    return sorted(f.relative_to(folder).as_posix() for f in folder.rglob("*")
                  if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc")


def _copy(master: Path, dst: Path, check: bool, what: str, drift: list[str]) -> None:
    if dst.is_file() and dst.read_bytes() == master.read_bytes():
        return
    drift.append(what)
    print(f"{'ずれ' if check else '更新'}: {what}")
    if not check:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(master, dst)


def sync(check: bool) -> list[str]:
    """ずれていたファイルの一覧を返す。"""
    drift: list[str] = []
    for rel in FILES:
        master = SHARED / rel
        if not master.is_file():
            raise SystemExit(f"原本がありません: {master}")
        for d in plugin_dirs():
            _copy(master, d / rel, check, f"{d.name}/{rel}", drift)

    for rel in OPTIONAL_FILES:
        for d in plugin_dirs():
            if (d / rel).is_file():
                _copy(SHARED / rel, d / rel, check, f"{d.name}/{rel}", drift)

    for src_name, clones in CLONES.items():
        src = PLUGINS / src_name
        for rel in _files_of(src):
            if rel in CLONE_KEEP:
                continue
            for clone in clones:
                _copy(src / rel, PLUGINS / clone / rel, check, f"{clone}/{rel}", drift)
    return drift


def main() -> int:
    check = "--check" in sys.argv[1:]
    drift = sync(check)
    n = len(plugin_dirs())
    if not drift:
        print(f"{n}個のプラグインすべてが原本と同じです。")
        return 0
    if check:
        print(f"{len(drift)}件ずれています。`python prototype\\app\\tools\\sync_shared.py` で配り直してください。")
        return 1
    print(f"{len(drift)}件を配り直しました({n}個のプラグイン)。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
