import os
import sys
import tempfile
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
# core.paths はモジュール読み込み時に保存先を決めるので、import より先に隔離先を設定する
os.environ["YUINA_VRC_TOOLS_HOME"] = tempfile.mkdtemp(prefix="yuina_test_")
sys.path.insert(0, str(APP))


def pytest_configure(config):
    config.addinivalue_line("markers", "slow: プロセス起動を伴うテスト")


def pytest_terminal_summary(terminalreporter):
    """GitHub Actions では、失敗したテストの名前と理由を結果のページに出す(ログを開かなくても分かるように)。"""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    for r in (*terminalreporter.stats.get("failed", ()), *terminalreporter.stats.get("error", ())):
        text = r.longreprtext[-3000:].encode("ascii", "backslashreplace").decode()
        for a, b in (("%", "%25"), ("\r", "%0D"), ("\n", "%0A")):
            text = text.replace(a, b)
        terminalreporter.write_line(f"::error title={r.nodeid.replace('::', ' ')}::{text}")
