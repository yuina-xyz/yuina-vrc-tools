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

from core import APP_NAME, APP_NAMES, DEV, paths  # noqa: E402
from core.applog import AppLog  # noqa: E402
from core.winproc import SingleInstance, bring_existing_to_front, set_app_id, tell, window_exists  # noqa: E402

RESTART = 75                        # 開発環境で試しているときの終了コード。呼んだ側が起動し直す


def show_running() -> None:
    """もう動いている窓を前に出す。通常版と開発用の、もう一方が動いているときは、閉じるように伝える。"""
    if bring_existing_to_front(APP_NAME):
        return
    other = next(n for n in APP_NAMES if n != APP_NAME)
    if not window_exists(other):
        return
    from core.localization import Localizer
    from core.state import StateStore
    state = StateStore(paths.STATE_FILE)
    state.load()
    i18n = Localizer([paths.CORE_I18N_DIR, paths.USER_I18N_DIR])
    i18n.set_current(i18n.resolve_setting(state.window["language"]))
    tell(APP_NAME, i18n.tr("app.other_edition_running", app=other))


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
        show_running()
        return 0

    paths.ensure_user_dirs()
    log = AppLog(paths.LOGS_DIR)
    log.core("INFO", "process", f"{APP_NAME} starting (install dir {paths.INSTALL_DIR})")

    from PySide6.QtCore import QCoreApplication, Qt, QTimer
    from PySide6.QtGui import QIcon
    from PySide6.QtWebEngineWidgets import QWebEngineView  # noqa: F401  QApplication より先に読み込む
    from PySide6.QtWidgets import QApplication, QWidget

    from core.guard import ToolGuard
    from core.localization import Localizer, Msg
    from core.process import ProcessManager
    from core.state import StateStore
    from core.ui import first_run
    from core.ui.model import AppModel, deploy_bundled
    from core.ui.tokens import Tokens
    from core.ui.update_service import UpdateService
    from core.ui.update_window import core_stage, handover_names, reason_text, tool_stage, trial_stage
    from core.ui.window import MainWindow
    from core.update_rules import CHANNELS, DEV_CHANNEL, held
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

    source = paths.normal_settings()              # 開発用のアプリの最初の起動だけ、通常版の設定を写すか尋ねる
    if source is not None and first_run.wanted(source, paths.ROAMING):
        first_run.offer(source, paths.ROAMING, i18n, log)
        state.load()
        i18n.set_current(i18n.resolve_setting(state.window["language"]))

    # 更新(16_updater.md §2)。本体の入れ替え → 標準プラグインの配置 → ツールの更新 の順に、ツールを起動する前に行う。
    # 開発環境では動かさない。試すときだけ、環境変数で更新情報の URL と公開鍵のファイルを渡す(画面の確認だけができる)
    installed = paths.installed()
    trial_url = "" if paths.installed() else os.environ.get("YUINA_VRC_TOOLS_FEED_URL", "")
    channel = DEV_CHANNEL if DEV else state.update["channel"]
    updater = Updater(log, channel, **({"feed_url": trial_url} if trial_url else {}))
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
        if "state_reverted" in startup.found:     # 古い版へ替えられなかったので、設定を元に戻した
            state.load()
            i18n.set_current(i18n.resolve_setting(state.window["language"]))
    elif trial_url:                               # 本体の入れ替えは試せない。ツールの引き継ぎと更新だけを行う
        tokens, startup = Tokens(state.window["size_preset"], state.window["theme"]), trial_stage(updater, log)
        app.setStyleSheet(tokens.qss())
        app.setQuitOnLastWindowClosed(False)
    feed = startup.feed if startup is not None else None
    # 未配置・古くなった標準プラグインをコピーする。古い版に固定しているものと、引き継ぎがまだのものは除く
    deploy_bundled(log, skip={*updater.pins, *held(feed, updater.installed_tools(feed))})
    if startup is not None:
        tool_stage(updater, i18n, tokens, log, startup, state)
        app.setQuitOnLastWindowClosed(True)
    available = app.primaryScreen().availableGeometry().width()

    pm = ProcessManager(log, i18n, state.window["theme"], i18n.current)
    if startup is not None and startup.feed is not None:
        def block_rule(pid, version, feed=startup.feed):
            found = updater.tool_block(feed, pid, version)
            return None if found is None else (Msg.of(found[0]), reason_text(i18n, found[1]))
        pm.block_rule = block_rule                # 使っている間に見つかったものは、次の起動から止める(§5)
    if installed or trial_url:                    # 開発環境では、書き換えながら試せるように確かめない(17_tool_guard.md §1)
        pm.guard = ToolGuard(paths.BUNDLED_PLUGINS_DIR, allow_custom=state.custom_tools["enabled"],
                             consents=state.custom_consents(), reason_text=lambda table: reason_text(i18n, table))
        for c in CHANNELS:
            pm.guard.remember(updater.cached_feed(c))
        pm.guard.set_feed(startup.feed if startup is not None else updater.cached_feed())
    model = AppModel(pm, state, i18n, log, available)
    model.updates = UpdateService(updater, model, log, enabled=bool(updater.keys) and (installed or bool(trial_url)),
                                  can_apply=installed, startup=startup)
    if startup is not None and "updated_from" in startup.found:
        model.core_op(Msg.of("update.done", version=updater.version))
    elif startup is not None and "switched_from" in startup.found:
        model.core_op(Msg.of("update.switched", version=updater.version))
    if startup is not None and startup.handed:
        h = startup.handed[-1]
        model.core_op(Msg.of("handover.done", old=handover_names(i18n, startup.feed, h.sources),
                             new=handover_names(i18n, startup.feed, h.to)))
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
    if not args.screenshot:
        QTimer.singleShot(0, win.show_important_news)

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
    code = app.exec()
    return RESTART if model.updates.restarting and not installed else code


if __name__ == "__main__":
    sys.exit(main())
