"""更新情報(フィード)を作って署名する(doc_v2/build/06_update_feed.md、手順は 05_distribution.md §5)。

鍵を作る(1回だけ)。公開鍵は core\\data\\update_keys.json へ書き、秘密鍵はパスフレーズ付きで --out へ書く:
    python src\\app\\tools\\publish_feed.py keygen k1 --out D:\\keys\\k1.pem

秘密鍵(控えから取り出したものなど)が開けて、登録した公開鍵と対になっているかを確かめる。鍵の中身は表示しない:
    python src\\app\\tools\\publish_feed.py checkkey k1 --key-file D:\\keys\\k1.pem

開発版だけに使う鍵 d1。keygen で作った PC には、そのまま保存される(Windows の暗号化)。ほかの PC では、控えから1回だけ取り込む:
    python src\\app\\tools\\publish_feed.py keygen d1 --out D:\\keys\\d1.pem
    python src\\app\\tools\\publish_feed.py importkey d1 --key-file D:\\keys\\d1.pem

フィードを作る。GitHub で公開したリリースの実物を取得し、大きさとハッシュを計算して <site>\\feed\\v1\\<系統>.json へ書く:
    python src\\app\\tools\\publish_feed.py make preview --site <GitHub Pages のフォルダ> --key-file D:\\keys\\k1.pem ^
        --core 0.2.0 --tool heart_rate=0.2.1

昇格(ほかの系統に載っている本体・ツールをそのまま載せる):
    python src\\app\\tools\\publish_feed.py make stable --from preview --site ... --key-file ...

開発用のアプリへ出す。手元で作った zip(build.py --dev)を <site> へ写し、そのアドレスを載せる。ふだんは release_dev.py が呼ぶ。
--zip は本体を出すときだけ付ける。--tool-zip は、中身が変わっていないものを渡しても構わない:
    python src\\app\\tools\\publish_feed.py make dev-app --zip dist\\YuinaVrcTools-Dev-code.zip ^
        --tool-zip dist\\dev-tools\\mixer-0.2.1.zip --site ... --key d1

中身を変えずに、すべての系統の日付を新しくする。新しい版が無い月も、期限(16_updater.md §5.1)のために行う:
    python src\\app\\tools\\publish_feed.py refresh --site ... --key-file ...

カスタムツールをすべて止める(安全のための最後の手段)。全員に届くよう refresh で行う。解除は --custom-resume:
    python src\\app\\tools\\publish_feed.py refresh --site ... --key-file ... --custom-stop reason.json

重大な不具合のある版を使わせない(使用停止)。解除は --unblock。本体は core、両端を含む:
    python src\\app\\tools\\publish_feed.py refresh --site ... --key-file ... --block mixer=0.2.0-0.2.3 --reason reason.json

ツールの配布を終える。180日は使え、その間に理由が出る:
    python src\\app\\tools\\publish_feed.py make stable --site ... --key-file ... --retire heart_rate --reason reason.json

ツールの役目を別のツールに引き継ぐ(統合・分離・名前の変更など)。「元=先:お知らせの id」。先のツールとお知らせも同時に出す:
    python src\\app\\tools\\publish_feed.py make preview --site ... --key-file ... --tool new_tool=0.1.0 ^
        --hand-over old_a,old_b=new_tool:2027-03-merge --news news.json

過去の版と期限の日付(past・ended)は、前の更新情報から自動で作る。安定版を変えたら、先行版の更新情報も一緒に作り直す。

変更点の文は、zip に入っている更新履歴(changes.json)から、その版のものを取る。--blocked は、その項目を丸ごと置き換える JSON の配列。
お知らせは --news で足す(JSON の配列。id が同じものは置き換える)。取り下げは --remove-news。全員へ知らせるときは refresh で行う:
    python src\\app\\tools\\publish_feed.py refresh --site ... --key-file ... --news news.json
GitHub Pages へのコミットとプッシュは行わない。差分を見てから手で行う。
"""

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import io
import json
import sys
import tomllib
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tools"))

import key_store  # noqa: E402

from core import bundled, changes, guard  # noqa: E402
from core.manifest import SUPPORTED_API, is_custom  # noqa: E402
from core.update_rules import (CHANNELS, DEV_CHANNEL, DEV_KEYS, FORMAT, HANDOVER_SINCE, NEWS_ID, NEWS_MAX, OLD_DAYS, PIN_SINCE,  # noqa: E402
                               STOP_DAYS_MIN, FeedError, newer, parse_time, parse_version, read_feed, verify)

RELEASES = "https://github.com/yuina-xyz/yuina-vrc-tools/releases/download"
KEYS_FILE = APP / "core" / "data" / "update_keys.json"
LANGS = ("en-GB", "ja")
CORE_CHANGES = "core/data/changes.json"
KEYS_IN_ZIP = "core/data/update_keys.json"
BUNDLED = "plugins_bundled/"
LEGACY = "dev"                       # 0.1.1 で開発者版を選んだ人だけが読む。安定版の写しにする
ALL = (*CHANNELS, LEGACY)
PAGES = "https://yuina-xyz.github.io/yuina-vrc-tools"
DEV_ZIPS_KEEP = 3                    # 取りに行く途中の人がいるので、更新情報に無くなった版の zip も少し残す
RELEASES_MAX = 50
STOP_DAYS_MAX = 730


class PublishError(Exception):
    pass


def distribution() -> dict:
    return tomllib.loads((APP / "distribution.toml").read_text(encoding="utf-8"))


def allowed(dist: dict, pid: str, channel: str) -> bool:
    """その系統のフィードに載せてよいツールか。標準ツールは、ツールだけの直しを届けるためにどの系統にも載せられる。"""
    return pid in dist["standard"] or channel.removesuffix("-app") in dist["additional"].get(pid, [])


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.read()


