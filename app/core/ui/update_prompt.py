"""更新を始める前の確認の窓(core/16_updater.md §3)。タイトルバーの印と、新着情報・使い方の更新ボタンから出す。"""

from __future__ import annotations

from PySide6.QtWidgets import QMessageBox, QWidget

from ..updater import vrchat_running
from .model import AppModel, fmt_bytes


def ask_update(model: AppModel, parent: QWidget) -> None:
    u, tr = model.updates, model.tr
    if u.busy or not u.has_offer:
        return
    if u.plan.kind == "manual":                          # 土台が変わった開発用の版。本体は自分で入れ替えられない
        QMessageBox.information(parent, tr(u.offer_text()), tr("update.handover", version=u.plan.release.version))
        return
    core = u.plan.kind != "none"
    if core:
        if not u.can_apply:
            return
        parts = [tr("ui.update_confirm_core", version=u.plan.release.version)]
        if u.plan.release.notes:
            parts.append(u.text(u.plan.release.notes))
    else:
        parts = [tr("ui.update_confirm_tools"),
                 "\n".join(f"{model.name(t.id)}  v{t.version}" for t in u.tools)]
    size = u.offer_size()
    if size:
        parts.append(tr("ui.update_size", size=fmt_bytes(size)))
        if vrchat_running():
            parts.append(tr("update.vrchat_running"))
    box = QMessageBox(QMessageBox.Question, tr(u.offer_text()), "\n\n".join(parts), parent=parent)
    yes = box.addButton(tr("ui.update_restart" if core else "ui.update_go"), QMessageBox.AcceptRole)
    later = box.addButton(tr("ui.update_later"), QMessageBox.RejectRole)
    box.setDefaultButton(later)
    box.exec()
    if box.clickedButton() is yes:
        u.start()
