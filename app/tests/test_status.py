"""配布の状況早見表(doc_v2/build/05_distribution.md §5.4)。"""
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP / "tools"))

import status  # noqa: E402

from core.update_rules import CoreRelease, Feed, Package, ToolRelease  # noqa: E402

NOW = datetime(2027, 1, 10, 12)
PKG = Package("https://x/a.zip", 1, "0" * 64)
DIST = {"standard": ["mixer"], "additional": {"heart": ["stable", "preview", "dev"], "guard": ["preview", "dev"], "video": ["dev"]},
        "excluded": {"tools": ["dummy"]}}


def feed(channel, version, tools=None, days=1):
    return Feed(channel, 1, CoreRelease(version, "b", PKG, None),
                {p: ToolRelease(p, v, "0.1.0", PKG) for p, v in (tools or {}).items()}, (), (),
                (NOW - timedelta(days=days)).timestamp())


def make(stable, preview=None, dev=None, bundles=None, local=None, core="0.3.0", core_changed=False):
    feeds = {"stable": stable, "preview": preview, "dev-app": dev}
    return status.render(feeds, bundles or {}, DIST, core, core_changed, local or {}, NOW, "試験")


def line(text, head):
    return next(x for x in text.splitlines() if x.startswith(head))


def test_versions_per_channel():
    text = make(feed("stable", "0.2.0", {"heart": "0.1.0", "mixer": "0.1.1"}), feed("preview", "0.3.0", {"heart": "0.2.0"}),
                bundles={"stable": {"mixer": "0.1.0"}, "preview": {"mixer": "0.2.0"}},
                local={"mixer": ("0.2.0", True), "heart": ("0.3.0", None), "guard": ("0.1.0", None), "video": ("0.1.0", None)})
    assert "| **0.2.0** | **0.3.0** | 未公開 |" in line(text, "| **動いている")
    assert line(text, "| `mixer`") == "| `mixer` | 標準 | 0.1.1 | 0.2.0 | 未公開 | 0.2.0 | 変更あり・版は同じ |"
    assert line(text, "| `heart`") == "| `heart` | 追加 | 0.1.0 | 0.2.0 | 未公開 | 0.3.0 | 次の版(0.2.0 の後) |"
    assert line(text, "| `guard`") == "| `guard` | 追加(先行版まで) | — | 未公開 | 未公開 | 0.1.0 | 未公開 |"
    assert line(text, "| `video`") == "| `video` | 開発版だけ | — | — | 未公開 | 0.1.0 | 未公開 |"


def test_expiry_days_only_for_versions_that_have_it():
    text = make(feed("stable", "0.1.1"), feed("preview", "0.2.0"))
    warn = line(text, "| 警告が出る日")
    assert "無し" in warn and f"{NOW + timedelta(days=119):%Y-%m-%d}" in warn


def test_warnings():
    text = make(feed("stable", "0.2.0", {"video": "0.1.0"}, days=40), feed("preview", "0.3.0"), feed("dev-app", "0.2.5"),
                core_changed=True, local={"new": ("0.1.0", None)})
    for part in ("40 日前", "`video` は安定版に載っている", "開発版の本体(0.2.5)が、先行版(0.3.0)より古い", "番号は 0.3.0 のまま",
                 "`new` が `distribution.toml` に無い"):
        assert part in text


def test_changed_follows_the_renamed_source_folder(tmp_path, monkeypatch):
    def git(*a):
        subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *a], check=True, capture_output=True)

    git("init", "-q")
    for p in ("a", "b"):
        (tmp_path / "prototype" / p).mkdir(parents=True)
        (tmp_path / "prototype" / p / "x.py").write_text(p)
    git("add", "-A")
    git("commit", "-qm", "1")
    git("tag", "v1")
    git("mv", "prototype", "src")
    git("commit", "-qm", "2")
    monkeypatch.setattr(status, "ROOT", tmp_path)
    assert status.changed("v0", "a") is None
    assert status.changed("v1", "a", "b") is False           # 名前が変わっただけ
    (tmp_path / "src" / "b" / "x.py").write_text("new")
    assert status.changed("v1", "a") is False
    assert status.changed("v1", "b") is True                 # コミット前
    git("commit", "-qam", "3")
    assert status.changed("v1", "b") is True
    git("tag", "v2")
    assert status.changed("v2", "a", "b") is False
