"""更新情報(フィード)を作って署名する(doc_v2/build/06_update_feed.md、手順は 05_distribution.md §5)。

鍵を作る(1回だけ)。公開鍵は core\\data\\update_keys.json へ書き、秘密鍵はパスフレーズ付きで --out へ書く:
    python prototype\\app\\tools\\publish_feed.py keygen k1 --out D:\\keys\\k1.pem

秘密鍵(控えから取り出したものなど)が開けて、登録した公開鍵と対になっているかを確かめる。鍵の中身は表示しない:
    python prototype\\app\\tools\\publish_feed.py checkkey k1 --key-file D:\\keys\\k1.pem

フィードを作る。GitHub で公開したリリースの実物を取得し、大きさとハッシュを計算して <site>\\feed\\v1\\<系統>.json へ書く:
    python prototype\\app\\tools\\publish_feed.py make dev --site <GitHub Pages のフォルダ> --key-file D:\\keys\\k1.pem ^
        --core 0.2.0 --notes notes.json --tool heart_rate=0.2.1

昇格(ほかの系統に載っている本体・ツールをそのまま載せる):
    python prototype\\app\\tools\\publish_feed.py make preview --from dev --site ... --key-file ...

notes.json は {"core": {"en-GB": "…", "ja": "…"}, "heart_rate": {…}}。--news / --blocked は、その項目を丸ごと置き換える JSON の配列。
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

from core.manifest import SUPPORTED_API  # noqa: E402
from core.update_rules import CHANNELS, FORMAT, FeedError, newer, parse_version, read_feed, verify  # noqa: E402

RELEASES = "https://github.com/yuina-xyz/yuina-vrc-tools/releases/download"
KEYS_FILE = APP / "core" / "data" / "update_keys.json"
LANGS = ("en-GB", "ja")


class PublishError(Exception):
    pass


def distribution() -> dict:
    return tomllib.loads((APP / "distribution.toml").read_text(encoding="utf-8"))


def allowed(dist: dict, pid: str, channel: str) -> bool:
    """その系統のフィードに載せてよいツールか。標準ツールは、ツールだけの直しを届けるためにどの系統にも載せられる。"""
    return pid in dist["standard"] or channel in dist["additional"].get(pid, [])


def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as r:
        return r.read()


def package(url: str, data: bytes) -> dict:
    return {"url": url, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


# ---- 中身を作る ---------------------------------------------------------------
def core_entry(version: str, notes: dict, get=download) -> dict:
    code_url, setup_url = f"{RELEASES}/v{version}/YuinaVrcTools-code.zip", f"{RELEASES}/v{version}/YuinaVrcTools-setup.exe"
    code, setup = get(code_url), get(setup_url)
    with zipfile.ZipFile(io.BytesIO(code)) as z:
        info = json.loads(z.read("version.json"))
    if info.get("version") != version:
        raise PublishError(f"コードの zip の版が {info.get('version')} で、{version} ではない")
    if not info.get("base"):
        raise PublishError("コードの zip の version.json に土台の番号(base)が無い")
    return {"version": version, "base": info["base"], "code": package(code_url, code),
            "installer": package(setup_url, setup), "notes": notes}


def tool_entry(pid: str, version: str, min_core: str, notes: dict, get=download) -> dict:
    url = f"{RELEASES}/tool-{pid}-v{version}/{pid}-{version}.zip"
    data = get(url)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        plugin = tomllib.loads(z.read("plugin.toml").decode("utf-8"))["plugin"]
    if plugin.get("id") != pid or plugin.get("version") != version:
        raise PublishError(f"{url} の plugin.toml は {plugin.get('id')} {plugin.get('version')}")

    def texts(key):
        return {"en-GB": plugin.get(key, ""), **plugin.get(f"{key}_i18n", {})}
    return {"id": pid, "version": version, "api_version": int(str(plugin.get("api_version", SUPPORTED_API)).split(".")[0]),
            "min_core": min_core, **package(url, data), "name": texts("name"), "summary": texts("description"),
            "notes": notes}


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
    out += [f"{k} の版 {v!r} が数字3つではない" for k, v in now.items() if parse_version(v) is None]
    for k, v in (versions(old) if old else {}).items():
        if k in now and newer(v, now[k]):
            out.append(f"{k} の版が {v} から {now[k]} へ下がる")
    rank = {c: i for i, c in enumerate(CHANNELS)}
    for name, feed in others.items():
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
    texts = [("core.notes", new["core"].get("notes"))]
    texts += [(f"{t['id']}.{k}", t.get(k)) for t in new.get("tools", []) for k in ("name", "summary", "notes")]
    texts += [(f"blocked {b.get('id')}", b.get("reason")) for b in new.get("blocked", [])]
    texts += [(f"news {n.get('date')} {k}", n.get(k)) for n in new.get("news", []) for k in ("title", "body")]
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


def keygen(name: str, out: Path, passphrase: str, keys_file: Path = KEYS_FILE) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import (BestAvailableEncryption, Encoding, PrivateFormat,
                                                              PublicFormat)
    keys = json.loads(keys_file.read_text(encoding="utf-8"))
    if name not in keys:
        raise PublishError(f"鍵の名前は {' / '.join(keys)} のどれか")
    if keys[name]:
        raise PublishError(f"{name} の公開鍵はもう {keys_file.name} にある。配ったあとで替えると更新が届かなくなる")
    if not passphrase:
        raise PublishError("パスフレーズを空にしない")
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, BestAvailableEncryption(passphrase.encode("utf-8")))
    with open(out, "xb") as f:                           # 既にあるファイルは上書きしない
        f.write(pem)
    keys[name] = base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
    keys_file.write_text(json.dumps(keys, indent=2) + "\n", encoding="utf-8", newline="\n")


def check_key(name: str, private_key, keys: dict) -> None:
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    public = base64.b64encode(private_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()
    if public != keys.get(name):
        raise PublishError(f"開けたが、登録してある {name} の公開鍵と対になっていない")


# ---- コマンド -----------------------------------------------------------------
def _json(path) -> object:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def make(a, keys: dict, private_key, get=download) -> dict:
    """フィードを作って書き出し、中身を返す。1つでも問題があれば何も書かない。"""
    folder = Path(a.site) / "feed" / "v1"
    current = {}
    for c in CHANNELS:
        f = folder / f"{c}.json"
        if f.exists():
            current[c] = verify(f.read_bytes(), keys)
    old, dist = current.get(a.channel), distribution()
    notes = _json(a.notes) if a.notes else {}
    new = {"format": FORMAT, "channel": a.channel, "serial": (old["serial"] if old else 0) + 1,
           "published_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "core": old["core"] if old else None, "blocked": old.get("blocked", []) if old else [],
           "tools": list(old.get("tools", [])) if old else [], "news": old.get("news", []) if old else []}
    if a.source:
        if a.source not in current:
            raise PublishError(f"{a.source} のフィードがまだ無い")
        src = current[a.source]
        new["core"] = src["core"]
        moved = [t for t in src.get("tools", []) if allowed(dist, t["id"], a.channel)]
        new["tools"] = [t for t in new["tools"] if t["id"] not in {x["id"] for x in moved}] + moved
    if a.core:
        new["core"] = core_entry(a.core, notes.get("core", {}), get)
    if new["core"] is None:
        raise PublishError("最初の1回は --core か --from で本体の版を指定する")
    for spec in a.tool:
        pid, _, version = spec.partition("=")
        entry = tool_entry(pid, version, a.min_core or new["core"]["version"], notes.get(pid, {}), get)
        new["tools"] = [t for t in new["tools"] if t["id"] != pid] + [entry]
    new["tools"] = sorted((t for t in new["tools"] if t["id"] not in a.remove_tool), key=lambda t: t["id"])
    if a.news:
        new["news"] = _json(a.news)
    if a.blocked:
        new["blocked"] = _json(a.blocked)
    found = problems(new, old, {c: d for c, d in current.items() if c != a.channel}, dist)
    if found:
        raise PublishError("公開できない:\n  - " + "\n  - ".join(found))
    raw = sign(new, a.key, private_key)
    read = read_feed(verify(raw, keys), a.channel, new["serial"])        # 本体と同じ読み方で確かめる
    if len(read.tools) != len(new["tools"]) or len(read.blocked) != len(new["blocked"]):
        raise PublishError("本体が読み飛ばす項目がある(ツールの api_version や使用停止の書き方を確かめる)")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{a.channel}.json").write_bytes(raw)
    return new


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="command", required=True)
    k = sub.add_parser("keygen")
    k.add_argument("name")
    k.add_argument("--out", required=True)
    c = sub.add_parser("checkkey")
    c.add_argument("name", choices=("k1", "k2"))
    c.add_argument("--key-file", required=True)
    m = sub.add_parser("make")
    m.add_argument("channel", choices=CHANNELS)
    m.add_argument("--site", required=True)
    m.add_argument("--key", default="k1")
    m.add_argument("--key-file", required=True)
    m.add_argument("--from", dest="source", choices=CHANNELS)
    m.add_argument("--core")
    m.add_argument("--tool", action="append", default=[], metavar="ID=版")
    m.add_argument("--min-core", help="--tool で載せるツールに必要な本体の版(省略時は、このフィードの本体の版)")
    m.add_argument("--remove-tool", action="append", default=[], metavar="ID")
    m.add_argument("--notes")
    m.add_argument("--news")
    m.add_argument("--blocked")
    a = ap.parse_args()
    try:
        if a.command == "keygen":
            first = getpass.getpass("新しいパスフレーズ: ")
            if first != getpass.getpass("もう一度: "):
                raise PublishError("パスフレーズが一致しない")
            keygen(a.name, Path(a.out), first)
            print(f"秘密鍵: {a.out}\n公開鍵を {KEYS_FILE} に書きました")
            return 0
        keys = {k: v for k, v in _json(KEYS_FILE).items() if v}
        if a.command == "checkkey":
            check_key(a.name, load_private(Path(a.key_file), getpass.getpass("パスフレーズ: ")), keys)
            print(f"問題ありません。開けて、登録してある {a.name} の公開鍵と対になっています。")
            return 0
        new = make(a, keys, load_private(Path(a.key_file), getpass.getpass("パスフレーズ: ")))
    except (PublishError, FeedError, OSError, KeyError, ValueError) as e:
        print(f"中止しました: {e}", file=sys.stderr)
        return 1
    print(f"{a.channel}: serial {new['serial']}、本体 {new['core']['version']}、"
          + (", ".join(f"{t['id']} {t['version']}" for t in new["tools"]) or "ツールなし"))
    print("差分を確かめてから、GitHub Pages のリポジトリへコミットしてプッシュしてください。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
