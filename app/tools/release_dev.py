r"""開発版を出す(doc_v2/build/05_distribution.md §5.3)。準備と公開の2段に分かれていて、準備だけでは何も公開されない。

    python src\app\tools\release_dev.py prepare
        確認・ソースの書き出し・ビルド・署名まで行い、出すものをまとめて見せて止まる。
        署名は、この PC に保存した d1 で行う。d1 を知らない版が出ている間は --key k1 --key-file <鍵> を付ける。
    python src\app\tools\release_dev.py publish 0.3.0
        prepare で見せたものを、そのまま公開する。途中で失敗したら、同じコマンドでもう一度進められる。

公開用のリポジトリは dist\release\ へ毎回取り直す。手で用意するフォルダは無い。
AI が動かすときは、prepare の結果を利用者に見せ、承認を得てから publish を行う。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import urllib.error
import zipfile
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tools"))

from export_public import PAGES_BRANCH, PUBLIC_REPO  # noqa: E402
from publish_feed import KEYS_FILE, PAGES, dev_zip_name, download  # noqa: E402

from core import changes  # noqa: E402
from core.update_rules import DEV_CHANNEL, DEV_KEYS, FeedError, newer, verify  # noqa: E402

ROOT = APP.parent.parent
DIST = ROOT / "dist"
WORK = DIST / "release"
PLAN = WORK / "plan.json"
ZIP = DIST / "YuinaVrcTools-Dev-code.zip"
INSTALLER = DIST / "YuinaVrcTools-Dev-setup.exe"
REMOTE = f"https://github.com/{PUBLIC_REPO}.git"
HANDOFF = ROOT / "doc_v2" / "HANDOFF.md"
BUNDLED = "plugins_bundled/"
WAIT_SEC, WAIT_STEP = 900, 15            # GitHub Pages に反映されるまで待つ時間


class ReleaseError(Exception):
    pass


def git(folder: Path, *args) -> str:
    r = subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        raise ReleaseError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def run(what: str, *argv) -> None:
    """道具を1つ動かす。画面への出力とパスフレーズの入力はそのまま通す。"""
    print(f"\n== {what}", flush=True)
    if subprocess.run([sys.executable, "-X", "utf8", *map(str, argv)], cwd=ROOT).returncode != 0:
        raise ReleaseError(f"{what} で止まった")


# ---- 確かめる -----------------------------------------------------------------
def in_progress(handoff: str) -> list[str]:
    """引継ぎにある、進行中の作業の題名。"""
    return re.findall(r"^### (.+)$", handoff.partition("## 進行中の作業")[2], re.M)


def check_source(root: Path) -> str:
    """出すソースが、コミット済みで GitHub にもあるか。コミットの番号を返す。"""
    if (branch := git(root, "branch", "--show-current")) != "main":
        raise ReleaseError(f"main ブランチで行う(今は {branch or '無し'})")
    if git(root, "status", "--porcelain"):
        raise ReleaseError("コミットしていない変更がある")
    git(root, "fetch", "--quiet", "origin", "main", "--tags")
    head = git(root, "rev-parse", "HEAD")
    if head != git(root, "rev-parse", "origin/main"):
        raise ReleaseError("手元と GitHub の main が違う。git pull --ff-only か git push でそろえる")
    return head


def tool_state(data: bytes) -> dict[str, tuple[str, str]]:
    """コードの zip に入っているツールの {id: (版, 中身のハッシュ)}。"""
    files: dict[str, dict[str, bytes]] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for n in z.namelist():
            if n.startswith(BUNDLED) and not n.endswith("/"):
                pid, _, rel = n.removeprefix(BUNDLED).partition("/")
                files.setdefault(pid, {})[rel] = z.read(n)
    out = {}
    for pid, found in files.items():
        h = hashlib.sha256()
        for rel in sorted(found):
            h.update(rel.encode() + b"\0" + hashlib.sha256(found[rel]).digest())
        out[pid] = tomllib.loads(found["plugin.toml"].decode("utf-8"))["plugin"]["version"], h.hexdigest()
    return out


def compare_tools(old: dict, new: dict) -> tuple[list[str], list[str]]:
    """(変わったツールの一覧, 公開してはいけない理由)。"""
    lines, bad = [], []
    for pid in sorted({*old, *new}):
        if pid not in old:
            lines.append(f"{pid} {new[pid][0]}(追加)")
        elif pid not in new:
            lines.append(f"{pid}(無くなる)")
        elif old[pid] != new[pid]:
            a, b = old[pid][0], new[pid][0]
            lines.append(f"{pid} {a} → {b}")
            if not newer(b, a):
                bad.append(f"{pid} は中身が変わったのに、版が {a} から上がっていない")
    return lines, bad


# ---- 公開用のリポジトリ -------------------------------------------------------
def _force(func, path, _error) -> None:
    os.chmod(path, stat.S_IWRITE)            # Git のファイルは読み取り専用で、そのままでは消せない
    func(path)


def clone(branch: str, dest: Path, remote: str = REMOTE) -> None:
    """取り直す。コミットの名前には、公開済みのコミットと同じ匿名用のものを使う。"""
    if dest.exists():
        shutil.rmtree(dest, onexc=_force)
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(dest.parent, "clone", "--quiet", "--single-branch", "--branch", branch, "-c", "core.autocrlf=false",
        remote, str(dest))
    for key, fmt in (("user.name", "%an"), ("user.email", "%ae")):
        git(dest, "config", key, git(dest, "log", "-1", f"--format={fmt}"))
    if not git(dest, "config", "user.email").endswith("@users.noreply.github.com"):
        raise ReleaseError("公開側の最後のコミットが、匿名用のメールアドレスではない")


def commit(folder: Path, message: str) -> dict:
    """変更があれば手元でコミットする。(公開中の番号, 出す番号) を返す。"""
    base = git(folder, "rev-parse", "HEAD")
    git(folder, "add", "-A")
    if git(folder, "status", "--porcelain"):
        git(folder, "commit", "--quiet", "-m", message)
    return {"base": base, "head": git(folder, "rev-parse", "HEAD")}


def push(folder: Path, branch: str, plan: dict) -> None:
    """準備したときから公開側が動いていなければ出す。出し終えていれば何もしない。"""
    git(folder, "fetch", "--quiet", "origin", branch)
    now = git(folder, "rev-parse", "FETCH_HEAD")
    if now == plan["head"]:
        print(f"{branch}: 公開済み")
        return
    if now != plan["base"] or git(folder, "rev-parse", "HEAD") != plan["head"]:
        raise ReleaseError(f"公開側の {branch} が、準備した後に変わっている。prepare からやり直す")
    git(folder, "push", "--quiet", "origin", f"{plan['head']}:refs/heads/{branch}")
    print(f"{branch}: 公開した")


# ---- コマンド -----------------------------------------------------------------
def prepare(a) -> None:
    PLAN.unlink(missing_ok=True)
    if a.key not in DEV_KEYS and not a.key_file:
        raise ReleaseError(f"{a.key} には --key-file が要る")
    source = check_source(ROOT)
    working = in_progress(HANDOFF.read_text(encoding="utf-8"))
    if working and not a.handoff_ok:
        raise ReleaseError("途中の作業がある: " + " / ".join(working) + "\n今の状態で出してよいなら --handoff-ok を付ける")
    version = json.loads((APP / "version.json").read_text(encoding="utf-8"))["version"]

    public, site = WORK / "public", WORK / "site"
    print("== 公開用のリポジトリを取り直す", flush=True)
    clone("main", public)
    clone(PAGES_BRANCH, site)
    feed_file = site / "feed" / "v1" / f"{DEV_CHANNEL}.json"
    keys = {k: v for k, v in json.loads(KEYS_FILE.read_text(encoding="utf-8")).items() if v}
    old = verify(feed_file.read_bytes(), keys)
    before = old["core"]["version"]
    if not newer(version, before):
        raise ReleaseError(f"版が {version} のまま。{before} を出し終えているので、version.json と changes.json を上げる")
    if git(ROOT, "tag", "--list", f"v{version}"):
        raise ReleaseError(f"タグ v{version} がもうある。一度使った番号は使わない")
    old_zip = (feed_file.parent / DEV_CHANNEL / dev_zip_name(before)).read_bytes()

    run("確認(テストと静的解析)", APP / "tools" / "check.py")
    run("ソースの書き出し", APP / "tools" / "export_public.py", "--out", public)
    run("ビルド", APP.parent / "installer" / "build.py", "--dev", "--code-only")
    data = ZIP.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = json.loads(z.read("version.json"))
    base_changed = info["base"] != old["core"]["base"]
    lines, bad = compare_tools(tool_state(old_zip), tool_state(data))
    if bad:
        raise ReleaseError("公開できない:\n  - " + "\n  - ".join(bad))
    if base_changed:
        run("インストーラー(土台が変わったため)", APP.parent / "installer" / "build.py", "--dev")
    run("更新情報と署名", APP / "tools" / "publish_feed.py", "make", DEV_CHANNEL, "--zip", ZIP, "--site", site,
        "--key", a.key, *(["--key-file", a.key_file] if a.key_file else []))

    plan = {"version": version, "source": source, "public": commit(public, version),
            "site": commit(site, f"開発用のアプリの更新情報を公開する({version})")}
    notes = changes.notes_of(changes.parse((APP / "core" / "data" / "changes.json").read_bytes()), version)
    PLAN.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    print(f"\n{'=' * 60}\n準備ができた。**まだ何も公開していない。**\n\n"
          f"本体: {before} → {version}(署名の鍵 {a.key})\n"
          f"ツール: {'、'.join(lines) or '変更なし'}\n"
          f"更新の大きさ: {len(data) / 1e6:.1f} MB\n\n変更点:\n{notes.get('ja', '')}\n")
    if working:
        print("注意: 途中の作業がある: " + " / ".join(working))
    if base_changed:
        print(f"注意: 土台が変わった。自動では届かないので、全員へ新しいインストーラーを渡す: {INSTALLER}")
    for name, folder in (("ソース", public), ("更新情報", site)):
        print(f"\n{name}の差分({folder}):\n{git(folder, 'diff', '--stat', plan['public' if folder == public else 'site']['base'], 'HEAD')}")
    print(f"\n公開するには: python src\\app\\tools\\release_dev.py publish {version}")


def wait_until_live(version: str, keys: dict) -> bool:
    """協力者に届く状態になるまで待つ。"""
    deadline = time.monotonic() + WAIT_SEC
    while True:
        try:
            if verify(download(f"{PAGES}/feed/v1/{DEV_CHANNEL}.json"), keys)["core"]["version"] == version:
                return True
        except (urllib.error.URLError, OSError, FeedError) as e:
            print(f"  まだ読めない: {e}")
        if time.monotonic() > deadline:
            return False
        time.sleep(WAIT_STEP)


def publish(a) -> None:
    if not PLAN.exists():
        raise ReleaseError("準備したものが無い。先に prepare を行う")
    plan = json.loads(PLAN.read_text(encoding="utf-8"))
    version, tag = plan["version"], f"v{plan['version']}"
    if a.version != version:
        raise ReleaseError(f"準備したのは {version} で、{a.version} ではない")
    push(WORK / "public", "main", plan["public"])        # 受け取った人がソースを取れるよう、更新情報より先に出す
    push(WORK / "site", PAGES_BRANCH, plan["site"])
    if not git(ROOT, "tag", "--list", tag):
        git(ROOT, "tag", "-a", tag, plan["source"], "-m", tag)
    if git(ROOT, "rev-parse", f"{tag}^{{commit}}") != plan["source"]:
        raise ReleaseError(f"タグ {tag} が、出したソースと違う所を指している")
    git(ROOT, "push", "--quiet", "origin", tag)
    print(f"タグ {tag}: 付けた\n公開側に反映されるのを待っている(数分かかることがある)", flush=True)
    keys = {k: v for k, v in json.loads(KEYS_FILE.read_text(encoding="utf-8")).items() if v}
    if not wait_until_live(version, keys):
        raise ReleaseError("公開は済んだが、まだ反映されていない。しばらくして、同じコマンドをもう一度動かす")
    run("早見表", APP / "tools" / "status.py")
    PLAN.unlink()
    print(f"\n{version} を公開した。doc_v2\\STATUS.md をコミットしてプッシュする。")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--key", default=DEV_KEYS[0])
    p.add_argument("--key-file")
    p.add_argument("--handoff-ok", action="store_true", help="引継ぎに途中の作業があっても進める")
    q = sub.add_parser("publish")
    q.add_argument("version", help="公開する版。準備したものと違えば止まる")
    a = ap.parse_args()
    try:
        (prepare if a.command == "prepare" else publish)(a)
    except (ReleaseError, FeedError, OSError, KeyError, ValueError) as e:
        print(f"\n中止しました: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
