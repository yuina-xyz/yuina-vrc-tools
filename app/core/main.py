"""Yuina VRC tools 本体のエントリポイント。

    python core\\main.py
    python core\\main.py --screenshot out.png [--select osc_bridge] [--tab stats] [--expand osc_bridge] [--wait 8]

`--screenshot` は開発用。指定秒数後にウィンドウを画像へ保存して終了する。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import APP_NAME, paths  # noqa: E402
from core.applog import AppLog  # noqa: E402
from core.winproc import SingleInstance, bring_existing_to_front, set_app_id  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--screenshot")
    ap.add_argument("--select")
    ap.add_argument("--tab")
    ap.add_argument("--expand", action="append")
    ap.add_argument("--wait", type=float, default=6.0)
    ap.add_argument("--scroll", type=int, default=0)    # 開発用: 左ペインの一覧のスクロール位置
    args = ap.parse_args()

    instance = SingleInstance()
    if instance.already_running:
        bring_existing_to_front(APP_NAME)
        return 0

    paths.ensure_user_dirs()
    log = AppLog(paths.LOGS_DIR)
    log.core("INFO", "process", f"{APP_NAME} starting (install dir {paths.INSTALL_DIR})")

    from PySide6.QtCore import QCoreApplication, Qt, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401  QApplication より先に読み込む
    from PySide6.QtWidgets import QApplication, QWidget

    from core.localization import Localizer, Msg
    from core.process import ProcessManager
    from core.state import StateStore
    from core.ui.model import AppModel, deploy_bundled
    from core.ui.tokens import Tokens
    from core.ui.update_service import UpdateService
    from core.ui.update_window import core_stage, reason_text, tool_stage
    from core.ui.window import MainWindow
    from core.update_rules import blocked_reason
    from core.updater import Updater

    state = StateStore(paths.STATE_FILE, log)
    state.load()
    i18n = Localizer([paths.CORE_I18N_DIR, paths.USER_I18N_DIR], log)
    i18n.set_current(i18n.resolve_setting(state.window["language"]))   # "auto" の解決結果は書き戻さない

    set_app_id()                                  # 最初の窓を出す前に呼ぶ
    QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(QIcon(str(paths.ICON_FILE)))

    # 更新(16_updater.md §2)。本体の入れ替え → 標準プラグインの配置 → ツールの更新 の順に、ツールを起動する前に行う。
    # 開発環境では動かさない。試すときだけ、環境変数で更新情報の URL と公開鍵のファイルを渡す(画面の確認だけができる)
    installed = paths.installed()
    trial_url = "" if installed else os.environ.get("YUINA_VRC_TOOLS_FEED_URL", "")
    updater = Updater(log, state.update["channel"], **({"feed_url": trial_url} if trial_url else {}))
    startup = None
    if installed:
        tokens = Tokens(state.window["size_preset"], state.window["theme"])
        app.setStyleSheet(tokens.qss())
        app.setQuitOnLastWindowClosed(False)      # 更新の窓を閉じただけで終わらないようにする
        startup = core_stage(updater, i18n, tokens, log)
        if startup.exit:
            log.close()
            instance.release()
            return 0
    deploy_bundled(log)                           # 未配置・古くなった標準プラグインをコピーする
    if installed:
        tool_stage(updater, i18n, tokens, log, startup)
        app.setQuitOnLastWindowClosed(True)
    available = app.primaryScreen().availableGeometry().width()

    pm = ProcessManager(log, i18n, state.window["theme"], i18n.current)
    if startup is not None and startup.feed is not None:
        def block_rule(pid, version, feed=startup.feed):
            reason = blocked_reason(feed, pid, version)
            return None if reason is None else reason_text(i18n, reason)
        pm.block_rule = block_rule                # 使っている間に見つかったものは、次の起動から止める(§5)
    model = AppModel(pm, state, i18n, log, available)
    model.updates = UpdateService(updater, model, log, enabled=bool(updater.keys) and (installed or bool(trial_url)),
                                  can_apply=installed, startup=startup)
    if startup is not None and "updated_from" in startup.found:
        model.core_op(Msg.of("update.done", version=updater.version))
    if args.select:
        model.selected = args.select
    if args.tab == "log":                            # ログは「統計・ログ」タブの中の切り替え
        model.core_tab, model.stats_view = "stats", "log"
    elif args.tab:
        model.core_tab = args.tab
    model.expanded.update(args.expand or [])
    win = MainWindow(model)
    pm.scan()
    win.show()

    def on_quit():
        log.core("INFO", "process", "shutting down")
        pm.shutdown_all(timeout=10)
        state.save_now()
        model.updates.finish()                    # 更新するときは、ここで控えを取って入れ替え役を起動する
        log.close()
        instance.release()
    app.aboutToQuit.connect(on_quit)

    if args.scroll:
        QTimer.singleShot(1500, lambda: win.findChild(QWidget, "LeftPane").list.verticalScrollBar().setValue(args.scroll))
    if args.screenshot:
        def shoot():
            win.grab().save(args.screenshot)
            for pid, pop in win.popouts.items():
                pop.grab().save(str(Path(args.screenshot).with_suffix(f".{pid}.png")))
            app.quit()
        QTimer.singleShot(int(args.wait * 1000), shoot)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
