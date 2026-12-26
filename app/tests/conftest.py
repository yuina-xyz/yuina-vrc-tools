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
