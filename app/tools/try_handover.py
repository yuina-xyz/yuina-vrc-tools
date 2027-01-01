"""ツールの引き継ぎ(doc_v2/core/16_updater.md §4.5)を、ダミーのツールで試す。

    python src\\app\\tools\\try_handover.py merge     統合: a と b → c
    python src\\app\\tools\\try_handover.py split     分離: a → b と c
    python src\\app\\tools\\try_handover.py rename    名前の変更: a → b
    python src\\app\\tools\\try_handover.py absorb    吸収: a → 前からある b
    python src\\app\\tools\\try_handover.py extract   切り出し: a → a と b
    python src\\app\\tools\\try_handover.py merge --broken    引き継いだ先が起動に失敗する

元のツールが入った状態を dist\\try-handover\\ に作り、引き継ぎの載った更新情報を読ませて本体を起動する。
ネットワークは使わず、ふだんの設定にも触れない。--keep を付けると、前に試した続きから始める。
動いている本体は、先に終わらせておく(同時に1つしか起動できない)。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
sys.path.insert(0, str(APP / "tools"))

from publish_feed import history, sign, tool_content, tool_entry  # noqa: E402

from core import bundled  # noqa: E402
from core.main import RESTART  # noqa: E402

HOME = APP.parent.parent / "dist" / "try-handover"
NAMES = {"try_a": ("Dummy A", "ダミーA"), "try_b": ("Dummy B", "ダミーB"), "try_c": ("Dummy C", "ダミーC")}
# 場面: (前から入っているもの, 引き継ぐ元, 引き継いだ後に配る版)
CASES = {
    "merge": (["try_a", "try_b"], ["try_a", "try_b"], {"try_c": "0.1.0"}),
    "split": (["try_a"], ["try_a"], {"try_b": "0.1.0", "try_c": "0.1.0"}),
    "rename": (["try_a"], ["try_a"], {"try_b": "0.1.0"}),
    "absorb": (["try_a", "try_b"], ["try_a"], {"try_b": "0.2.0"}),
    "extract": (["try_a"], ["try_a"], {"try_a": "0.2.0", "try_b": "0.1.0"}),
}
MAIN = '''import json, shutil, sys
from launcher_client import Launcher

launcher = Launcher("dummy", "{version}")
if {broken}:
    sys.exit(1)
file, given = launcher.data_dir / "settings.json", launcher.data_dir / "_handover"
own = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {{"from": []}}
if given.exists():                       # 元のツールの設定を読み替え、終わったら消す(plugin/13_handover.md)
    for d in sorted(given.iterdir()):
        old = d / "settings.json"
        own["from"] += json.loads(old.read_text(encoding="utf-8"))["from"] if old.exists() else []
    file.write_text(json.dumps(own), encoding="utf-8")
    shutil.rmtree(given)
launcher.hello()
launcher.notices([{{"text": "settings: " + ", ".join(own["from"]), "level": "info"}}])
launcher.on("shutdown", lambda msg: launcher.stopping.set())
launcher.run_background()
launcher.stopping.wait()
launcher.bye()
'''


def tool_zip(pid: str, version: str, broken: bool = False) -> bytes:
    en, ja = NAMES[pid]
    files = {
        "plugin.toml": f'[plugin]\nid = "{pid}"\nname = "{en}"\nname_i18n = {{ ja = "{ja}" }}\nversion = "{version}"\n'
                       f'api_version = 1\nmin_core = "0.2.8"\ndescription = "For testing handovers."\n'
                       f'description_i18n = {{ ja = "引き継ぎを試すためのもの" }}\n\n[process]\nargs = ["main.py"]\n'
                       f'restart_on_crash = false\n',
        "main.py": MAIN.format(version=version, broken=broken),
        "launcher_client.py": (APP / "plugins" / "_shared" / "launcher_client.py").read_text(encoding="utf-8"),
        "changes.json": json.dumps([{"version": version, "en-GB": "Test.", "ja": "確認用。"}], ensure_ascii=False),
    }
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, text)
    return b.getvalue()


def feeds(case: str, broken: bool = False) -> tuple[dict, dict[str, bytes]]:
    """引き継ぎの載った更新情報と、{ツールの zip の名前: 中身}。"""
    installed, sources, to = CASES[case]
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    version = json.loads((APP / "version.json").read_text(encoding="utf-8"))["version"]
    fake = {"url": "https://example.com/core", "size": 1, "sha256": "0" * 64}
    zips, hashes = {}, {}

    def entry(pid, v, bad=False):
        data = zips[f"{pid}-{v}.zip"] = tool_zip(pid, v, bad)
        hashes.setdefault(pid, {})[v] = [tool_content(data)]
        return tool_entry(f"https://example.com/{pid}-{v}.zip", data)

    def feed(tools, **kw):
        return {"format": 1, "channel": "stable", "serial": 1, "published_at": now, "blocked": [], "tools": tools, "hashes": hashes,
                "core": {"version": version, "base": "", "code": fake, "installer": fake}, **kw}
    old = feed([entry(p, "0.1.0") for p in installed])
    old["core"]["base"] = "try"
    history(old, None)
    after = {p: v for p, v in {**dict.fromkeys(installed, "0.1.0"), **to}.items() if p in to or p not in sources}

    def names(ids, i):
        return (" and ", "と")[i].join(NAMES[p][i] for p in ids)
    news = {"id": "try", "date": now[:10], "important": True,
            "title": {"en-GB": f"{names(sources, 0)} became {names(to, 0)}", "ja": f"{names(sources, 1)}は、{names(to, 1)}になりました"},
            "body": {"en-GB": "This is a test.", "ja": "引き継ぎを試すためのお知らせです。"}}
    new = feed([entry(p, v, broken) for p, v in after.items()], serial=2, news=[news],
               handovers=[{"from": sources, "to": to, "at": now, "news": "try"}])
    new["core"]["base"] = "try"
    history(new, old)
    return new, zips


def build(home: Path, case: str, broken: bool) -> None:
    """元のツールが入っていて、次の起動で引き継がれる状態を作る。"""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    shutil.rmtree(home, ignore_errors=True)
    new, zips = feeds(case, broken)
    key = Ed25519PrivateKey.generate()
    roaming, work = home / "roaming", home / "local" / "update"
    for d in (home / "feed", roaming / "plugins", work):
        d.mkdir(parents=True)
    (home / "keys.json").write_text(json.dumps(
        {"k1": base64.b64encode(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()}), encoding="utf-8")
    (home / "feed" / "stable.json").write_bytes(sign(new, "k1", key))
    (home / "zips").mkdir()
    for name, data in zips.items():
        pid, _, version = name.removesuffix(".zip").rpartition("-")
        (home / "zips" / f"tool-{pid}-{version}-{hashlib.sha256(data).hexdigest()[:12]}.zip").write_bytes(data)
    supply(home)
    for pid in CASES[case][0]:
        with zipfile.ZipFile(io.BytesIO(zips[f"{pid}-0.1.0.zip"])) as z:
            z.extractall(home / "src" / pid)
        bundled.place(home / "src" / pid, roaming / "plugins" / pid, source="feed")
        data = roaming / "plugin_data" / pid
        data.mkdir(parents=True)
        (data / "settings.json").write_text(json.dumps({"from": [pid]}), encoding="utf-8")
    (roaming / "state.json").write_text(json.dumps({
        "schema_version": 2, "news": {"read": []}, "update": {"channel": "stable"},
        "tools": {pid: {"autostart": True} for pid in CASES[case][0]}, "tools_order": CASES[case][0]}), encoding="utf-8")
    # 同梱のツールは使わないので、削除済みにしておく
    (roaming / "plugins" / bundled.GIVEN).write_text(json.dumps(bundled.bundled_ids()), encoding="utf-8")


def supply(home: Path) -> None:
    """ツールを取得済みにしておく。取りに行かず、使うと消えるので、起動のたびに置き直す。"""
    shutil.copytree(home / "zips", home / "local" / "update", dirs_exist_ok=True)


def environment(home: Path) -> dict:
    return {**os.environ, "YUINA_VRC_TOOLS_HOME": str(home), "YUINA_VRC_TOOLS_UPDATE_KEYS": str(home / "keys.json"),
            "YUINA_VRC_TOOLS_FEED_URL": (home / "feed").as_uri() + "/{channel}.json"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("case", choices=CASES)
    ap.add_argument("--broken", action="store_true", help="引き継いだ先のツールが、起動に失敗するようにする")
    ap.add_argument("--keep", action="store_true", help="作り直さず、前に試した続きから始める")
    ap.add_argument("--build-only", action="store_true", help="用意だけをして、本体は起動しない")
    a, rest = ap.parse_known_args()
    if not a.keep:
        build(HOME, a.case, a.broken)
    if a.build_only:
        return 0
    while True:
        supply(HOME)
        code = subprocess.run([sys.executable, str(APP / "core" / "main.py"), *rest], env=environment(HOME)).returncode
        if code != RESTART:
            return code


if __name__ == "__main__":
    sys.exit(main())
