"""更新履歴(doc_v2/build/03_versioning.md §4.1)。"""
import json
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
APP = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(APP / "tools"), str(APP / "plugins" / "_shared")]

import changelog  # noqa: E402
from launcher_client import Catalog  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget  # noqa: E402

from core import changes, paths  # noqa: E402
from core.localization import Localizer  # noqa: E402
from core.ui.core_panel import CorePanel  # noqa: E402
from core.ui.tokens import Tokens  # noqa: E402
from core.update_rules import parse_version  # noqa: E402

# 「使い方・情報」のビューを持つプラグインは、更新履歴も持つ
PLUGINS = sorted(p.parents[1] for p in (APP / "plugins").glob("*/web/index.html")
                 if 'id="view-help"' in p.read_text(encoding="utf-8"))


@pytest.mark.parametrize("folder", [None, *PLUGINS], ids=lambda p: p.name if p else "core")
def test_history_covers_the_current_version(folder):
    """版を上げたら変更点も書く。書き忘れると、画面にもフィードにも出ない。"""
    if folder is None:
        file, version = changelog.CHANGES, json.loads((APP / "version.json").read_text(encoding="utf-8"))["version"]
    else:
        file = folder / "changes.json"
        version = tomllib.loads((folder / "plugin.toml").read_text(encoding="utf-8"))["plugin"]["version"]
        page = (folder / "web" / "index.html").read_text(encoding="utf-8")
        assert page.index('id="version"') < page.index('id="changes"') < page.index("help.head_oss")
    entries = json.loads(file.read_text(encoding="utf-8"))
    assert all(set(e) == {"version", "en-GB", "ja"} and all(v.strip() for v in e.values()) for e in entries)
    order = [parse_version(e["version"]) for e in entries]
    assert order[0] == parse_version(version)
    assert None not in order and order == sorted(set(order), reverse=True)


def test_changelog_matches_the_history():
    assert changelog.CHANGELOG.read_text(encoding="utf-8") == changelog.render(changes.load(changelog.CHANGES)), \
        "`python src\\app\\tools\\changelog.py` で作り直してください"


def test_broken_history_is_skipped(tmp_path):
    assert changes.load(tmp_path / "none.json") == changes.parse("{") == changes.parse("{}") == []
    ok = {"version": "0.1.0", "en-GB": "a"}
    assert changes.parse(json.dumps([1, {"version": "0.2.0"}, ok])) == [ok]
    assert changes.notes_of([ok], "0.1.0") == {"en-GB": "a"} and changes.notes_of([ok], "0.2.0") == {}


def test_plugin_history_follows_the_language(tmp_path):
    (tmp_path / "i18n").mkdir()
    (tmp_path / "i18n" / "messages.en-GB.json").write_text("{}")
    cat = Catalog(tmp_path / "i18n", "ja")
    assert cat.strings()["plugin.changes"] == []             # 更新履歴の無いプラグイン
    (tmp_path / "changes.json").write_text(json.dumps([{"version": "0.1.0", "en-GB": "First", "ja": "最初"}]))
    for lang, text in (("ja", "最初"), ("en-GB", "First"), ("fr", "First")):
        cat = Catalog(tmp_path / "i18n", lang)
        assert cat.strings()["plugin.changes"] == [{"version": "0.1.0", "text": text}]


@pytest.mark.parametrize("count", (0, changes.SHOWN, changes.SHOWN + 2))
def test_core_panel_shows_the_rest_when_asked(tmp_path, monkeypatch, count):
    app = QApplication.instance() or QApplication([])
    f = tmp_path / "changes.json"
    f.write_text(json.dumps([{"version": f"0.{n}.0", "en-GB": "x"} for n in range(count, 0, -1)]))
    monkeypatch.setattr(paths, "CHANGES_FILE", f)
    i18n = Localizer([paths.CORE_I18N_DIR])
    i18n.set_current("ja")
    host = QWidget()
    # 画面全体を作らず、更新履歴の部分だけを描く
    panel = SimpleNamespace(model=SimpleNamespace(tr=i18n.tr, i18n=i18n, tokens=Tokens("M", "dark")),
                            changes_all=False, body=QVBoxLayout(host), _show_all_changes=lambda: None)

    def shown():
        CorePanel._help_changes(panel)
        return sum(w.text().startswith("0.") for w in host.findChildren(QLabel))
    assert shown() == min(count, changes.SHOWN)
    buttons = [b.text() for b in host.findChildren(QPushButton)]
    assert buttons == ([f"すべて表示(全{count}件)"] if count > changes.SHOWN else [])
    host = QWidget()
    panel.body, panel.changes_all = QVBoxLayout(host), True
    assert shown() == count and not host.findChildren(QPushButton)
    assert app
