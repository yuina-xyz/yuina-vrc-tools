r"""公開用の CHANGELOG.md を、本体の更新履歴(core\data\changes.json)から作る(doc_v2/build/03_versioning.md §4.1)。

    python src\app\tools\changelog.py            作り直す
    python src\app\tools\changelog.py --check     ずれを報告するだけ(直さない)
"""

from __future__ import annotations

import sys
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))

from core import changes  # noqa: E402

CHANGES = APP / "core" / "data" / "changes.json"
PUBLIC = APP.parent / "public"                           # 公開側では、中身が一番上に重なっている
CHANGELOG = (PUBLIC if PUBLIC.is_dir() else APP.parent) / "CHANGELOG.md"
HEAD = "# 変更点\n\n使う人から見た変化だけを書きます。\n"


def render(entries: list[dict]) -> str:
    def line(text: str) -> str:
        return f"- {text[1:].strip()}" if text.startswith("・") else text
    return HEAD + "".join(f"\n## {e['version']}\n\n" + "\n".join(map(line, e["ja"].split("\n"))) + "\n" for e in entries)


def main() -> int:
    text = render(changes.load(CHANGES))
    if CHANGELOG.exists() and CHANGELOG.read_text(encoding="utf-8") == text:
        print("CHANGELOG.md は更新履歴と同じです。")
        return 0
    if "--check" in sys.argv[1:]:
        print("CHANGELOG.md がずれています。`python src\\app\\tools\\changelog.py` で作り直してください。")
        return 1
    CHANGELOG.write_text(text, encoding="utf-8", newline="\n")
    print(f"{CHANGELOG} を作り直しました。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
