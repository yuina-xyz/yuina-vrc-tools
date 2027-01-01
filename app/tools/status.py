"""配布の状況早見表 doc_v2\\STATUS.md を作る(doc_v2/build/05_distribution.md §5.4)。

    python src\\app\\tools\\status.py                 # 公開中の更新情報から作る
    python src\\app\\tools\\status.py --site <フォルダ>   # プッシュする前の GitHub Pages のフォルダから作る

どの系統でどの版が動くかは、更新情報(フィード)と、それが指すコードの zip から読む。
手元の版と、公開した後の変更は、ソースと Git のタグから読む。表を手で直さない。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tomllib
import urllib.error
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tools"))

from publish_feed import KEYS_FILE, PAGES, distribution, download  # noqa: E402

from core.update_rules import DEV_CHANNEL, Feed, newer, parse_version, read_feed, verify  # noqa: E402

ROOT = APP.parent.parent
OUT = ROOT / "doc_v2" / "STATUS.md"
CHANNELS = (("stable", "安定版"), ("preview", "先行版"), (DEV_CHANNEL, "開発版"))
SRC_NAME, OLD_SRC_NAME = "src", "prototype"            # v0.2.1 までのタグは、ソースのフォルダが古い名前
CORE_PATHS = ("app/core", "launcher", "installer")     # ソースのフォルダからの相対
AGE_NOTICE = 35             # .github/check_feed_age.py と同じ
CORE = "本体"
NO_EXPIRY = "0.1.1"         # この版までの本体には、期限の仕組みが無い


# ---- 集める -------------------------------------------------------------------
def load_feed(channel: str, keys: dict, site: Path | None) -> Feed | None:
    """まだ公開していない系統は None。つながらない・署名が合わないときは止まる(誤った表を作らない)。"""
    if site is not None:
        f = site / "feed" / "v1" / f"{channel}.json"
        raw = f.read_bytes() if f.exists() else None
    else:
        try:
            raw = download(f"{PAGES}/feed/v1/{channel}.json")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise
            raw = None
    return None if raw is None else read_feed(verify(raw, keys), channel)


def bundled(feed: Feed, site: Path | None) -> dict[str, str]:
    """本体に最初から入っているツールの {id: 版}。"""
    pkg = feed.core.code
    local = site / pkg.url.removeprefix(PAGES + "/") if site is not None and pkg.url.startswith(PAGES + "/") else None
    data = local.read_bytes() if local is not None else download(pkg.url)
    if hashlib.sha256(data).hexdigest() != pkg.sha256:
        raise SystemExit(f"更新情報と中身が違う: {pkg.url}")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        found = [tomllib.loads(z.read(n).decode("utf-8"))["plugin"] for n in z.namelist()
                 if n.startswith("plugins_bundled/") and n.count("/") == 2 and n.endswith("/plugin.toml")]
    return {p["id"]: p["version"] for p in found}


def git(*a) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *a], capture_output=True, text=True, encoding="utf-8")


def has_tag(tag: str) -> bool:
    return git("rev-parse", "-q", "--verify", f"refs/tags/{tag}").returncode == 0


def tree(rev: str, path: str) -> str:
    """中身の番号。ソースのフォルダの名前が変わっても比べられる。"""
    return next((t for n in (SRC_NAME, OLD_SRC_NAME)
                 if (t := git("rev-parse", "-q", "--verify", f"{rev}:{n}/{path}").stdout.strip())), "")


def uncommitted(*paths: str) -> bool:
    code = git("diff", "--quiet", "HEAD", "--", *(f"{SRC_NAME}/{p}" for p in paths)).returncode
    if code not in (0, 1):
        raise SystemExit("git diff に失敗した")
    return code == 1


def changed(tag: str, *paths: str) -> bool | None:
    """タグの後に変わったか(コミット前の変更も含む)。タグが無ければ None。paths はソースのフォルダからの相対。

    フォルダの名前が変わっても比べられるように、パスの差分ではなく中身(tree)の番号を比べる。"""
    if not has_tag(tag):
        return None
    return uncommitted(*paths) or any(tree(tag, p) != tree("HEAD", p) for p in paths)


def commits(tag: str, *paths: str) -> list[tuple[int, str, str]]:
    """タグの後に paths の中身を変えたコミットの (時刻, 短い番号, 題名)。フォルダの名前を変えただけのものは除く。"""
    names = [f"{n}/{p}" for n in (SRC_NAME, OLD_SRC_NAME) for p in paths]
    r = git("log", "--no-merges", "--format=%ct%x09%h%x09%s", f"{tag}..HEAD", "--", *names)
    if r.returncode:
        raise SystemExit(f"git log に失敗した: {r.stderr.strip()}")
    found = [(int(t), h, title) for t, h, title in (x.split("\t", 2) for x in r.stdout.splitlines())]
    return [c for c in found if any(tree(c[1], p) != tree(f"{c[1]}^", p) for p in paths)]


def published_tag(pid: str, version: str, tools: dict, feeds: dict) -> str:
    """その版のツールを出したときのタグ。本体と一緒に出しただけなら、自分のタグは無い。"""
    own = f"tool-{pid}-v{version}"
    return own if has_tag(own) else f"v{next(feeds[c].core.version for c in tools if tools[c].get(pid) == version)}"


# ---- 判定(通信もファイルも使わない) -------------------------------------------
def running(feeds: dict, bundles: dict) -> dict[str, dict[str, str]]:
    """系統ごとの {ツール: 版}。同梱とフィードの両方にあれば新しいほうが動く。"""
    out = {}
    for channel, feed in feeds.items():
        tools = dict(bundles.get(channel, {}))
        for t in feed.tools.values() if feed else ():
            if t.id not in tools or newer(t.version, tools[t.id]):
                tools[t.id] = t.version
        out[channel] = tools
    return out


def kind(dist: dict, pid: str) -> str:
    if pid in dist["standard"]:
        return "標準"
    where = dist["additional"].get(pid)
    if where is None:
        return "配らない" if pid in dist["excluded"]["tools"] else "**未分類**"
    return {("dev",): "開発版だけ", ("dev", "preview"): "追加(先行版まで)"}.get(tuple(sorted(where)), "追加")


def allowed(dist: dict, pid: str, channel: str) -> bool:
    return pid in dist["standard"] or channel.removesuffix("-app") in dist["additional"].get(pid, [])


def source_state(version: str, published: list[str], is_changed: bool | None) -> str:
    """手元のソースと、公開した版のうち最も新しいものとの関係。"""
    if not published:
        return "未公開"
    last = max(published, key=parse_version)
    if newer(version, last):
        return f"次の版({last} の後)"
    if newer(last, version):
        return f"**公開版 {last} より古い**"
    return {True: "変更あり・版は同じ", False: "公開版と同じ", None: "タグが無く不明"}[is_changed]


def warnings(feeds: dict, tools: dict, dist: dict, core: str, core_changed: bool | None, local: dict, now: datetime) -> list[str]:
    names, out = dict(CHANNELS), []
    for channel, feed in feeds.items():
        if feed is None:
            out.append(f"{names[channel]}の更新情報は、まだ公開していない。")
            continue
        if feed.published is not None and (age := (now.timestamp() - feed.published) // 86400) >= AGE_NOTICE:
            out.append(f"{names[channel]}の更新情報が {age:.0f} 日前のまま。`publish_feed.py refresh` を行う。")
        for pid in sorted(tools[channel]):
            if not allowed(dist, pid, channel):
                out.append(f"`{pid}` は{names[channel]}に載っているが、`distribution.toml` では載せない扱い。")
        missing = [f"`{p}`" for p in dist["additional"] if allowed(dist, p, channel) and p not in tools[channel]]
        if missing:
            out.append(f"{names[channel]}に載せてよいが、まだ出していない: {' / '.join(missing)}")
    order = [(names[c], feeds[c].core.version) for c, _ in CHANNELS if feeds.get(c)]
    for (a, va), (b, vb) in zip(order, order[1:], strict=False):
        if newer(va, vb):
            out.append(f"{b}の本体({vb})が、{a}({va})より古い。")
    if core_changed:
        out.append(f"手元の本体は公開後に変わっているが、番号は {core} のまま。出す前に上げる。")
    out += [f"`{p}` が `distribution.toml` に無い。" for p in local if kind(dist, p) == "**未分類**"]
    return out


def merge_changes(found: dict[str, list[tuple[int, str, str]]]) -> list[tuple[int, str, str, list[str]]]:
    """対象ごとのコミットを、コミットごとの (時刻, 番号, 題名, 対象) にまとめる。新しい順。"""
    out: dict[str, tuple] = {}
    for target, rows in found.items():
        for when, commit, title in rows:
            out.setdefault(commit, (when, commit, title, []))[3].append(target)
    return sorted(out.values(), key=lambda r: r[0], reverse=True)


# ---- 書く ---------------------------------------------------------------------
def table(head: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(r) + " |" for r in (head, ["---"] * len(head), *rows)]


def render(feeds: dict, bundles: dict, dist: dict, core: str, core_changed: bool | None,
           local: dict[str, tuple[str, bool | None]], now: datetime, source: str,
           found: dict[str, list[tuple[int, str, str]]] | None = None, dirty: list[str] | None = None) -> str:
    """local は手元のツールの {id: (版, 公開後に変わったか)}。found は公開後のコミットを {対象: 一覧} で、
    dirty はコミット前の変更がある対象を渡す。対象は "本体" かツールの id。"""
    tools = running(feeds, bundles)

    def day(feed, days=0):
        return "不明" if feed.published is None else f"{datetime.fromtimestamp(feed.published) + timedelta(days=days):%Y-%m-%d}"

    def row(label, value):
        return [label, *(value(feeds[c]) if feeds[c] else "未公開" for c, _ in CHANNELS)]

    def limit(i):
        def value(f):
            return "無し(この版には期限の仕組みが無い)" if not newer(f.core.version, NO_EXPIRY) else day(f, f.expiry[i])
        return value

    def cell(pid, channel):
        if pid in tools[channel]:
            return tools[channel][pid]
        return "未公開" if allowed(dist, pid, channel) else "—"

    def blocked(f):
        return "<br>".join(f"{b['id']} {b['min']}〜{b['max']}" for b in f.blocked) or "無し"

    cores = [f.core.version for f in feeds.values() if f]
    order = [*dist["standard"], *dist["additional"]]
    order += sorted(set(local) - set(order) - set(dist["excluded"]["tools"]))
    names = [n for _, n in CHANNELS]
    notes = warnings(feeds, tools, dist, core, core_changed, local, now)
    rows = []
    for pid in order:
        version, is_changed = local.get(pid, ("無い", None))
        published = [t[pid] for t in tools.values() if pid in t]
        rows.append([f"`{pid}`", kind(dist, pid), *(cell(pid, c) for c, _ in CHANNELS), version,
                     source_state(version, published, is_changed) if pid in local else "**ソースが無い**"])
    every = {p for p in found or {} if p != CORE}

    def targets(names):
        """公開済みのツールすべてにかかるものは、1つにまとめる。"""
        ids = [p for p in names if p != CORE]
        label = [f"全ツール({len(every)}個)"] if len(every) > 1 and set(ids) == every else [f"`{p}`" for p in ids]
        return " / ".join([CORE] * (CORE in names) + label)

    listed = [["コミット前", "(まだコミットしていない変更)", targets(dirty)]] if dirty else []
    listed += [[f"{datetime.fromtimestamp(t):%Y-%m-%d}", f"{title.replace('|', chr(92) + '|')}(`{commit}`)", targets(names)]
               for t, commit, title, names in merge_changes(found or {})]
    return "\n".join([
        "# 配布の状況早見表", "",
        "**自動で作ったもの。手で直さない。** 作り直すには `python src\\app\\tools\\status.py` を実行する。", "",
        f"- 作った日時: {now:%Y-%m-%d %H:%M}(これより後の公開や変更は入っていない)",
        f"- 読んだもの: {source}、`src\\app\\distribution.toml`、手元のソースと Git のタグ", "",
        "## 気をつけること", "", *([f"- {n}" for n in notes] or ["無し"]), "",
        "## 本体", "",
        *table(["", *names], [
            row("**動いている想定の版**", lambda f: f"**{f.core.version}**"),
            row("最終更新(更新情報の日付)", day),
            row("警告が出る日", limit(0)), row("使えなくなる日", limit(1)),
            row("使用停止にした版", blocked), row("カスタムツール", lambda f: "**すべて停止中**" if f.custom_stop is not None else "使える"),
            row("更新情報の番号(serial)", lambda f: str(f.serial))]), "",
        f"手元のソース: **{core}**({source_state(core, cores, core_changed)})", "",
        "「動いている想定の版」は、更新を受け取り終えた人の版。まだ更新していない人は、これより古い。", "",
        "## 公開後の変更", "",
        "手元のソースにあり、まだどの系統にも出していないもの。本体・ツールごとに、最も新しい公開版と比べる。", "",
        *(table(["日付", "変更", "対象"], listed) if listed else ["無し"]), "",
        "公開した版の変更点は、本体は `src\\public\\CHANGELOG.md`、ツールは各フォルダの `changes.json` にある。", "",
        "## ツール", "",
        *table(["ツール", "扱い", *names, "手元", "手元の状態"], rows), "",
        "- **番号**: その系統で使える版。追加ツールは、通常版では「ツールを追加」から入れた人だけが使う。",
        "- **未公開**: 載せてよい扱いだが、まだ出していない。 **—**: その系統には載せない。",
        "- **変更あり・版は同じ**: 公開した後にソースが変わった。出す前に番号を上げる。",
        f"- 配らないもの: {' / '.join(f'`{p}`' for p in dist['excluded']['tools'])}", ""])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--site", type=Path, help="プッシュする前の GitHub Pages のフォルダ")
    a = ap.parse_args()
    if not OUT.parent.is_dir():
        raise SystemExit("doc_v2 が無い。開発用のリポジトリで動かす")
    if a.site is not None and not (a.site / "feed" / "v1").is_dir():
        raise SystemExit(f"更新情報が無い: {a.site}")
    keys = json.loads(KEYS_FILE.read_text(encoding="utf-8"))
    feeds = {c: load_feed(c, keys, a.site) for c, _ in CHANNELS}
    bundles = {c: bundled(f, a.site) for c, f in feeds.items() if f}
    dist, tools = distribution(), running(feeds, bundles)
    core = json.loads((APP / "version.json").read_text(encoding="utf-8"))["version"]

    last = max((f.core.version for f in feeds.values() if f), key=parse_version)
    scope = {CORE: CORE_PATHS}                  # 対象ごとの、ソースのフォルダからの相対パス
    found = {CORE: commits(f"v{last}", *CORE_PATHS)} if has_tag(f"v{last}") else {}
    local = {}
    for f in sorted((APP / "plugins").glob("*/plugin.toml")):
        plugin = tomllib.loads(f.read_text(encoding="utf-8"))["plugin"]
        pid, version = plugin["id"], plugin["version"]
        is_changed, path = None, f"app/plugins/{pid}"
        published = [t[pid] for t in tools.values() if pid in t]
        if published:
            newest = max(published, key=parse_version)
            tag = published_tag(pid, newest, tools, feeds)
            if has_tag(tag):
                scope[pid], found[pid] = (path,), commits(tag, path)
            if version in published:
                is_changed = changed(published_tag(pid, version, tools, feeds), path)
        local[pid] = (version, is_changed)
    dirty = [target for target, paths in scope.items() if uncommitted(*paths)]
    source = "手元の GitHub Pages のフォルダの更新情報(**プッシュ前のことがある**)" if a.site else "公開中の更新情報"
    text = render(feeds, bundles, dist, core, changed(f"v{core}", *CORE_PATHS), local, datetime.now(), source,
                  found, dirty)
    OUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"書いた: {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
