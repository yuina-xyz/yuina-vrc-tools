"""バージョンの書き方(doc_v2/build/03_versioning.md)。"""
import json
import re
import tomllib
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent
NUMBER = re.compile(r"\d+\.\d+\.\d+")
PLUGINS = sorted(p.parent for p in (APP / "plugins").glob("*/plugin.toml"))


def test_core_version_is_three_numbers():
    info = json.loads((APP / "version.json").read_text(encoding="utf-8"))
    assert NUMBER.fullmatch(info["version"])


@pytest.mark.parametrize("folder", PLUGINS, ids=lambda p: p.name)
def test_plugin_version(folder):
    version = tomllib.loads((folder / "plugin.toml").read_text(encoding="utf-8"))["plugin"]["version"]
    assert NUMBER.fullmatch(version)
    # main.py に書いてあるなら、plugin.toml と同じでなければ画面の表示がずれる
    written = re.search(r'^VERSION = "(.*)"', (folder / "main.py").read_text(encoding="utf-8"), re.M)
    if written:
        assert written[1] == version
