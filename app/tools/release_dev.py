r"""開発版を出す(doc_v2/build/05_distribution.md §5.3)。準備と公開の2段に分かれていて、準備だけでは何も公開されない。

    python src\app\tools\release_dev.py prepare
        確認・ソースの書き出し・ビルド・署名まで行い、出すものをまとめて見せて止まる。
        本体の版を上げていなければ、ツールだけを出す。
        署名は、この PC に保存した d1 で行う。d1 を知らない版が出ている間は --key k1 --key-file <鍵> を付ける。
    python src\app\tools\release_dev.py publish 0.3.0
        ツールだけのときは、版の代わりに prepare が見せた名前(tools-7 など)を書く。
        prepare で見せたものを、そのまま公開する。途中で失敗したら、同じコマンドでもう一度進められる。

公開用のリポジトリは dist\release\ へ毎回取り直す。手で用意するフォルダは無い。
AI が動かすときは、prepare の結果を利用者に見せ、承認を得てから publish を行う。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.error
import zipfile
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tools"))

from export_public import PAGES_BRANCH, PUBLIC_REPO  # noqa: E402
from publish_feed import (BUNDLED, KEYS_FILE, PAGES, bundled_tools, content_hash, dev_zip_name, download,  # noqa: E402
                          local_zip, plugin_in, tool_content)

from core import changes  # noqa: E402
from core.update_rules import DEV_CHANNEL, DEV_KEYS, FeedError, newer, verify  # noqa: E402

ROOT = APP.parent.parent
DIST = ROOT / "dist"
WORK = DIST / "release"
PLAN = WORK / "plan.json"
ZIP = DIST / "YuinaVrcTools-Dev-code.zip"
TOOLS = DIST / "dev-tools"
INSTALLER = DIST / "YuinaVrcTools-Dev-setup.exe"
REMOTE = f"https://github.com/{PUBLIC_REPO}.git"
HANDOFF = ROOT / "doc_v2" / "HANDOFF.md"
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


def tool_state(code: bytes, zips: list[bytes]) -> dict[str, tuple[str, str]]:
    """使えるツールの {id: (版, 中身のハッシュ)}。code は本体の zip、zips は更新情報に載せたツールの zip。"""
    out = {pid: (plugin["version"], content) for pid, (plugin, content) in bundled_tools(code).items()}
    for data in zips:
        plugin = plugin_in(data)
        out[plugin["id"]] = plugin["version"], tool_content(data)
    return out


def core_content(code: bytes) -> str:
    """本体だけの中身のハッシュ。同梱したツールと、作るたびに変わる version.json は除く。"""
    with zipfile.ZipFile(io.BytesIO(code)) as z:
        return content_hash({n: z.read(n) for n in z.namelist()
                             if not n.endswith("/") and not n.startswith(BUNDLED) and n != "version.json"})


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
    core = version != before                             # 本体も出すか
    if core and not newer(version, before):
        raise ReleaseError(f"手元の本体 {version} が、出している {before} より古い")
    if core and git(ROOT, "tag", "--list", f"v{version}"):
        raise ReleaseError(f"タグ v{version} がもうある。一度使った番号は使わない")
    old_zip = (feed_file.parent / DEV_CHANNEL / dev_zip_name(before)).read_bytes()

    run("確認(テストと静的解析)", APP / "tools" / "check.py")
    run("ソースの書き出し", APP / "tools" / "export_public.py", "--out", public)
    run("ビルド", APP.parent / "installer" / "build.py", "--dev", "--code-only")
    data = ZIP.read_bytes()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = json.loads(z.read("version.json"))
    base_changed = info["base"] != old["core"]["base"]
    made = sorted(TOOLS.glob("*.zip"))
    was = tool_state(old_zip, [local_zip(feed_file.parent, t).read_bytes() for t in old["tools"]])
    now = tool_state(data, [f.read_bytes() for f in made])
    lines, bad = compare_tools(was, now)
    if not core and (base_changed or core_content(data) != core_content(old_zip)):
        bad.append(f"本体は中身が変わったのに、版が {version} のまま。version.json と changes.json を上げる")
    if bad:
        raise ReleaseError("公開できない:\n  - " + "\n  - ".join(bad))
    changed = [pid for pid in now if was.get(pid) != now[pid]]
    if not core and not changed:
        raise ReleaseError("前に出したものから、何も変わっていない")
    if base_changed:
        run("インストーラー(土台が変わったため)", APP.parent / "installer" / "build.py", "--dev")
    run("更新情報と署名", APP / "tools" / "publish_feed.py", "make", DEV_CHANNEL, "--site", site, "--key", a.key,
        *(["--key-file", a.key_file] if a.key_file else []), *(["--zip", ZIP] if core else []),
        *(["--news", a.news] if a.news else []), *(x for i in a.remove_news for x in ("--remove-news", i)),
        *(x for f in made for x in ("--tool-zip", f)),
        *(x for spec in a.hand_over for x in ("--hand-over", spec)),
        *(x for pid in a.retire for x in ("--retire", pid)), *(["--reason", a.reason] if a.reason else []))

    serial = verify(feed_file.read_bytes(), keys)["serial"]
    name = version if core else f"tools-{serial}"
    tags = [f"v{version}"] if core else [f"tool-{pid}-v{now[pid][0]}" for pid in changed]
    plan = {"name": name, "serial": serial, "tags": tags, "source": source, "public": commit(public, name),
            "site": commit(site, f"開発用のアプリの更新情報を公開する({name})")}
    notes = [changes.notes_of(changes.parse((APP / "core" / "data" / "changes.json").read_bytes()), version)["ja"]] if core else []
    for pid in changed:
        entries = changes.parse((APP / "plugins" / pid / "changes.json").read_bytes())
        notes.append(f"[{pid} {now[pid][0]}] {changes.notes_of(entries, now[pid][0])['ja']}")
    size = len(data) * core + sum(f.stat().st_size for f in made if plugin_in(f.read_bytes())["id"] in changed)
    PLAN.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    print(f"\n{'=' * 60}\n準備ができた。**まだ何も公開していない。**\n\n"
          f"本体: {f'{before} → {version}' if core else f'{version}(変更なし)'}(署名の鍵 {a.key})\n"
          f"ツール: {'、'.join(lines) or '変更なし'}\n"
          f"更新の大きさ: {size / 1e6:.1f} MB(全部のツールを入れている人)\n\n変更点:\n" + "\n".join(notes) + "\n")
    if working:
        print("注意: 途中の作業がある: " + " / ".join(working))
    if base_changed:
        print(f"注意: 土台が変わった。自動では届かないので、全員へ新しいインストーラーを渡す: {INSTALLER}")
    for what, folder in (("ソース", public), ("更新情報", site)):
        print(f"\n{what}の差分({folder}):\n{git(folder, 'diff', '--stat', plan['public' if folder == public else 'site']['base'], 'HEAD')}")
    print(f"\n公開するには: python src\\app\\tools\\release_dev.py publish {name}")


def wait_until_live(serial: int, keys: dict) -> bool:
    """協力者に届く状態になるまで待つ。"""
    deadline = time.monotonic() + WAIT_SEC
    while True:
        try:
            if verify(download(f"{PAGES}/feed/v1/{DEV_CHANNEL}.json"), keys)["serial"] >= serial:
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
    if a.name != plan["name"]:
        raise ReleaseError(f"準備したのは {plan['name']} で、{a.name} ではない")
    push(WORK / "public", "main", plan["public"])        # 受け取った人がソースを取れるよう、更新情報より先に出す
    push(WORK / "site", PAGES_BRANCH, plan["site"])
    for tag in plan["tags"]:
        if not git(ROOT, "tag", "--list", tag):
            git(ROOT, "tag", "-a", tag, plan["source"], "-m", tag)
        if git(ROOT, "rev-parse", f"{tag}^{{commit}}") != plan["source"]:
            raise ReleaseError(f"タグ {tag} が、出したソースと違う所を指している")
        git(ROOT, "push", "--quiet", "origin", tag)
        print(f"タグ {tag}: 付けた")
    print("公開側に反映されるのを待っている(数分かかることがある)", flush=True)
    keys = {k: v for k, v in json.loads(KEYS_FILE.read_text(encoding="utf-8")).items() if v}
    if not wait_until_live(plan["serial"], keys):
        raise ReleaseError("公開は済んだが、まだ反映されていない。しばらくして、同じコマンドをもう一度動かす")
    run("早見表", APP / "tools" / "status.py")
    PLAN.unlink()
    print(f"\n{plan['name']} を公開した。doc_v2\\STATUS.md をコミットしてプッシュする。")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    p = sub.add_parser("prepare")
    p.add_argument("--key", default=DEV_KEYS[0])
    p.add_argument("--key-file")
    p.add_argument("--handoff-ok", action="store_true", help="引継ぎに途中の作業があっても進める")
    p.add_argument("--news", help="足すお知らせの JSON(publish_feed.py の --news と同じ)")
    p.add_argument("--remove-news", action="append", default=[], metavar="ID")
    p.add_argument("--retire", action="append", default=[], metavar="ID", help="配布を終えるツール。--reason も付ける")
    p.add_argument("--hand-over", action="append", default=[], metavar="元=先:お知らせの id",
                   help="ツールの役目を別のツールに引き継ぐ(publish_feed.py の --hand-over と同じ)")
    p.add_argument("--reason", metavar="理由.json")
    q = sub.add_parser("publish")
    q.add_argument("name", help="公開するもの。本体の版か、ツールだけのときは tools-<番号>。準備したものと違えば止まる")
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
