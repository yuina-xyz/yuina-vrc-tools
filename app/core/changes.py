"""更新履歴(changes.json)。使う人から見た変更点を、新しい版から順に書いたもの(doc_v2/build/03_versioning.md §4.1)。

画面・更新情報(フィード)・CHANGELOG.md のどれも、このファイルから作る。
[{"version": "0.2.0", "en-GB": "…", "ja": "…"}, …]
"""

from __future__ import annotations

import json
from pathlib import Path

SHOWN = 5                     # 最初に出す版の数。残りは「すべて表示」で出す(プラグインの画面は common.js の CHANGES_SHOWN)


def parse(raw: str | bytes) -> list[dict]:
    """読めないもの・形の違うものは飛ばす。履歴が壊れていても、画面のほかの部分は出す。"""
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return [e for e in data if isinstance(e, dict) and isinstance(e.get("version"), str) and isinstance(e.get("en-GB"), str)
            ] if isinstance(data, list) else []


def load(file: Path) -> list[dict]:
    try:
        return parse(file.read_bytes())
    except OSError:
        return []


def notes_of(entries: list[dict], version: str) -> dict:
    """その版の文(言語 → 文)。無ければ空。"""
    entry = next((e for e in entries if e["version"] == version), {})
    return {k: v for k, v in entry.items() if k != "version"}
