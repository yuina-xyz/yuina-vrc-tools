"""ディレクトリ構成(doc_v2/core/05_directories.md)。

① プログラム本体  <インストール先>          開発時はこのリポジトリの app\
② ユーザーデータ  %APPDATA%\\YuinaVrcTools\\
③ マシンローカル  %LOCALAPPDATA%\\YuinaVrcTools\\

開発用のアプリでは ②③ の名前が YuinaVrcTools-Dev になる(build/05_distribution.md §3.1)。
環境変数 YUINA_VRC_TOOLS_HOME を設定すると ②③ をその配下(roaming\\ / local\\)へ移す。
テストと、実環境のデータを汚さずに試すための開発用の逃げ道。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import DEV

INSTALL_DIR = Path(__file__).resolve().parent.parent      # コード(配布時は <インストール先>\app)
INSTALL_ROOT = INSTALL_DIR.parent                         # <インストール先>。土台 base\ と起動用の exe がある
BASE_DIR = INSTALL_ROOT / "base"
WHEELS_DIR = BASE_DIR / "wheels"                          # 標準プラグインの依存(plugin/10_dependencies.md §3.1)
CORE_DIR = INSTALL_DIR / "core"
BUNDLED_PLUGINS_DIR = next((d for d in (INSTALL_DIR / "plugins_bundled", INSTALL_DIR / "plugins") if d.exists()),
                           INSTALL_DIR / "plugins")      # 配布時は plugins_bundled\、開発時は plugins\
CORE_I18N_DIR = CORE_DIR / "i18n"
KNOWN_DOMAINS_FILE = CORE_DIR / "data" / "known_domains.txt"
CHANGES_FILE = CORE_DIR / "data" / "changes.json"             # 本体の更新履歴
UPDATE_KEYS_FILE = CORE_DIR / "data" / "update_keys.json"    # 更新情報の署名を確かめる公開鍵
ICON_FILE = CORE_DIR / "data" / ("icon-dev.ico" if DEV else "icon.ico")
VERSION_FILE = INSTALL_DIR / "version.json"


def _roots() -> tuple[Path, Path]:
    home = os.environ.get("YUINA_VRC_TOOLS_HOME")
    if home:
        return Path(home) / "roaming", Path(home) / "local"
    name = "YuinaVrcTools-Dev" if DEV else "YuinaVrcTools"
    return Path(os.environ["APPDATA"]) / name, Path(os.environ["LOCALAPPDATA"]) / name


ROAMING, LOCAL = _roots()
STATE_FILE = ROAMING / "state.json"
PLUGINS_DIR = ROAMING / "plugins"
USER_I18N_DIR = ROAMING / "i18n"
BACKUP_DIR = ROAMING / "backup"
LOGS_DIR = LOCAL / "logs"
UPDATE_DIR = LOCAL / "update"


def _trial_keys() -> None:
    """開発環境で更新の画面を試すとき、環境変数のファイルの公開鍵を使う。インストールした版では読まない。"""
    global UPDATE_KEYS_FILE
    override = os.environ.get("YUINA_VRC_TOOLS_UPDATE_KEYS")
    if override and not installed():
        UPDATE_KEYS_FILE = Path(override)


def data_dir(pid: str) -> Path:
    return ROAMING / "plugin_data" / pid


def tool_backup(pid: str, version: str) -> Path:
    """ツールの設定の控え。版ごとに最後の1つ(core/16_updater.md §6.2)。"""
    return BACKUP_DIR / "tools" / pid / version


def permission_file(pid: str) -> Path:
    return ROAMING / "permission_data" / f"{pid}.json"


def cache_dir(pid: str) -> Path:
    return LOCAL / "cache" / pid


def venv_dir(pid: str) -> Path:
    return LOCAL / "venvs" / pid


def installed() -> bool:
    """インストーラーで入れたものか(開発環境では False)。更新はこのときだけ動かす(core/16_updater.md §1)。"""
    return (BASE_DIR / "runtime" / "python" / "python.exe").exists()


def backups() -> list[Path]:
    """更新前の控えを新しい順に(core/16_updater.md §6.2)。名前は `<版>-<日付>-<時刻>`。"""
    if not BACKUP_DIR.exists():
        return []
    found = [d for d in BACKUP_DIR.iterdir() if d.is_dir() and d.name.count("-") == 2 and not d.name.endswith(".tmp")]
    return sorted(found, key=lambda d: d.name.split("-", 1)[1], reverse=True)


def base_python() -> Path:
    """`exec = "python"` の解決先。

    配布時は同梱ランタイム(build/01_packaging.md §3)。開発時は開発機の Python を使ってよい(同 §8)。
    venv 内から起動されていても、venv のベースになっている実インタプリタを返す。
    """
    if installed():
        return BASE_DIR / "runtime" / "python" / "python.exe"
    exe = Path(getattr(sys, "_base_executable", None) or sys.executable)
    if exe.name.lower() == "pythonw.exe":
        exe = exe.with_name("python.exe")
    return exe


def normal_settings() -> Path | None:
    """開発用のアプリから見た、通常版の設定の場所。通常版と、保存先を移しているときは None。"""
    if not DEV or os.environ.get("YUINA_VRC_TOOLS_HOME"):
        return None
    return Path(os.environ["APPDATA"]) / "YuinaVrcTools"


def ensure_user_dirs() -> None:
    for d in (ROAMING, PLUGINS_DIR, USER_I18N_DIR, LOCAL, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)


_trial_keys()
