"""本体・ツールの版を選ぶ窓(core/16_updater.md §6)。「古い版を使えるようにする」がオンのときに、設定タブとツールの詳細から開く。"""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QButtonGroup, QDialog, QFrame, QHBoxLayout, QRadioButton, QScrollArea, QVBoxLayout, QWidget

from .model import AppModel, fmt_bytes
from .widgets import button, label


def _date(t: float | None) -> str:
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d") if t else ""


class VersionDialog(QDialog):
    def __init__(self, model: AppModel, parent: QWidget, target: str) -> None:
        super().__init__(parent)
        self.model, self.target = model, target
        m, t, u = model, model.tokens, model.updates
        self.rows = u.versions(target)
        self.now = u.updater.installed_version(target)
        name = m.tr("ui.core_app") if target == "core" else m.name(target)
        self.setWindowTitle(m.tr("ui.versions_title", name=name))
        v = QVBoxLayout(self)
        v.setContentsMargins(*[t.d("pad")] * 4)
        v.setSpacing(t.d("gap"))
        v.addWidget(label(m.tr("ui.versions_help", days=u.feed.old_days if u.feed else 0), "small", wrap=True))

        inner = QWidget()
        box = QVBoxLayout(inner)
        box.setContentsMargins(0, 0, t.d("gap"), 0)
        box.setSpacing(t.d("gap"))
        self.group = QButtonGroup(self)
        for i, row in enumerate(self.rows):
            self._row(box, i, row)
        box.addStretch(1)
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.setFrameShape(QFrame.NoFrame)
        area.setWidget(inner)
        v.addWidget(area, 1)

        # 設定。選んだ版を使っていた頃の控えがあるときだけ選べる
        self.settings = QButtonGroup(self)
        self.keep = QRadioButton(m.tr("ui.versions_keep"))
        self.then = QRadioButton(m.tr("ui.versions_then"))
        self.keep.setChecked(True)
        for r in (self.keep, self.then):
            self.settings.addButton(r)
            v.addWidget(r)
        self.note = label("", "small", wrap=True)
        v.addWidget(self.note)
        h = QHBoxLayout()
        h.addStretch(1)
        h.addWidget(button(m.tr("ui.cancel"), None, self.reject))
        self.go = button(m.tr("ui.versions_restart" if target == "core" else "ui.versions_go"), "primary", self.accept)
        h.addWidget(self.go)
        v.addLayout(h)
        self.resize(t.px(560), t.px(560))
        self.group.idToggled.connect(lambda _i, _on: self._picked())
        self._picked()

    def _row(self, box: QVBoxLayout, i: int, row: dict) -> None:
        m, u, r = self.model, self.model.updates, row["release"]
        marks = [m.tr(f"ui.versions_{k}") for k in ("latest", "steady") if row[k]]
        if r.version == self.now:
            marks.append(m.tr("ui.versions_now"))
        pick = QRadioButton(r.version + (f"  ({' / '.join(marks)})" if marks else ""))
        pick.setEnabled(r.version != self.now)
        self.group.addButton(pick, i)
        box.addWidget(pick)
        facts = []
        if r.released:
            facts.append(m.tr("ui.versions_released", date=_date(r.released)))
        if row["left"] is not None:
            facts.append(m.tr("ui.versions_left", left=row["left"]))
        text = "\n".join(x for x in ("  ".join(facts), u.text(r.notes)) if x)
        if text:
            lb = label(text, "small", wrap=True)
            lb.setIndent(m.tokens.px(24))
            box.addWidget(lb)

    @property
    def picked(self) -> dict | None:
        i = self.group.checkedId()
        return self.rows[i] if i >= 0 else None

    def _picked(self) -> None:
        m, row = self.model, self.picked
        self.go.setEnabled(row is not None)
        back = row is not None and not row["newer"]          # 新しい版へは、いつも今の設定のまま進む
        for r in (self.keep, self.then):
            r.setVisible(back)
        has = back and row["settings"] is not None
        self.then.setEnabled(has)
        if not has:
            self.keep.setChecked(True)
        notes = []
        if back and not has:
            notes.append(m.tr("ui.versions_no_settings"))
        if row is not None and row["size"]:
            notes.append(m.tr("ui.update_size", size=fmt_bytes(row["size"])))
        if self.target == "core":
            notes.append(m.tr("ui.versions_core_note"))
        self.note.setText("\n".join(notes))


def choose_version(model: AppModel, parent: QWidget, target: str) -> None:
    u = model.updates
    if u.busy:
        return
    d = VersionDialog(model, parent, target)
    if d.exec() == QDialog.Accepted and d.picked is not None:
        u.switch(target, d.picked, d.then.isChecked())
    d.deleteLater()