def package(url: str, data: bytes) -> dict:
    return {"url": url, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


# ---- 中身を作る ---------------------------------------------------------------
def notes_in(z: zipfile.ZipFile, name: str, version: str) -> dict:
    """zip の中の更新履歴から、その版の文を取る。"""
    notes = changes.notes_of(changes.parse(z.read(name)) if name in z.namelist() else [], version)
    if not notes:
        raise PublishError(f"zip の {name} に {version} の変更点が無い")
    return notes


def core_entry(version: str, get=download) -> dict:
    code_url, setup_url = f"{RELEASES}/v{version}/YuinaVrcTools-code.zip", f"{RELEASES}/v{version}/YuinaVrcTools-setup.exe"
    code, setup = get(code_url), get(setup_url)
    with zipfile.ZipFile(io.BytesIO(code)) as z:
        info = json.loads(z.read("version.json"))
        if info.get("version") != version:
            raise PublishError(f"コードの zip の版が {info.get('version')} で、{version} ではない")
        notes = notes_in(z, CORE_CHANGES, version)
    if not info.get("base"):
        raise PublishError("コードの zip の version.json に土台の番号(base)が無い")
    return {"version": version, "base": info["base"], "code": package(code_url, code),
            "installer": package(setup_url, setup), "notes": notes}


def dev_entry(data: bytes) -> dict:
    """開発用のアプリの更新。zip は手元のもので、インストーラーは公開側に置かない(05_distribution.md §3.1)。"""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = json.loads(z.read("version.json"))
        if not any(n.startswith("plugins_bundled/") for n in z.namelist()):
            raise PublishError("本体のコードの zip ではない")
        version, commit = str(info.get("version")), str(info.get("commit") or "")
        notes = notes_in(z, CORE_CHANGES, version)
    if parse_version(version) is None or not info.get("base"):
        raise PublishError("zip の version.json に、版か土台の番号が無い")
    if not info.get("dev"):
        raise PublishError("開発用に作った zip ではない(build.py --dev で作る)")
    if not commit or commit.endswith("-dirty"):
        raise PublishError("コミットしていない変更が入った zip。コミットしてから作り直す")
    url = f"{PAGES}/feed/v1/{DEV_CHANNEL}/{dev_zip_name(version)}"
    return {"version": version, "base": info["base"], "code": package(url, data), "notes": notes}


def dev_zip_name(version: str) -> str:
    return f"YuinaVrcTools-Dev-code-{version}.zip"


def local_zip(folder: Path, tool: dict) -> Path:
    """開発用のアプリの更新情報の隣に置いた、ツールの zip。"""
    return folder / DEV_CHANNEL / tool["url"].rsplit("/", 1)[1]


def linked_zips(feed: dict) -> set[str]:
    """更新情報が指している zip の名前。今の版と、選べる過去の版。"""
    rows = [feed["core"]["code"], *feed.get("tools", [])]
    rows += [d["code"] if target == "core" else d for target, past in feed.get("past", {}).items() for d in past]
    return {d["url"].rsplit("/", 1)[1] for d in rows}


def old_zips(names: list[str], linked=frozenset()) -> list[str]:
    """消してよい zip。更新情報が指しているものと、本体とツールごとに新しい順に DEV_ZIPS_KEEP 個を残す。"""
    groups: dict[str, list] = {}
    for n in names:
        target, _, version = n.removesuffix(".zip").rpartition("-")
        if (v := parse_version(version)) is not None:
            groups.setdefault(target, []).append((v, n))
    return [n for rows in groups.values() for _, n in sorted(rows, reverse=True)[DEV_ZIPS_KEEP:]
            if n not in linked]


def tool_url(channel: str, pid: str, version: str) -> str:
    if channel == DEV_CHANNEL:
        return f"{PAGES}/feed/v1/{DEV_CHANNEL}/{pid}-{version}.zip"
    return f"{RELEASES}/tool-{pid}-v{version}/{pid}-{version}.zip"


def plugin_in(data: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return tomllib.loads(z.read("plugin.toml").decode("utf-8"))["plugin"]


def tool_entry(url: str, data: bytes) -> dict:
    """ツールの zip から、更新情報に載せる項目を作る。"""
    plugin = plugin_in(data)
    pid, version, min_core = str(plugin.get("id")), str(plugin.get("version")), plugin.get("min_core")
    if url.rsplit("/", 1)[1] != f"{pid}-{version}.zip":
        raise PublishError(f"{url} の plugin.toml は {pid} {version}")
    if parse_version(min_core) is None:
        raise PublishError(f"{pid} の plugin.toml に min_core(必要な本体の版)が無い")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        notes = notes_in(z, "changes.json", version)

    def texts(key):
        return {"en-GB": plugin.get(key, ""), **plugin.get(f"{key}_i18n", {})}
    return {"id": pid, "version": version, "api_version": int(str(plugin.get("api_version", SUPPORTED_API)).split(".")[0]),
            "min_core": min_core, **package(url, data), "name": texts("name"), "summary": texts("description"),
            "notes": notes}


# ---- ツールの中身を比べる -----------------------------------------------------
def content_hash(files: dict[str, bytes]) -> str:
    """zip の作り方(圧縮の違い)によらない、中身のハッシュ。本体が起動の直前に比べるものと同じ(17_tool_guard.md §2)。"""
    return guard.digest((rel, hashlib.sha256(data).digest()) for rel, data in files.items())


def tool_content(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return content_hash({n: z.read(n) for n in z.namelist() if not n.endswith("/")})


def bundled_tools(data: bytes) -> dict[str, tuple[dict, str]]:
    """コードの zip に入っているツールの {id: (plugin.toml の [plugin], 中身のハッシュ)}。"""
    files: dict[str, dict[str, bytes]] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for n in z.namelist():
            if n.startswith(BUNDLED) and not n.endswith("/"):
                pid, _, rel = n.removeprefix(BUNDLED).partition("/")
                files.setdefault(pid, {})[rel] = z.read(n)
    return {pid: (tomllib.loads(f["plugin.toml"].decode("utf-8"))["plugin"], content_hash(f)) for pid, f in files.items()}


def dropped_files(data: bytes) -> list[str]:
    """zip に入っているが、配置すると残らないもの。あると、正しく入れても中身が違うことになる。"""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return [n for n in z.namelist() if not n.endswith("/") and not bundled.distributable(n.partition(BUNDLED)[2].partition("/")[2]
                if n.startswith(BUNDLED) else n)]


def add_hashes(hashes: dict, rows) -> None:
    """rows は (id, 版, 中身のハッシュ)。前からあるものは消さない。古い版のままの人のツールも起動できるようにするため。"""
    for pid, version, content in rows:
        known = hashes.setdefault(pid, {}).setdefault(version, [])
        if content not in known:
            known.append(content)


def rows_in(data: bytes) -> list[tuple[str, str, str]]:
    """本体のコードの zip か、ツールの zip に入っているツールの (id, 版, 中身のハッシュ)。"""
    found = bundled_tools(data)
    if not found and "plugin.toml" in zipfile.ZipFile(io.BytesIO(data)).namelist():
        plugin = plugin_in(data)
        found = {plugin["id"]: (plugin, tool_content(data))}
    return [(pid, plugin["version"], content) for pid, (plugin, content) in found.items()]


def bundle_problems(code: bytes, tools: list[dict], read) -> list[str]:
    """同梱したツールが、更新情報にも同じ中身で載っているか。read は、更新情報の項目から zip の中身を読む関数。

    min_core の無いもの(この仕組みより前に作った本体)は、更新情報に載せずに配っていたので見ない。"""
    out, entries = [], {t["id"]: t for t in tools}
    for pid, (plugin, content) in sorted(bundled_tools(code).items()):
        if "min_core" not in plugin:
            continue
        entry = entries.get(pid)
        if entry is None or newer(plugin["version"], entry["version"]):
            out.append(f"本体に入っている {pid} {plugin['version']} が、更新情報の tools に無い")
        elif entry["version"] == plugin["version"] and tool_content(read(entry)) != content:
            out.append(f"{pid} {plugin['version']} の中身が、本体に入っているものと更新情報で違う")
    return out


# ---- 古い版(06_update_feed.md §2.2) --------------------------------------------
def _entries(feed: dict | None) -> dict[str, dict]:
    """今の版の {対象: 項目}。対象は core かツールの id。"""
    return {"core": feed["core"], **{t["id"]: t for t in feed.get("tools", [])}} if feed else {}


def gone_ids(feed: dict | None) -> set[str]:
    """ほかのツールに引き継いで、配らなくなったもの。"""
    return {p for h in (feed or {}).get("handovers", []) for p in h["from"] if p not in h["to"]}


def _seed_ended(feed: dict) -> dict:
    """この仕組みより前に出した開発版の本体は、releases の日付から数える。"""
    rows = feed.get("releases", [])
    return {"core": {a["version"]: b["released_at"] for a, b in zip(rows, rows[1:], strict=False)}} if rows else {}


def history(new: dict, old: dict | None, stable: dict | None = None) -> None:
    """new に past・ended・steady・retired を書く。old は同じ系統の前の中身、stable は先行版を作るときの安定版の中身。"""
    when, now, was, gone = new["published_at"], _entries(new), _entries(old), gone_ids(new)
    past = {t: list(rows) for t, rows in (old or {}).get("past", {}).items()}
    ended = {t: dict(rows) for t, rows in ((old or {}).get("ended") or (_seed_ended(old) if old else {})).items()}
    for target, entry in now.items():
        before = was.get(target)
        if before is None or before["version"] != entry["version"]:
            entry = {**entry, "released_at": when}
        elif "released_at" in before:
            entry = {**entry, "released_at": before["released_at"]}
        now[target] = entry
        if before is not None and before["version"] != entry["version"]:
            past.setdefault(target, []).append(before)
            ended.setdefault(target, {}).setdefault(before["version"], when)
        for v in new.get("hashes", {}).get(target, {}):  # 日付の分からない古い版は、この仕組みで初めて出した日から数える
            if newer(entry["version"], v):
                ended.setdefault(target, {}).setdefault(v, when)
    for target in gone & was.keys():                     # 引き継いだツールの最後の版も、古い版として期限まで使える
        past.setdefault(target, []).append(was[target])
        ended.setdefault(target, {}).setdefault(was[target]["version"], when)
    new["core"], new["tools"] = now["core"], [now[t["id"]] for t in new["tools"]]
    steady, theirs = {}, _entries(stable)
    for target in [*theirs, *(t for t in sorted(gone_ids(stable)) if t not in theirs)]:       # 先行版では、安定版の日付で数える
        if target not in now and target not in gone:
            continue
        entry = theirs.get(target)
        known = {d["version"] for d in past.get(target, [])} | ({now[target]["version"]} if target in now else set())
        past.setdefault(target, []).extend(d for d in (*([entry] if entry else []), *stable.get("past", {}).get(target, []))
                                           if d["version"] not in known)
        dates = ended.setdefault(target, {})
        dates.update(stable.get("ended", {}).get(target, {}))
        if entry:
            steady[target] = entry["version"]
            dates.pop(entry["version"], None)
    limit = parse_time(when) - new.get("old_days", OLD_DAYS) * 86400

    def selectable(target, d):
        since = ended.get(target, {}).get(d["version"])
        return ((target in gone or newer(now[target]["version"], d["version"])) and (since is None or parse_time(since) > limit)
                and not (target == "core" and newer(PIN_SINCE, d["version"])))
    def ordered(rows):
        return sorted(rows, key=lambda d: parse_version(d["version"]), reverse=True)
    # 引き継いだツールの最後の版は、期限が過ぎても残す。引き継ぎが続いたとき、長く起動していない人が順にたどるため
    past = {t: [d for i, d in enumerate(ordered(rows)) if selectable(t, d) or (t in gone and i == 0)]
            for t, rows in past.items() if t in now or t in gone}
    new["past"] = {t: rows for t, rows in sorted(past.items()) if rows}
    new["ended"] = {t: dates for t, dates in sorted(ended.items()) if dates}
    new["steady"] = steady
    new["retired"] = {t: d for t, d in new.get("retired", {}).items() if t not in now}


def _handover_problems(new: dict, old: dict | None) -> list[str]:
    out, tools, gone = [], {t["id"]: t for t in new.get("tools", [])}, gone_ids(new)
    before = (old or {}).get("handovers", [])
    news = {n.get("id") for n in new.get("news", [])}
    out += [f"引き継ぎ {h['from']} が消えている。まだ引き継いでいない人に届かなくなる" for h in before if h not in new.get("handovers", [])]
    out += [f"{pid} は、ほかのツールに引き継いだ id なので、もう使えない" for pid in sorted(gone & tools.keys())]
    for h in new.get("handovers", []):
        for pid, version in h["to"].items():
            if pid not in tools and pid not in gone:
                out.append(f"引き継ぐ先の {pid} を配っていない")
            elif pid in tools and newer(version, tools[pid]["version"]):
                out.append(f"引き継ぐ先の {pid} が {version} より古い")
            elif h not in before and pid in tools and newer(HANDOVER_SINCE, tools[pid].get("min_core", "0.0.0")):
                out.append(f"引き継ぐ先の {pid} の min_core を {HANDOVER_SINCE} 以上にする。引き継ぎを知らない本体では、元のツールと二重になる")
        if h not in before and h.get("news") not in news:
            out.append(f"引き継ぎ {h['from']} を知らせるお知らせ {h.get('news')!r} が無い")
    return out


# ---- 確かめる(06_update_feed.md §4) ------------------------------------------
def problems(new: dict, old: dict | None, others: dict[str, dict], dist: dict) -> list[str]:
    """公開してはいけない理由。old は同じ系統のいまの中身、others はほかの系統の中身。"""
    out = []
    channel = new["channel"]

    def versions(feed):
        return {"core": feed["core"]["version"], **{t["id"]: t["version"] for t in feed.get("tools", [])}}
    now = versions(new)
    ids = [t["id"] for t in new.get("tools", [])]
    out += [f"{pid} が2回載っている" for pid in sorted({x for x in ids if ids.count(x) > 1})]
    out += [f"{pid} はカスタムツールの名前なので配れない" for pid in ids if is_custom(pid)]
    hashes = new.get("hashes", {})                       # この仕組みより前に出したものには、欄ごと無い
    out += [f"{t['id']} {t['version']} の中身のハッシュ(hashes)が無い。このまま出すと起動できなくなる"
            for t in new.get("tools", []) if "hashes" in new and not hashes.get(t["id"], {}).get(t["version"])]
    for pid, kept in (old or {}).get("hashes", {}).items():
        out += [f"{pid} {v} のハッシュが消えている。その版のままの人が起動できなくなる" for v, known in kept.items()
                if not set(known) <= set(hashes.get(pid, {}).get(v, []))]
    if channel != LEGACY:
        out += [f"{pid} を配るのをやめるなら、--retire で理由を付ける。黙って消すと、更新も期限も届かなくなる"
                for pid in (versions(old) if old else {})
                if pid not in now and pid not in new.get("retired", {}) and pid not in gone_ids(new)]
        out += _handover_problems(new, old)
    out += [f"{k} の版 {v!r} が数字3つではない" for k, v in now.items() if parse_version(v) is None]
    for k, v in (versions(old) if old else {}).items():
        if k in now and newer(v, now[k]):
            out.append(f"{k} の版が {v} から {now[k]} へ下がる")
    if old and old["core"]["version"] == new["core"]["version"] and old["core"].get("code") != new["core"].get("code"):
        out.append(f"core {now['core']} の中身が、前に出したものと違う。同じ番号のまま差し替えず、版を上げる")
    rank = {c: i for i, c in enumerate(CHANNELS)}
    for name, feed in others.items():
        if LEGACY in (name, channel):                     # 安定版の写しなので、新旧を比べない
            continue
        for k, v in versions(feed).items():
            if k not in now:
                continue
            safer, riskier = (now[k], v) if rank[channel] < rank[name] else (v, now[k])
            if newer(safer, riskier):
                out.append(f"{k}: {channel} の {now[k]} と {name} の {v} で、安定した系統の方が新しくなる")
    for b in new.get("blocked", []):
        lo, hi = parse_version(b.get("min")), parse_version(b.get("max"))
        if lo is None or hi is None or lo > hi:
            out.append(f"使用停止の範囲が正しくない: {b}")
        elif b.get("id") in now and parse_version(now[b["id"]]) and lo <= parse_version(now[b["id"]]) <= hi:
            out.append(f"{b['id']} {now[b['id']]} は使用停止の範囲に入っていて、逃げ先が無い")
    out += [f"{pid} は {channel} で配らないツール" for pid in ids if not allowed(dist, pid, channel)]
    if days := new.get("expiry"):
        warn, stop = days.get("warn_days"), days.get("stop_days")
        if not (type(warn) is int and type(stop) is int and 0 < warn < stop and STOP_DAYS_MIN <= stop <= STOP_DAYS_MAX):
            out.append(f"期限の日数が正しくない: {days}(停止は {STOP_DAYS_MIN}〜{STOP_DAYS_MAX}日、警告はそれより短く)")
    if channel == LEGACY:                                # 0.1.1 で開発者版を選んだ人のためだけに残してある
        stable = others.get("stable")
        if stable is None or any(new.get(k) != stable.get(k) for k in ("core", "tools", "blocked")):
            out.append("dev のフィードは安定版と同じ中身にする(開発中の版は公開側で配らない)。--from stable で作る")
    texts = [("core.notes", new["core"].get("notes"))]
    texts += [(f"{t['id']}.{k}", t.get(k)) for t in new.get("tools", []) for k in ("name", "summary", "notes")]
    texts += [(f"retired {pid}", d.get("reason")) for pid, d in new.get("retired", {}).items()]
    texts += [(f"blocked {b.get('id')}", b.get("reason")) for b in new.get("blocked", [])]
    if (stop := new.get("custom_stop")) is not None:
        texts.append(("custom_stop", stop.get("reason")))
    news = new.get("news", [])
    for n in news:
        if not NEWS_ID.fullmatch(str(n.get("id"))) or type(n.get("important", False)) is not bool:
            out.append(f"お知らせの id か important が正しくない: {n.get('id')!r}")
        try:
            datetime.strptime(str(n.get("date")), "%Y-%m-%d")
        except ValueError:
            out.append(f"お知らせ {n.get('id')} の日付が正しくない: {n.get('date')!r}")
    if len({n.get("id") for n in news}) != len(news):
        out.append("お知らせの id が重なっている")
    texts += [(f"news {n.get('id')} {k}", n.get(k)) for n in news for k in ("title", "body")]
    for where, table in texts:
        missing = [x for x in LANGS if not (isinstance(table, dict) and str(table.get(x) or "").strip())]
        if missing:
            out.append(f"{where} の文が無い: {', '.join(missing)}")
    return out


# ---- 署名 ---------------------------------------------------------------------
def sign(data: dict, key_name: str, private_key) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    outer = {"key": key_name, "payload": base64.b64encode(payload).decode(),
             "sig": base64.b64encode(private_key.sign(payload)).decode()}
    return (json.dumps(outer, indent=1) + "\n").encode("utf-8")


def load_private(path: Path, passphrase: str):
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    try:
        return load_pem_private_key(path.read_bytes(), passphrase.encode("utf-8"))
    except (ValueError, TypeError) as e:
        raise PublishError(f"秘密鍵を読めない(パスフレーズ違いなど): {e}") from e


def keygen(name: str, out: Path, passphrase: str, keys_file: Path = KEYS_FILE, replace: bool = False):
    """秘密鍵を out へ書き、公開鍵を登録する。作った鍵を返す。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (BestAvailableEncryption, Encoding, PrivateFormat,
                                                              PublicFormat)
    keys = json.loads(keys_file.read_text(encoding="utf-8"))
    if name not in keys:
        raise PublishError(f"鍵の名前は {' / '.join(keys)} のどれか")
    if replace and name not in DEV_KEYS:
        raise PublishError(f"{name} は替えられない。替えると、配った本体に更新が届かなくなる")
    if keys[name] and not replace:
        raise PublishError(f"{name} の公開鍵はもう {keys_file.name} にある。配ったあとで替えると更新が届かなくなる")
    if not passphrase:
        raise PublishError("パスフレーズを空にしない")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(passphrase.encode("utf-8")))
    with open(out, "xb") as f:                           # 既にあるファイルは上書きしない
        f.write(pem)
    keys[name] = base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
    keys_file.write_text(json.dumps(keys, indent=2) + "\n", encoding="utf-8", newline="\n")
    return key


def check_key(name: str, private_key, keys: dict) -> None:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    public = base64.b64encode(private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
    if public != keys.get(name):
        raise PublishError(f"開けたが、登録してある {name} の公開鍵と対になっていない")


def signing_key(a):
    """署名に使う秘密鍵。開発版の鍵はこの PC に保存したものを使い、ほかはファイルとパスフレーズで開く。"""
    if a.key_file is None:
        if a.key not in DEV_KEYS:
            raise PublishError(f"{a.key} には --key-file が要る")
        return key_store.load(a.key)
    return load_private(Path(a.key_file), getpass.getpass("パスフレーズ: "))


def knows_key(data: bytes, name: str, keys: dict) -> bool:
    """そのコードの zip の本体が、この鍵の署名を受け付けるか。"""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return KEYS_IN_ZIP in z.namelist() and json.loads(z.read(KEYS_IN_ZIP)).get(name) == keys.get(name)


def dev_key_problem(name: str, folder: Path, old: dict | None, new_zip: bytes | None, keys: dict) -> str:
    """開発版の鍵で署名してはいけない理由。今出ている版が鍵を知らないと、協力者に更新が届かなくなる。"""
    if name not in DEV_KEYS or old is None:
        return ""
    now = folder / DEV_CHANNEL / dev_zip_name(old["core"]["version"])
    if not now.exists() or not knows_key(now.read_bytes(), name, keys):
        return f"今出ている {old['core']['version']} は {name} を知らないので、更新が届かなくなる。この回は k1 で署名する"
    if new_zip is not None and not knows_key(new_zip, name, keys):
        return f"出そうとしている zip に {name} の公開鍵が入っていない"
    return ""


# ---- コマンド -----------------------------------------------------------------
def _json(path) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _current(folder: Path, keys: dict) -> dict[str, dict]:
    return {c: verify(f.read_bytes(), keys) for c in ALL if (f := folder / f"{c}.json").exists()}


def _days(a) -> dict | None:
    if a.warn_days is None and a.stop_days is None:
        return None
    if a.warn_days is None or a.stop_days is None:
        raise PublishError("--warn-days と --stop-days は両方書く")
    return {"warn_days": a.warn_days, "stop_days": a.stop_days}


def _signed(new: dict, a, keys: dict, private_key) -> bytes:
    raw = sign(new, a.key, private_key)
    read = read_feed(verify(raw, keys), new["channel"], new["serial"])   # 本体と同じ読み方で確かめる
    if (len(read.tools) != len(new["tools"]) or len(read.blocked) != len(new["blocked"])
            or len(read.news) != len(new.get("news", []))
            or {t: len(rows) for t, rows in read.past.items()} != {t: len(rows) for t, rows in new.get("past", {}).items()}
            or {t: set(d) for t, d in read.ended.items()} != {t: set(d) for t, d in new.get("ended", {}).items()}
            or read.steady != new.get("steady", {}) or set(read.retired) != set(new.get("retired", {}))
            or read.hashes != {p: {v: frozenset(h) for v, h in vs.items()} for p, vs in new.get("hashes", {}).items()}
            or len(read.handovers) != len(new.get("handovers", []))
            or (read.custom_stop is None) != (new.get("custom_stop") is None)):
        raise PublishError("本体が読み飛ばす項目がある(ツールの api_version や使用停止の書き方を確かめる)")
    return raw


def _custom_stop(new: dict, a) -> None:
    """カスタムツールをすべて止める・また使えるようにする(17_tool_guard.md §3)。"""
    if a.custom_stop:
        new["custom_stop"] = {"reason": _json(a.custom_stop)}
    elif a.custom_resume:
        new.pop("custom_stop", None)


def _news(new: dict, a) -> None:
    """お知らせを足す・取り下げる。前からあるものは残し、新しい順に NEWS_MAX 件にする。"""
    rows = _json(a.news) if a.news else []
    gone = {n.get("id") for n in rows} | set(a.remove_news)
    kept = [n for n in new.get("news", []) if n.get("id") not in gone]
    new["news"] = sorted(rows + kept, key=lambda n: str(n.get("date")), reverse=True)[:NEWS_MAX]


def _block(new: dict, a) -> None:
    """使用停止を足す・外す(16_updater.md §5)。"""
    reason = _json(a.reason) if a.reason else None
    rows = [b for b in new["blocked"] if b.get("id") not in a.unblock]
    for spec in a.block:
        target, _, span = spec.partition("=")
        lo, _, hi = span.partition("-")
        if reason is None:
            raise PublishError("--block には、--reason で理由を付ける")
        rows = [b for b in rows if (b["id"], b["min"], b["max"]) != (target, lo, hi or lo)]
        rows.append({"id": target, "min": lo, "max": hi or lo, "reason": reason})
    new["blocked"] = rows


def _hand_over(new: dict, a, source: dict | None) -> None:
    """引き継ぎを足し、元のツールを配るのをやめる。昇格では、先のツールが載ったものを一緒に移す。"""
    tools = {t["id"]: t["version"] for t in new["tools"]}
    if reused := gone_ids(new) & tools.keys():
        raise PublishError(f"ほかのツールに引き継いだ id なので、もう使えない: {', '.join(sorted(reused))}")
    known = [(h["from"], list(h["to"])) for h in new["handovers"]]
    for h in (source or {}).get("handovers", []):
        # 先のツールがさらに引き継がれていることもあるので、途中のものも数える
        reached = tools.keys() | gone_ids(source)
        if (h["from"], list(h["to"])) not in known and all(p in reached for p in h["to"]):
            new["handovers"].append({**h, "at": new["published_at"]})
            if all(n.get("id") != h["news"] for n in new["news"]):
                new["news"] = [*new["news"], *(n for n in source.get("news", []) if n.get("id") == h["news"])]
    for spec in a.hand_over:
        pair, _, news = spec.partition(":")
        left, _, right = pair.partition("=")
        sources, to = [x for x in left.split(",") if x], [x for x in right.split(",") if x]
        if not sources or not to or not news:
            raise PublishError(f"--hand-over は「元,元=先,先:お知らせの id」の形で書く: {spec}")
        if missing := [p for p in (*sources, *to) if p not in tools]:
            raise PublishError(f"引き継ぐ元か先のツールを配っていない: {', '.join(missing)}")
        new["handovers"].append({"from": sources, "to": {p: tools[p] for p in to}, "at": new["published_at"], "news": news})
    new["tools"] = [t for t in new["tools"] if t["id"] not in gone_ids(new)]


def _with_stable(new: dict, old: dict, a, keys: dict, private_key, current: dict) -> bytes:
    """安定版を変えたときに、一緒に作り直す先行版。「安定版で今も最新の版」が変わるため。"""
    preview = {**old, "serial": old["serial"] + 1, "published_at": new["published_at"]}
    history(preview, old, new)
    found = problems(preview, old, {**{c: d for c, d in current.items() if c != "preview"}, "stable": new}, distribution())
    if found:
        raise PublishError("先行版を公開できない:\n  - " + "\n  - ".join(found))
    return _signed(preview, a, keys, private_key)


def _check_removed(a, feeds) -> None:
    if unknown := set(a.remove_news) - {n.get("id") for f in feeds if f for n in f.get("news", [])}:
        raise PublishError(f"取り下げるお知らせが無い: {', '.join(sorted(unknown))}")


def make(a, keys: dict, private_key, get=download) -> dict:
    """フィードを作って書き出し、中身を返す。1つでも問題があれば何も書かない。"""
    folder = Path(a.site) / "feed" / "v1"
    current = _current(folder, keys)
    old, dist = current.get(a.channel), distribution()
    new = {"format": FORMAT, "channel": a.channel, "serial": (old["serial"] if old else 0) + 1,
           "published_at": _now(),
           "core": old["core"] if old else None, "blocked": old.get("blocked", []) if old else [],
           "tools": list(old.get("tools", [])) if old else [], "news": old.get("news", []) if old else [],
           "retired": dict(old.get("retired", {})) if old else {}, "handovers": list(old.get("handovers", [])) if old else []}
    if days := _days(a) or (old or {}).get("expiry"):
        new["expiry"] = days
    if old and "old_days" in old:
        new["old_days"] = old["old_days"]
    if old and "custom_stop" in old:
        new["custom_stop"] = old["custom_stop"]
    _custom_stop(new, a)
    dev = a.channel == DEV_CHANNEL
    if (dev and (a.core or a.source or a.tool)) or (not dev and (a.zip or a.tool_zip)):
        raise PublishError(f"{DEV_CHANNEL} は --zip と --tool-zip で作る。ほかの系統では使わない")
    if a.source == DEV_CHANNEL:
        raise PublishError(f"{DEV_CHANNEL} からは昇格できない。同じソースから通常版を作り、--core で載せる")
    if a.source:
        if a.source not in current:
            raise PublishError(f"{a.source} のフィードがまだ無い")
        src = current[a.source]
        new["core"] = src["core"]
        moved = [t for t in src.get("tools", []) if allowed(dist, t["id"], a.channel)]
        # dev.json は安定版の写し。ほかの系統では、前からあるものを残す
        new["tools"] = [t for t in new["tools"] if t["id"] not in {x["id"] for x in moved} and a.channel != LEGACY] + moved
    code = None
    if a.core:
        new["core"] = core_entry(a.core, get)
        code = get(new["core"]["code"]["url"])
    data = Path(a.zip).read_bytes() if a.zip else None
    if data is not None:
        new["core"], code = dev_entry(data), data
    if problem := dev_key_problem(a.key, folder, old, data, keys) if a.channel == DEV_CHANNEL else "":
        raise PublishError(problem)
    if new["core"] is None:
        raise PublishError("最初の1回は --core・--from・--zip のどれかで本体の版を指定する")
    if a.channel == DEV_CHANNEL:                         # 新しい版を入れない日数を、本体が数えるため(16_updater.md §5.1)
        # 0.2.6 以前の本体が読む。今の本体は ended を使う
        releases = list(old.get("releases", [])) if old else []
        if not old or newer(new["core"]["version"], old["core"]["version"]):
            releases.append({"version": new["core"]["version"], "released_at": new["published_at"]})
        new["releases"] = releases[-RELEASES_MAX:]
    for spec in a.tool:
        pid, _, version = spec.partition("=")
        url = tool_url(a.channel, pid, version)
        new["tools"] = [t for t in new["tools"] if t["id"] != pid] + [tool_entry(url, get(url))]
    made: dict[str, bytes] = {}                          # 公開側へ写すツールの zip
    for f in map(Path, a.tool_zip):
        content = f.read_bytes()
        entry = tool_entry(tool_url(a.channel, plugin_in(content).get("id"), plugin_in(content).get("version")), content)
        before = next((t for t in new["tools"] if t["id"] == entry["id"]), None)
        if before and before["version"] == entry["version"]:
            if tool_content(local_zip(folder, before).read_bytes()) != tool_content(content):
                raise PublishError(f"{entry['id']} の中身が変わったのに、版が {entry['version']} から上がっていない")
            continue                                     # 変わっていないものは、出したときのまま残す
        made[entry["id"]] = content
        new["tools"] = [t for t in new["tools"] if t["id"] != entry["id"]] + [entry]
    for pid in a.retire:
        if pid not in {t["id"] for t in new["tools"]} or not a.reason:
            raise PublishError(f"{pid} は配っていないか、--reason の理由が無い")
        new["retired"][pid] = {"ended_at": new["published_at"], "reason": _json(a.reason)}
    new["tools"] = sorted((t for t in new["tools"] if t["id"] not in a.retire), key=lambda t: t["id"])
    _check_removed(a, [old])
    _news(new, a)
    _hand_over(new, a, current.get(a.source) if a.source else None)
    if a.blocked:
        new["blocked"] = _json(a.blocked)
    _block(new, a)
    new["hashes"] = {pid: {v: list(known) for v, known in versions.items()}
                     for pid, versions in (old or {}).get("hashes", {}).items()}
    zips = [z for z in (code, *made.values()) if z is not None]
    if dev:                                              # 前に出したものは隣に残っている
        zips += [f.read_bytes() for f in sorted((folder / DEV_CHANNEL).glob("*.zip"))]
    else:
        if old and "hashes" not in old:                  # この仕組みより前に出したもの
            zips += [get(x["url"]) for x in (old["core"]["code"], *old.get("tools", []))]
        zips += [get(t["url"]) for t in new["tools"] if t["version"] not in new["hashes"].get(t["id"], {})]
        for c, feed in current.items():                  # 系統を変えた人のツールも確かめられるように
            if c != DEV_CHANNEL:
                add_hashes(new["hashes"], ((p, v, h) for p, vs in feed.get("hashes", {}).items()
                                           for v, known in vs.items() for h in known))
    for z in zips:
        add_hashes(new["hashes"], rows_in(z))
    if a.channel == LEGACY:                              # 安定版の写し。この仕組みを知らない本体だけが読む
        del new["retired"], new["handovers"]
    else:
        history(new, old, current.get("stable") if a.channel == "preview" else None)
    found = [f"zip に、配置すると残らないものが入っている: {n}" for z in (code, *made.values()) if z for n in dropped_files(z)]
    found += problems(new, old, {c: d for c, d in current.items() if c != a.channel}, dist)
    if code is not None:
        found += bundle_problems(code, new["tools"], lambda t: made.get(t["id"]) or (
            local_zip(folder, t).read_bytes() if dev else get(t["url"])))
    if found:
        raise PublishError("公開できない:\n  - " + "\n  - ".join(found))
    raw = _signed(new, a, keys, private_key)
    preview = (_with_stable(new, current["preview"], a, keys, private_key, current)
               if a.channel == "stable" and "preview" in current else None)
    folder.mkdir(parents=True, exist_ok=True)
    if dev:
        near = folder / DEV_CHANNEL
        near.mkdir(exist_ok=True)
        if data is not None:
            (near / dev_zip_name(new["core"]["version"])).write_bytes(data)
        for t in new["tools"]:
            if t["id"] in made:
                local_zip(folder, t).write_bytes(made[t["id"]])
        for f in old_zips([f.name for f in near.glob("*.zip")], linked_zips(new)):
            (near / f).unlink()
    (folder / f"{a.channel}.json").write_bytes(raw)
    if preview is not None:
        (folder / "preview.json").write_bytes(preview)
        print("安定版に合わせて、先行版の更新情報も作り直した。一緒に公開する。")
    if old and a.channel == DEV_CHANNEL and old["core"]["base"] != new["core"]["base"]:
        print(f"注意: 土台が変わった。自動では届かないので、全員へ新しいインストーラーを渡す。期限は {OLD_DAYS}日(0.2.6 以前の本体の人は14日)。")
    return new


def refresh(a, keys: dict, private_key) -> list[dict]:
    """すべての系統を、日付と serial だけ新しくして署名し直す。1つでも問題があれば何も書かない。"""
    folder, days, made = Path(a.site) / "feed" / "v1", _days(a), {}
    current = _current(folder, keys)
    if not current:
        raise PublishError(f"{folder} にフィードが無い")
    _check_removed(a, current.values())
    for channel, old in sorted(current.items(), key=lambda x: x[0] != "stable"):      # 先行版は、新しい安定版に合わせる
        new = {**old, "serial": old["serial"] + 1, "published_at": _now(), **({"expiry": days} if days else {})}
        _custom_stop(new, a)
        _news(new, a)
        _block(new, a)
        if channel != LEGACY:
            history(new, old, made.get("stable") if channel == "preview" else None)
        made[channel] = new
    out = []
    for channel, new in made.items():
        found = problems(new, current[channel], {c: d for c, d in made.items() if c != channel}, distribution())
        if found:
            raise PublishError(f"{channel} を公開できない:\n  - " + "\n  - ".join(found))
        out.append((folder / f"{channel}.json", _signed(new, a, keys, private_key), new))
    for f, raw, _ in out:
        f.write_bytes(raw)
    return [new for _, _, new in out]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("name")
    k.add_argument("--out", required=True)
    k.add_argument("--replace", action="store_true", help="開発版の鍵を作り直す(漏れたとき)。次に出す版は k1 で署名する")
    c = sub.add_parser("checkkey")
    c.add_argument("name", choices=("k1", "k2", *DEV_KEYS))
    c.add_argument("--key-file", help="省略できるのは、この PC に保存した開発版の鍵だけ")
    i = sub.add_parser("importkey")
    i.add_argument("name", choices=DEV_KEYS)
    i.add_argument("--key-file", required=True)
    m = sub.add_parser("make")
    r = sub.add_parser("refresh")
    for p in (m, r):
        p.add_argument("--site", required=True)
        p.add_argument("--key", default="k1")
        p.add_argument("--key-file", help="開発版の鍵では要らない")
        p.add_argument("--warn-days", type=int, help="期限の警告までの日数。書かなければ、前のまま")
        p.add_argument("--stop-days", type=int, help="期限の停止までの日数")
        p.add_argument("--news", metavar="お知らせ.json", help="足すお知らせの配列。id が同じものは置き換える")
        p.add_argument("--remove-news", action="append", default=[], metavar="ID", help="お知らせを取り下げる")
        p.add_argument("--block", action="append", default=[], metavar="対象=最小-最大", help="使用停止。対象は core かツールの id")
        p.add_argument("--unblock", action="append", default=[], metavar="対象")
        p.add_argument("--reason", metavar="理由.json", help="--block・--retire の理由。言語ごとの表")
        x = p.add_mutually_exclusive_group()
        x.add_argument("--custom-stop", metavar="理由.json", help="カスタムツールをすべて止める。理由は言語ごとの表")
        x.add_argument("--custom-resume", action="store_true", help="カスタムツールを、また使えるようにする")
    m.add_argument("channel", choices=ALL)
    m.add_argument("--from", dest="source", choices=CHANNELS)
    m.add_argument("--zip", help=f"{DEV_CHANNEL} に載せる zip")
    m.add_argument("--core")
    m.add_argument("--tool", action="append", default=[], metavar="ID=版")
    m.add_argument("--tool-zip", action="append", default=[], metavar="ファイル", help=f"{DEV_CHANNEL} に載せるツールの zip")
    m.add_argument("--retire", action="append", default=[], metavar="ID", help="ツールの配布を終える")
    m.add_argument("--hand-over", action="append", default=[], metavar="元=先:お知らせの id",
                   help="ツールの役目を別のツールに引き継ぐ。id は , で並べる")
    m.add_argument("--blocked")
    a = ap.parse_args()
    try:
        if a.command == "keygen":
            first = getpass.getpass("新しいパスフレーズ: ")
            if first != getpass.getpass("もう一度: "):
                raise PublishError("パスフレーズが一致しない")
            key = keygen(a.name, Path(a.out), first, replace=a.replace)
            print(f"秘密鍵: {a.out}\n公開鍵を {KEYS_FILE} に書きました")
            if a.name in DEV_KEYS:
                print(f"この PC に保存しました: {key_store.save(a.name, key)}\n"
                      f"{a.out} は控えです。パスフレーズと一緒に KeePassXC へ入れてから、ファイルを消してください。")
            return 0
        keys = {k: v for k, v in _json(KEYS_FILE).items() if v}
        if a.command in ("checkkey", "importkey"):
            a.key = a.name
            private = signing_key(a)
            check_key(a.name, private, keys)
            if a.command == "importkey":
                print(f"この PC に保存しました: {key_store.save(a.name, private)}")
            print(f"問題ありません。開けて、登録してある {a.name} の公開鍵と対になっています。")
            return 0
        private = signing_key(a)
        made = refresh(a, keys, private) if a.command == "refresh" else [make(a, keys, private)]
    except (PublishError, key_store.KeyStoreError, FeedError, OSError, KeyError, ValueError) as e:
        print(f"中止しました: {e}", file=sys.stderr)
        return 1
    for new in made:
        print(f"{new['channel']}: serial {new['serial']}、本体 {new['core']['version']}、"
              + (", ".join(f"{t['id']} {t['version']}" for t in new["tools"]) or "ツールなし"))
    print("差分を確かめてから、GitHub Pages のリポジトリへコミットしてプッシュしてください。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
