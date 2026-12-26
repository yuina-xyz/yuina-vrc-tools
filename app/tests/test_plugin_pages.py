"""プラグインの画面(webview)が共通部品と食い違っていないこと。

`web\\common.js` はページの1つ目の `<script>` として読み込まれ、`setText` などを
**グローバルの関数宣言**として置く。ページ側で同じ名前を `const` / `let` で宣言すると、
`Identifier 'setText' has already been declared` でページのスクリプト全体が動かなくなる。
見た目には「画面が真っ白のまま」になるだけなので、テストで防ぐ。
"""

import re
from pathlib import Path

import pytest

PLUGINS = Path(__file__).resolve().parent.parent / "plugins"
COMMON = PLUGINS / "_shared" / "web" / "common.js"

COMMON_NAMES = set(re.findall(r"^(?:function|const|let|var)\s+(\w+)", COMMON.read_text(encoding="utf-8"), re.M))


def pages() -> list[Path]:
    return sorted(p for p in PLUGINS.glob("*/web/*") if p.suffix in (".html", ".js") and p.name != "common.js")


def test_common_names_found():
    assert {"setText", "pollWhileVisible", "syncRows"} <= COMMON_NAMES


@pytest.mark.parametrize("page", pages(), ids=lambda p: f"{p.parent.parent.name}/{p.name}")
def test_page_does_not_redeclare_common_names(page: Path):
    declared = set(re.findall(r"^(?:function|const|let|var)\s+(\w+)", page.read_text(encoding="utf-8"), re.M))
    clash = sorted(declared & COMMON_NAMES)
    assert not clash, (
        f"{page.parent.parent.name}/{page.name} が common.js と同じ名前を宣言しています: {', '.join(clash)}。"
        "common.js のものを使うか、別の名前にしてください"
    )


@pytest.mark.parametrize("page", [p for p in pages() if p.suffix == ".html"],
                         ids=lambda p: p.parent.parent.name)
def test_page_loads_common_js(page: Path):
    assert 'src="common.js"' in page.read_text(encoding="utf-8")
