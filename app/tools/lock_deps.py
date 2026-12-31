r"""配るツールの依存を、連れてくるものも含めて版とハッシュで固定する(doc_v2/plugin/10_dependencies.md §2.3)。

    python src\app\tools\lock_deps.py [<id> …]

requirements.txt から requirements.lock.txt を作り直す。requirements.txt か installer\constraints.txt を変えたら動かす。
PyPI につなぐ。ハッシュは、Windows の 64bit と、同梱する Python の版に合う wheel のもの。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP.parent / "installer"))

import build  # noqa: E402

LOCK = "requirements.lock.txt"
HEAD = "# Generated from requirements.txt by tools/lock_deps.py. Do not edit.\n"      # 古い pip でも読めるように ASCII だけで書く


def report(folder: Path, req: Path) -> list[dict]:
    """pip に解決させ、入れるものの一覧を受け取る。"""
    links = ["--find-links", str(folder / "wheels")] if (folder / "wheels").is_dir() else []
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "report.json"
        version = "{}.{}".format(*sys.version_info[:2])
        build.run([sys.executable, "-m", "pip", "--isolated", "install", "--quiet", "--disable-pip-version-check", "--dry-run",
                   "--ignore-installed", "--only-binary=:all:", "--python-version", version, "--platform", "win_amd64",
                   "--target", tmp, "--report", out, "-c", build.CONSTRAINTS, *links, "-r", req])
        return json.loads(out.read_text(encoding="utf-8"))["install"]


def lock_text(items: list[dict], allowed: dict[str, str]) -> str:
    found = {build.norm(i["metadata"]["name"]): (i["metadata"]["version"], i["download_info"]["archive_info"]["hashes"]["sha256"])
             for i in items}
    build.check_pinned({n: v for n, (v, _) in found.items()}, allowed)
    return HEAD + "".join(f"{n}=={v} --hash=sha256:{h}\n" for n, (v, h) in sorted(found.items()))


def lock(pid: str) -> bool:
    """変わったら True。"""
    folder = APP / "plugins" / pid
    req, out = folder / "requirements.txt", folder / LOCK
    if not req.exists():
        return False
    allowed = build.pins(build.CONSTRAINTS, req)
    if "vgamepad" in allowed and not list((folder / "wheels").glob("vgamepad-*.whl")):
        # 作るたびに中身が揺れないよう、作ったものを Git に入れて使い回す。版を上げるときは消してから動かす
        entry = build.load_toml(build.HERE / "runtime.toml")["vgamepad"]
        build.vgamepad_wheel(build.fetch(entry), entry["version"], folder / "wheels")
    text = lock_text(report(folder, req), allowed)
    if out.exists() and out.read_text(encoding="utf-8") == text:
        return False
    out.write_text(text, encoding="utf-8", newline="\n")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("id", nargs="*")
    a = ap.parse_args()
    dist = build.load_toml(APP / "distribution.toml")
    try:
        for pid in a.id or [*dist["standard"], *dist["additional"]]:
            print(f"{pid}: {'作り直した' if lock(pid) else '変わらない'}", flush=True)
    except (build.BuildError, OSError) as e:
        print(f"中止しました: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
