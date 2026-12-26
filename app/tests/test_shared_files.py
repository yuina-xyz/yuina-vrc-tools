"""共通のファイルが原本とずれていないこと(doc_v2/AI_GUIDE.md §3)。

ずれていたら `python prototype\\app\\tools\\sync_shared.py` で配り直す。
"""

import sys
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP / "tools"))

import sync_shared  # noqa: E402


@pytest.mark.parametrize("rel", sync_shared.FILES)
def test_shared_file_matches_master(rel):
    master = (sync_shared.SHARED / rel).read_bytes()
    drifted = [d.name for d in sync_shared.plugin_dirs()
               if not (d / rel).is_file() or (d / rel).read_bytes() != master]
    assert not drifted, (
        f"{rel} が原本とずれています: {', '.join(drifted)}。"
        f"原本 plugins\\_shared\\{rel} を直して "
        f"`python prototype\\app\\tools\\sync_shared.py` で配り直してください"
    )


def test_clones_match_their_master():
    """`plugin.toml` だけが違うプラグインの組が、他のファイルまでそろっていること。"""
    drift = sync_shared.sync(check=True)
    assert not drift, "原本とずれています: " + ", ".join(drift)


def test_every_plugin_is_covered():
    """共通ファイルを持たないプラグインが増えていないか(持たない設計にしたなら本テストを直す)。"""
    assert len(sync_shared.plugin_dirs()) >= 12
