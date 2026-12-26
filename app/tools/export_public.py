"""公開用のリポジトリへ、公開してよいものだけを書き出す(doc_v2/build/05_distribution.md §2)。

    python prototype\\app\\tools\\export_public.py --out <公開用のリポジトリ>
    python prototype\\app\\tools\\export_public.py --accept               公開するファイルの一覧を今の状態に合わせる
    python prototype\\app\\tools\\export_public.py --draft <空のフォルダ>  問題があっても書き出して中身を見る
    python prototype\\app\\tools\\export_public.py --site <Pages のフォルダ>   ダウンロードページ(prototype\\site\\)を写す

- `prototype\\` の中身が公開側の一番上になる。`prototype\\public\\` の中身も一番上へ重ねる。
- 書き出すのは `prototype\\public_files.txt` に載っているファイルだけ。範囲の中に載っていないものがあれば止まる。
- コミット済みの中身を使う(--draft だけは git add した中身)。コミットとプッシュは行わない。差分を見てから手で行う。
- Pages のフォルダは、公開用のリポジトリの gh-pages ブランチを取り出したもの。更新情報(`feed\\`)には触れない。
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from fnmatch import fnmatch
from pathlib import Path

PROTOTYPE = Path(__file__).resolve().parents[2]
LIST = PROTOTYPE / "public_files.txt"
PUBLIC_REPO = "yuina-xyz/yuina-vrc-tools"
PAGES_BRANCH = "gh-pages"
FEED = "feed/"                                           # publish_feed.py が書く場所
LICENSE = "installer/licenses/GPL-3.0.txt"

# 公開する範囲(prototype\ からの相対)。配るツールは distribution.toml から足す
SCOPE = ("app/core/*", "app/tools/*", "app/tests/*", "app/plugins/_shared/*", "app/distribution.toml", "app/version.json",
         "installer/*", "launcher/*", "public/*", "build.ps1", "requirements-dev.txt", "ruff.toml")

# 中身にあってはいけないもの。DLL の中の文字列も見る
FORBIDDEN = (
    ("秘密鍵", rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("トークン", rb"\b(ghp_|github_pat_|AKIA)[A-Za-z0-9_]{16,}"),
    ("PC の利用者のフォルダ", rb"(?i)[a-z]:[\\/]+users[\\/]+(?!public\b|<|you\b|name\b|%)[a-z0-9_.-]+[\\/]"),
    ("PC の開発フォルダ", rb"(?i)[a-z]:[\\/]+cloud[\\/]"),
    ("メールアドレス", rb"(?i)\b[a-z0-9._+-]+@(icloud|gmail|outlook|hotmail|yahoo)\.[a-z.]+"),
    ("画像共有の試作サーバー(本番のサーバーが決まるまで image_share は公開しない)", rb"image-share-t\d"),
)


class ExportError(Exception):
    pass


def git(folder: Path, *args) -> bytes:
    r = subprocess.run(["git", "-C", str(folder), *args], capture_output=True)
    if r.returncode != 0:
        raise ExportError(f"git {' '.join(args)}: {r.stderr.decode('utf-8', 'replace').strip()}")
    return r.stdout


def in_scope(tracked: list[str], dist: dict) -> list[str]:
    tools = [f"app/plugins/{pid}/*" for pid in (*dist["standard"], *dist["additional"])]
    hidden = {f"app/tests/test_plugin_{pid}.py" for pid in dist["excluded"]["tools"]}
    return sorted(f for f in tracked if f not in hidden and any(fnmatch(f, p) for p in (*SCOPE, *tools)))


def list_problems(scope: list[str], listed: list[str]) -> list[str]:
    out = [f"一覧に無い: {f}" for f in sorted(set(scope) - set(listed))]
    return out + [f"一覧にあるが、無くなったか公開の範囲の外: {f}" for f in sorted(set(listed) - set(scope))]


def content_problems(name: str, data: bytes) -> list[str]:
    # UTF-16 の文字列(DLL の中)も見えるように、NUL を除いたものも調べる
    views = (data, data.replace(b"\0", b"")) if b"\0" in data else (data,)
    out = []
    for what, pattern in FORBIDDEN:
        if what == "メールアドレス" and name.startswith("installer/licenses/"):
            continue                                     # ほかの人のライセンス文にある、公開済みの著作者の連絡先
        found = next((m for v in views if (m := re.search(pattern, v))), None)
        if found:
            out.append(f"{what}: {name}" + ("" if what == "秘密鍵" else f"  {found.group(0)[:60].decode('utf-8', 'replace')}"))
    return out


def public_name(name: str) -> str:
    return name.removeprefix("public/")


def build_tree(names: list[str], read) -> dict[str, bytes]:
    """公開側でのパス → 中身。"""
    tree: dict[str, bytes] = {}
    for n in names:
        target = public_name(n)
        if target in tree:
            raise ExportError(f"2つのファイルが同じ場所になる: {target}")
        tree[target] = read(n)
    tree["LICENSE"] = read(LICENSE)
    return tree


def site_problems(tree: dict[str, bytes]) -> list[str]:
    out = [f"埋めていない印 {m.decode()}: {n}" for n, d in tree.items() for m in sorted(set(re.findall(rb"\{\{\w+\}\}", d)))]
    return out + [f"更新情報の場所と重なる: {n}" for n in tree if n.startswith(FEED)]


def check_target(out: Path, branch: str = "") -> None:
    """書き出し先が公開用のリポジトリで、作者のメールアドレスが出ない設定か。"""
    if Path(git(out, "rev-parse", "--show-toplevel").decode().strip()).resolve() != out.resolve():
        raise ExportError(f"{out} はリポジトリの一番上ではない")
    url = git(out, "remote", "get-url", "origin").decode().strip()
    if not re.search(rf"github\.com[:/]{re.escape(PUBLIC_REPO)}(\.git)?/?$", url):
        raise ExportError(f"書き出し先の origin が {PUBLIC_REPO} ではない: {url}")
    now = git(out, "branch", "--show-current").decode().strip()
    if branch and now != branch:
        raise ExportError(f"書き出し先のブランチが {branch} ではない: {now}")
    if not branch and now == PAGES_BRANCH:
        raise ExportError(f"書き出し先が {PAGES_BRANCH} ブランチになっている")
    mail = git(out, "config", "user.email").decode().strip()
    if not mail.endswith("@users.noreply.github.com"):
        raise ExportError("書き出し先の user.email が GitHub の匿名用メールアドレスではない。"
                          "git config user.email <番号>+<名前>@users.noreply.github.com で設定する")
    if git(out, "status", "--porcelain").strip():
        raise ExportError("書き出し先にコミットしていない変更がある")


def write_tree(out: Path, tree: dict[str, bytes], old: list[str]) -> None:
    for name in old:                                     # 公開をやめたものを消す
        if name not in tree:
            (out / name).unlink(missing_ok=True)
    for name, data in tree.items():
        f = out / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(data)


def publish(out: Path, tree: dict[str, bytes], keep: str = "") -> None:
    old = [f for f in git(out, "ls-files", "-z").decode("utf-8").split("\0") if f and not (keep and f.startswith(keep))]
    write_tree(out, tree, old)
    git(out, "add", "-A")
    print(git(out, "diff", "--cached", "--stat").decode("utf-8", "replace"))
    print("差分(git diff --cached)を確かめてから、コミットしてプッシュしてください。")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--out", type=Path)
    g.add_argument("--draft", type=Path)
    g.add_argument("--site", type=Path)
    g.add_argument("--accept", action="store_true")
    a = ap.parse_args()
    try:
        dist = tomllib.loads((PROTOTYPE / "app" / "distribution.toml").read_text(encoding="utf-8"))
        tracked = git(PROTOTYPE, "ls-files", "-z").decode("utf-8").split("\0")
        scope = in_scope([f for f in tracked if f], dist)
        listed = LIST.read_text(encoding="utf-8").splitlines() if LIST.exists() else []
        if a.accept:
            for p in list_problems(scope, listed):
                print(p)
            LIST.write_text("\n".join(scope) + "\n", encoding="utf-8", newline="\n")
            print(f"{LIST.name}: {len(scope)} ファイル。差分を確かめてからコミットしてください。")
            return 0
        if not a.draft and git(PROTOTYPE, "status", "--porcelain", "--", ".").strip():
            raise ExportError("開発側にコミットしていない変更がある")
        if a.site:
            names = [f.removeprefix("site/") for f in tracked if f.startswith("site/")]
            site = {n: git(PROTOTYPE, "show", f"HEAD:./site/{n}") for n in names}
            if found := [p for n, d in site.items() for p in content_problems(n, d)] + site_problems(site):
                raise ExportError("公開できない:\n  - " + "\n  - ".join(found))
            out = a.site.resolve()
            check_target(out, PAGES_BRANCH)
            publish(out, site, keep=FEED)
            return 0
        tree = build_tree(scope, lambda n: git(PROTOTYPE, "show", f"{'' if a.draft else 'HEAD'}:./{n}"))
        found = list_problems(scope, listed) + [p for n, d in tree.items() for p in content_problems(n, d)]
        if a.draft:
            if a.draft.exists() and any(a.draft.iterdir()):
                raise ExportError(f"{a.draft} が空ではない")
            write_tree(a.draft, tree, [])
            print("下書き。このまま公開しない。" + "".join(f"\n  - {p}" for p in found))
            return 0
        if found:
            raise ExportError("公開できない:\n  - " + "\n  - ".join(found))
        out = a.out.resolve()
        check_target(out)
        publish(out, tree)
    except (ExportError, OSError) as e:
        print(f"中止しました: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
