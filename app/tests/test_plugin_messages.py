"""全プラグインの文言カタログがそろっていること。"""

import json

import pytest

from plugin_loader import PLUGINS


@pytest.mark.parametrize("folder", sorted(PLUGINS.glob("*/i18n")), ids=lambda f: f.parent.name)
def test_plugin_messages_parse_and_share_keys(folder):
    """言語ファイルが1つでも読めないと、画面には文言のキーがそのまま出る(launcher_client.Catalog は読めない
    ファイルを黙って飛ばし、画面へ渡す文言は en-GB のキーから作る)。"""
    tables = {f.name: json.loads(f.read_text(encoding="utf-8")) for f in folder.glob("messages.*.json")}
    ja = set(tables["messages.ja.json"]) - {"_meta"}
    en = set(tables["messages.en-GB.json"]) - {"_meta"}
    assert ja == en
