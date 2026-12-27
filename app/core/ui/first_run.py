"""開発用のアプリの最初の起動で、通常版の設定を写す(doc_v2/build/05_distribution.md §3.1)。

通常版のフォルダは読むだけで、書き込まない。同時には動かないので、写している間に中身が変わることは無い。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from PySide6.QtWidgets import QMessageBox

from .. import APP_NAME

STATE = "state.json"
FOLDERS = ("plugin_data", "permission_data", "i18n")     # ツール本体(plugins)と控え(backup)は写さない


def wanted(source: Path, dest: Path) -> bool:
    """通常版に設定があり、こちらにはまだ無いか。"""
    return (source / STATE).is_file() and not (dest / STATE).exists() and not (dest / "plugin_data").exists()


def copy_settings(source: Path, dest: Path) -> None:
    """すべて隣へ写し終えてから置く。途中で失敗したら、何も置かずに OSError(shutil.Error を含む)。"""
    tmp = dest / "copy.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    placed = []
    try:
        tmp.mkdir(parents=True)
        for name in FOLDERS:
            if (source / name).is_dir():
                shutil.copytree(source / name, tmp / name)
        shutil.copy2(source / STATE, tmp / STATE)
        for name in (*FOLDERS, STATE):                   # state.json が最後。これがあれば写し終えている
            if (tmp / name).exists():
                if (dest / name).is_dir():
                    shutil.rmtree(dest / name)
                (tmp / name).rename(dest / name)
                placed.append(name)
    except OSError:
        for name in placed:
            shutil.rmtree(dest / name, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def offer(source: Path, dest: Path, i18n, log) -> None:
    """尋ねて、写す。失敗したら知らせて、空の設定で始める。"""
    try:                                                 # 通常版で選んでいた言語で尋ねる
        chosen = json.loads((source / STATE).read_text(encoding="utf-8"))["window"]["language"]
        i18n.set_current(i18n.resolve_setting(chosen))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    box = QMessageBox(QMessageBox.Question, APP_NAME, i18n.tr("ui.copy_settings"))
    yes = box.addButton(i18n.tr("ui.copy_settings_yes"), QMessageBox.AcceptRole)
    box.addButton(i18n.tr("ui.copy_settings_no"), QMessageBox.RejectRole)
    box.setDefaultButton(yes)
    box.exec()
    if box.clickedButton() is not yes:
        return
    try:
        copy_settings(source, dest)
        log.core("INFO", "state", "copied the settings from the normal edition")
    except OSError as e:
        log.core("ERROR", "state", f"could not copy the settings: {e}", "app.copy_settings_failed")
        QMessageBox.warning(None, APP_NAME, i18n.tr("app.copy_settings_failed"))
