"""共通部品・左ペイン(core/11_ui_left_pane/)。

状態インジケータの形 ........ core/14_design_tokens.md §2.1
集計(タイトルバーに置く) .... core/11_ui_left_pane/README.md §1.1
活動表示・件数表示 .......... core/11_ui_left_pane/row.md §1.4
通知の切り替え表示 .......... core/11_ui_left_pane/row.md §1.5
メディア使用表示とミュート .. core/11_ui_left_pane/row.md §1.6
スクロールしても留める行 .... core/11_ui_left_pane/list.md §5
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QComboBox, QFrame,
                               QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QMessageBox, QPushButton,
                               QScrollArea, QSizePolicy, QScrollBar, QTableWidget, QVBoxLayout, QWidget)

from .model import AppModel, sticky_in_left_pane
from .titlebar import draw_bell

SHOW_ALL_DECOR = "＝ {} ＝"        # 「すべて表示」の文言を挟む飾り(§6.2)


def repolish(w: QWidget) -> None:
    w.style().unpolish(w)
    w.style().polish(w)
    w.update()


def label(text: str = "", role: str | None = None, tone: str | None = None, wrap: bool = False) -> QLabel:
    lb = QLabel(text)
    lb.setTextFormat(Qt.PlainText)           # 名前などツールが決める文を、書式として読まない
    if role:
        lb.setProperty("role", role)
    if tone:
        lb.setProperty("tone", tone)
    lb.setWordWrap(wrap)
    return lb


class ComboBox(QComboBox):
    """閉じている間のホイールでは選択を変えないリストボックス。

    ページをスクロールするつもりでリストボックスの上を回してしまうと、
    気付かないうちに設定が変わる(表示言語なら画面ごと入れ替わる)。
    閉じている間のホイールは下のスクロール領域へ渡し、値を変えるのは
    クリック・キー操作と、開いた一覧の中の操作だけにする。
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)          # ホイールで焦点を持っていかない

    def wheelEvent(self, e) -> None:  # noqa: N802
        e.ignore()                                   # 親(スクロール領域)へ渡す


def button(text: str, variant: str | None = None, on_click=None) -> QPushButton:
    b = QPushButton(text.replace("&", "&&"))           # Qt は1つの & を下線の印とみなす
    if variant:
        b.setProperty("variant", variant)
    if on_click:
        b.clicked.connect(lambda _=False: on_click())
    b.setCursor(Qt.PointingHandCursor)
    return b


def set_min_text_width(widget, *texts: str) -> None:
    """渡した文言のうち一番長いものが入る幅を下限にする。

    状態で文言が入れ替わるボタン(起動/停止・詳細表示/詳細を閉じる)は、何もしないと
    文言の長さで幅が変わり、行と行でボタンの位置が揃わない。
    **`setMinimumWidth()` では効かない** — QSS で `QPushButton` に `min-width` を与えているため、
    Qt のスタイルシートがウィジェット側の最小幅を上書きする。幅の指定も QSS 側で行う。
    `min-width` は余白を除いた中身の幅なので、文字の幅をそのまま渡す。
    """
    widget.ensurePolished()
    fm = QFontMetrics(widget.font())
    widget.setStyleSheet(f"min-width: {max(fm.horizontalAdvance(t) for t in texts)}px;")


def clear_layout(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        if item.widget():
            item.widget().deleteLater()
        elif item.layout():
            clear_layout(item.layout())


def setup_scroll(area: QScrollArea) -> None:
    """スクロールバー分の幅は常に確保し、つまみはオーバーフロー時のみ見せる(10_ui_layout.md §3)。"""
    area.setWidgetResizable(True)
    area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOn)
    sb = area.verticalScrollBar()

    def on_range(_lo, hi):
        sb.setProperty("empty", hi <= 0)
        repolish(sb)
    sb.rangeChanged.connect(on_range)
    on_range(0, 0)


class OverlayScrollBar(QScrollBar):
    """幅を確保せず、内容の上に重ねて出すつまみ(11_ui_left_pane/README.md §1)。

    左ペインはつまみをマウスが上にある間しか出さないため、幅を常に確保しておくと、
    ほとんどの時間はただの空き帯になる。その幅を行の表示に使えるようにする。
    スクロール領域そのもののスクロールバーは隠し(ホイールと値の管理には使い続ける)、
    見た目だけをビューポートの右端に重ねた別のつまみで出す。
    """

    def __init__(self, area: QScrollArea, width: int) -> None:
        super().__init__(Qt.Vertical, area.viewport())
        self.area, self.bar_width = area, width
        area.setWidgetResizable(True)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        src = area.verticalScrollBar()
        src.rangeChanged.connect(self._on_range)
        src.valueChanged.connect(self.setValue)
        self.valueChanged.connect(src.setValue)
        area.viewport().installEventFilter(self)
        self._on_range(src.minimum(), src.maximum())

    def _on_range(self, lo: int, hi: int) -> None:
        src = self.area.verticalScrollBar()
        self.setRange(lo, hi)
        self.setPageStep(src.pageStep())
        self.setSingleStep(src.singleStep())
        self.setValue(src.value())
        self.setProperty("empty", hi <= lo)
        repolish(self)
        self.place()

    def place(self) -> None:
        vp = self.area.viewport()
        self.setGeometry(vp.width() - self.bar_width, 0, self.bar_width, vp.height())
        self.raise_()

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if obj is self.area.viewport() and e.type() == QEvent.Resize:
            self.place()
        return False


def opbar(t) -> tuple[QWidget, QHBoxLayout]:
    """操作エリア(ツール行)・タイトル行(本体機能パネル)の角丸のカードを作り、(外枠, 中身のレイアウト) を返す。

    全幅の帯にはせず、左右に `side` の余白を空けた角丸のカードにする(12_ui_right_pane/README.md §1)。
    カードの外端が、下のタブ・本文・webview の左右端とそろう。中身の左右にも同じ `side` を取り、
    タイトルとボタンがカードの枠に接して窮屈に見えないようにする(§2.2)。
    上下は詰める(カードの高さがそのまま操作エリアの高さになる)。
    """
    wrap = QWidget()
    outer = QHBoxLayout(wrap)
    outer.setContentsMargins(t.d("side"), 0, t.d("side"), 0)
    bar = QFrame()
    bar.setProperty("role", "opbar")
    bar.setFixedHeight(t.d("row_height") + t.d("gap") * 2)
    h = QHBoxLayout(bar)
    h.setContentsMargins(t.d("side"), t.d("gap"), t.d("side"), t.d("gap"))
    # ボタン同士の間隔も `side`。VR のスティック操作で「停止」と「ポップアウト」を押し間違えにくくする
    h.setSpacing(t.d("side"))
    outer.addWidget(bar)
    return wrap, h


def restore_scroll(pane: QWidget, area: QScrollArea, value: int) -> None:
    """組み直した後にスクロール位置を戻す。レイアウトに足した直後の部品は表示が一拍遅れ、その間はレイアウトの
    計算から漏れる。そのまま戻すと、途中でスクロール範囲が一時的に縮んで位置が先頭側へずれ、画面がブレる。
    新しい部品をその場で表示してレイアウトを済ませてから戻す。"""
    for parent in (pane, area.widget()):
        for w in parent.findChildren(QWidget, options=Qt.FindDirectChildrenOnly):
            if w.isHidden() and not w.isWindow() and not w.testAttribute(Qt.WA_WState_ExplicitShowHide):
                w.show()
    QApplication.sendPostedEvents(None, QEvent.LayoutRequest)
    area.verticalScrollBar().setValue(value)


def segmented(model: AppModel, options, current, on_pick, stretch=False, disabled=()) -> QWidget:
    w = QWidget()
    h = QHBoxLayout(w)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(0)
    group = QButtonGroup(w)
    for value, text in options:
        b = button(text, "seg")
        b.setCheckable(True)
        b.setChecked(value == current)
        b.setEnabled(value not in disabled)
        b.setMinimumWidth(model.tokens.px(48))
        b.clicked.connect(lambda _=False, v=value: on_pick(v))
        group.addButton(b)
        h.addWidget(b, 1 if stretch else 0)
    if not stretch:
        h.addStretch(1)
    return w


def confirm(model: AppModel, parent: QWidget, text: str, ok_id: str, on_ok) -> None:
    """誤操作しやすい操作の確認ダイアログ。既定ボタンはキャンセル。"""
    box = QMessageBox(QMessageBox.Warning, model.tr("ui.confirm_title"), text, parent=parent)
    yes = box.addButton(model.tr(ok_id), QMessageBox.AcceptRole)
    cancel = box.addButton(model.tr("ui.cancel"), QMessageBox.RejectRole)
    box.setDefaultButton(cancel)
    box.exec()
    if box.clickedButton() is yes:
        on_ok()


class DataTable(QTableWidget):
    """表の中だけをスクロールする表(統計・ログ。13_ui_core_panel/other_tabs.md §3・§3.1)。

    - **1行ずつ飛ばず、画素単位で動かす。** 行単位だと行の高さごとに跳んで読む位置を見失いやすい。
    - **縦のスクロールバーは、実際に動く範囲(列の見出しの下)にだけ出す。**
      Qt の既定では見出しの高さも含めた枠いっぱいに伸び、動かない範囲にもバーが見えてしまう。
    """

    def __init__(self, rows: int, cols: int) -> None:
        super().__init__(rows, cols)
        self.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)

    def updateGeometries(self) -> None:  # noqa: N802
        super().updateGeometries()
        bar = self.verticalScrollBar()
        want = QRect(bar.x(), self.horizontalHeader().geometry().bottom() + 1,
                     bar.width(), self.viewport().height())
        if bar.geometry() != want:
            bar.setGeometry(want)


class ElidedLabel(QLabel):
    """1行に収まらない文字列を省略記法で描く。全文はツールチップに出す。"""

    def __init__(self, text: str = "", role: str | None = None, tooltip: bool = True) -> None:
        super().__init__()
        self._tooltip = tooltip
        if role:
            self.setProperty("role", role)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802
        super().setText(text)
        if self._tooltip:
            self.setToolTip(text)

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        fm = self.fontMetrics()
        elided = fm.elidedText(self.text(), Qt.ElideRight, self.contentsRect().width())
        p.setPen(self.palette().color(self.foregroundRole()))
        p.drawText(self.contentsRect(), Qt.AlignVCenter | Qt.AlignLeft, elided)


class NoticeLabel(ElidedLabel):
    """(文言, tone) の並びを1行で表示する。2件以上なら model.rotated に合わせて全行同時に切り替える。"""

    def __init__(self, model: AppModel, entries: list[tuple[str, str]], role: str = "rowMsg") -> None:
        super().__init__("", role, tooltip=False)
        self.model = model
        self.entries = entries or [("", "")]
        self._show()
        if len(self.entries) > 1:
            model.rotated.connect(self._show)

    def _show(self) -> None:
        text, tone = self.entries[self.model.rotate_index % len(self.entries)]
        self.setText(text)
        if self.property("tone") != tone:
            self.setProperty("tone", tone)
            repolish(self)


class Indicator(QWidget):
    """状態インジケータ。色と形の両方で状態を表す(14_design_tokens.md §2.1)。"""

    COLOR = {"idle": "status_idle", "starting": "status_ok", "ok": "status_ok", "running": "status_ok",
             "warn": "status_warn", "error": "status_error"}

    def __init__(self, model: AppModel, state: str, size: int | None = None) -> None:
        super().__init__()
        self.model, self.state = model, state
        self._blink_on = True
        s = size or model.tokens.d("indicator")
        self.setFixedSize(s, s)
        self.setAccessibleName(model.tr(f"ui.state_{'ok' if state == 'running' else state}"))
        if state == "starting":
            model.blink.connect(self._on_blink)

    def _on_blink(self, on: bool) -> None:
        self._blink_on = on
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        """停止 ■ / 起動中 ▶(塗りと枠線を交互) / 稼働 ▶ / 通知 ◆ / エラー ✕。"""
        color = self.model.tokens.qcolor(self.COLOR[self.state])
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        if self.state == "idle":
            m = w * 0.1
            p.fillRect(QRectF(m, m, w - 2 * m, w - 2 * m), color)
        elif self.state == "warn":
            p.fillPath(_polygon((w / 2, 0), (w, w / 2), (w / 2, w), (0, w / 2)), color)
        elif self.state == "error":
            p.setPen(QPen(color, max(2.0, w * 0.24), Qt.SolidLine, Qt.RoundCap))
            m = w * 0.18
            p.drawLine(QPointF(m, m), QPointF(w - m, w - m))
            p.drawLine(QPointF(w - m, m), QPointF(m, w - m))
        elif self.state == "starting" and not self._blink_on:
            pen = max(1.2, w * 0.12)
            p.setPen(QPen(color, pen, Qt.SolidLine, Qt.SquareCap, Qt.MiterJoin))
            h = pen / 2
            p.drawPath(_polygon((w * 0.12 + h, h * 1.6), (w - h * 1.6, w / 2), (w * 0.12 + h, w - h * 1.6)))
        else:
            p.fillPath(_polygon((w * 0.12, 0), (w, w / 2), (w * 0.12, w)), color)


def _polygon(*points) -> QPainterPath:
    path = QPainterPath(QPointF(*points[0]))
    for pt in points[1:]:
        path.lineTo(QPointF(*pt))
    path.closeSubpath()
    return path


class ActivityMark(QWidget):
    """活動表示(11_ui_left_pane/row.md §1.4)。活動中 ◉ / 状態不明 ○。
    ツール行の活動中は、活動表示用の共有タイマー(間隔は設定)で通常の色と薄い色を交互に描く。
    状態不明と集計行の印は点滅させない。"""

    DIM_ALPHA = 0.4

    def __init__(self, model: AppModel, activity: dict, blink: bool = True) -> None:
        super().__init__()
        self.model, self.activity = model, activity
        self._blink_on = True
        s = model.tokens.d("indicator")
        self.setFixedSize(s, s)
        self.setAccessibleName(model.tr(model.activity_text(activity)))
        if blink and not activity["stale"]:
            self._blink_on = model.live_on           # 組み直した行も、他の行と同じ明暗から始める
            model.live_blink.connect(self._on_blink)

    def _on_blink(self, on: bool) -> None:
        self._blink_on = on
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        color = self.model.tokens.qcolor("notify_live")
        if not self._blink_on:
            color.setAlphaF(self.DIM_ALPHA)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w = self.width()
        c = QPointF(w / 2, w / 2)
        pen = max(1.5, w * 0.16)
        p.setPen(QPen(color, pen))
        p.drawEllipse(c, w / 2 - pen / 2, w / 2 - pen / 2)
        if not self.activity["stale"]:
            p.setPen(Qt.NoPen)
            p.setBrush(color)
            p.drawEllipse(c, w * 0.2, w * 0.2)


class BadgeMark(QWidget):
    """件数表示(11_ui_left_pane/row.md §1.4)。メッセージは ✉ + 件数、本体のお知らせはベル + 件数、
    それ以外は件数のみ。show_count=False は ✉ だけを描く(上部の集計で使う)。on_click があれば押せる。"""

    def __init__(self, model: AppModel, badge: dict, show_count: bool = True, on_click=None) -> None:
        super().__init__()
        self.model, self.badge, self.on_click = model, badge, on_click
        t = model.tokens
        font = self.font()
        font.setPixelSize(t.d("font_small"))
        font.setBold(True)
        self.setFont(font)
        self.text = "" if not show_count else str(badge["count"]) if badge["count"] < 100 else "99+"
        self.icon_w = round(t.d("indicator") * 1.3) if badge["kind"] in ("message", "news") else 0
        gap = t.px(3) if self.icon_w and self.text else 0
        self.setFixedSize(self.icon_w + gap + self.fontMetrics().horizontalAdvance(self.text) + 1,
                          max(t.d("indicator"), self.fontMetrics().height()))
        self.setAccessibleName(model.tr(model.badge_text(badge)))
        if on_click:
            self.setToolTip(self.accessibleName())
            self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if self.on_click and e.button() == Qt.LeftButton:
            self.on_click()
        else:
            super().mousePressEvent(e)

    def paintEvent(self, _event) -> None:  # noqa: N802
        t = self.model.tokens
        color = t.qcolor("notify_badge")
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        h = self.height()
        if self.icon_w:
            pen = max(1.2, t.k * 1.4)
            ih = self.icon_w * 0.72
            r = QRectF(pen / 2, (h - ih) / 2, self.icon_w - pen, ih)
            p.setPen(QPen(color, pen, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            if self.badge["kind"] == "news":
                s = self.icon_w - pen
                draw_bell(p, QRectF(pen / 2, (h - s) / 2, s, s))
            else:
                p.drawRect(r)
                p.drawPolyline([r.topLeft(), QPointF(r.center().x(), r.top() + ih * 0.55), r.topRight()])
        p.setPen(color)
        p.drawText(QRectF(0, 0, self.width(), h), Qt.AlignVCenter | Qt.AlignRight, self.text)


class MediaButton(QWidget):
    """メディア使用表示(11_ui_left_pane/row.md §1.6)。使用中の種類だけ出し、クリックでミュートを切り替える。
    使用中は notify_live、ミュート中は text_muted に斜線。要求の応答待ちは要求した状態を薄く描く。"""

    def __init__(self, model: AppModel, pid: str, item: dict) -> None:
        super().__init__()
        self.model, self.pid, self.kind = model, pid, item["kind"]
        self.muted, self.pending = model.media_state(pid, item)
        self._hot = False
        t = model.tokens
        self.setFixedWidth(t.d("media_button"))
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Expanding)
        self.setCursor(Qt.PointingHandCursor)
        text = model.media_text(item, self.muted)
        hint = model.tr("ui.media_click_unmute" if self.muted else "ui.media_click_mute")
        self.setToolTip(f"{text}\n{hint}")
        self.setAccessibleName(f"{text} {hint}")

    def enterEvent(self, _e) -> None:  # noqa: N802
        self._hot = True
        self.update()

    def leaveEvent(self, _e) -> None:  # noqa: N802
        self._hot = False
        self.update()

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            self.model.toggle_mute(self.pid, self.kind)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        self.mousePressEvent(e)                      # 行の起動/停止には渡さない

    def paintEvent(self, _event) -> None:  # noqa: N802
        t = self.model.tokens
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        s = t.d("media_icon")
        # 行の2段目(メッセージ)の高さに合わせて下寄せで描く。クリック範囲は行の高さいっぱい
        box = QRectF((self.width() - s) / 2, self.height() - s - t.px(4), s, s)
        if self._hot:
            p.setPen(Qt.NoPen)
            p.setBrush(t.qcolor("surface_hover"))
            p.drawRoundedRect(QRectF(0, box.top() - t.px(4), self.width(), s + t.px(8)), t.d("radius"), t.d("radius"))
        color = t.qcolor("text_muted" if self.muted else "notify_live")
        if self.pending:
            color.setAlphaF(0.5)
        p.setPen(QPen(color, max(1.2, s * 0.09), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.setBrush(Qt.NoBrush)
        getattr(self, f"_draw_{self.kind}")(p, box, color)
        if self.muted:
            p.setPen(QPen(color, max(1.4, s * 0.11), Qt.SolidLine, Qt.RoundCap))
            p.drawLine(QPointF(box.left() + s * 0.06, box.top() + s * 0.06),
                       QPointF(box.right() - s * 0.06, box.bottom() - s * 0.06))

    @staticmethod
    def _pt(box: QRectF, x: float, y: float) -> QPointF:
        return QPointF(box.left() + box.width() * x, box.top() + box.height() * y)

    def _draw_audio(self, p, box, color) -> None:
        path = _polygon(*[(self._pt(box, x, y).x(), self._pt(box, x, y).y())
                          for x, y in ((0.06, 0.36), (0.28, 0.36), (0.52, 0.12), (0.52, 0.88), (0.28, 0.64),
                                       (0.06, 0.64))])
        p.fillPath(path, color)
        if not self.muted:
            w = box.width()
            for r in (0.2, 0.36):
                p.drawArc(QRectF(box.left() + w * (0.5 - r), box.top() + w * (0.5 - r), w * 2 * r, w * 2 * r),
                          -50 * 16, 100 * 16)

    def _draw_mic(self, p, box, color) -> None:
        w = box.width()
        p.setBrush(color)
        p.drawRoundedRect(QRectF(box.left() + w * 0.36, box.top() + w * 0.02, w * 0.28, w * 0.54), w * 0.14, w * 0.14)
        p.setBrush(Qt.NoBrush)
        p.drawArc(QRectF(box.left() + w * 0.2, box.top() + w * 0.18, w * 0.6, w * 0.54), 180 * 16, 180 * 16)
        p.drawLine(self._pt(box, 0.5, 0.72), self._pt(box, 0.5, 0.92))
        p.drawLine(self._pt(box, 0.3, 0.94), self._pt(box, 0.7, 0.94))

    def _draw_screen(self, p, box, color) -> None:
        w = box.width()
        p.drawRoundedRect(QRectF(box.left() + w * 0.04, box.top() + w * 0.1, w * 0.92, w * 0.62), w * 0.08, w * 0.08)
        p.fillRect(QRectF(box.left() + w * 0.2, box.top() + w * 0.25, w * 0.6, w * 0.32), color)
        p.drawLine(self._pt(box, 0.5, 0.74), self._pt(box, 0.5, 0.9))
        p.drawLine(self._pt(box, 0.28, 0.92), self._pt(box, 0.72, 0.92))

    def _draw_stream(self, p, box, color) -> None:
        w = box.width()
        c = self._pt(box, 0.5, 0.5)
        p.setBrush(color)
        p.drawEllipse(c, w * 0.11, w * 0.11)
        p.setBrush(Qt.NoBrush)
        for r in (0.27, 0.45):
            rect = QRectF(c.x() - w * r, c.y() - w * r, w * 2 * r, w * 2 * r)
            p.drawArc(rect, -45 * 16, 90 * 16)
            p.drawArc(rect, 135 * 16, 90 * 16)


# ---------------------------------------------------------------------------
# 左ペイン
# ---------------------------------------------------------------------------
class ToolRow(QFrame):
    clicked = Signal(str)
    double_clicked = Signal(str)

    def __init__(self, model: AppModel, rid: str, state: str, title: str, entries: list[tuple[str, str]],
                 selected: bool, badge: str | None = None, tooltip: str = "", activity: dict | None = None,
                 count: dict | None = None, media: list | None = None, owner=None, pinned: bool = False, on_count=None) -> None:
        super().__init__()
        t = model.tokens
        self.rid = rid
        self.owner = owner                           # LeftPane(フォーカスの枠をキーボード操作のときだけ出す)
        self.inset = t.d("row_inset")
        message = "\n".join(text for text, _tone in entries)
        self.setProperty("selected", selected)
        self.setProperty("hot", False)
        self.setProperty("pinned", pinned)
        self.setProperty("kbfocus", False)
        # クリックでのフォーカスは当たり判定の内側だけで移す。留めた行の複製はフォーカスを持たない
        self.setFocusPolicy(Qt.NoFocus if pinned else Qt.TabFocus)
        self.setMouseTracking(True)
        self.setFixedHeight(t.d("row_height_wide"))
        self.setToolTip(tooltip or message)
        self.setAccessibleName(f"{title} {message}")

        # 行の内側の左右の余白。タイトルバーの集計もこの値を使って左端をそろえる(Tokens.summary_inset)
        self.pad = t.d("gap")
        self.border = t.d("focus_ring")              # QSS の ToolRow の枠。レイアウトの外側に入る
        self.media_box: QWidget | None = None
        self.media_width = 0
        g = QGridLayout(self)
        g.setContentsMargins(self.pad, max(0, t.px(4) - self.inset), self.pad, max(0, t.px(4) - self.inset))
        g.setHorizontalSpacing(t.d("gap"))
        g.addWidget(Indicator(model, state), 0, 0, Qt.AlignVCenter)
        top = QHBoxLayout()
        top.setSpacing(t.px(6))
        if activity:                                 # 活動 → 件数 → タイトル の順。無いものは詰める
            top.addWidget(ActivityMark(model, activity), 0, Qt.AlignVCenter)
        if count:
            top.addWidget(BadgeMark(model, count, on_click=on_count), 0, Qt.AlignVCenter)
        top.addWidget(ElidedLabel(title, "rowTitle", tooltip=False), 1)
        if badge:
            top.addWidget(label(badge, "badge"))
        if media:                                    # 右下: 使用中のメディアだけを並べる(§2.6)
            self.media_box = QWidget(self)
            box = QHBoxLayout(self.media_box)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(t.px(2))
            for item in media:
                box.addWidget(MediaButton(model, rid, item))
            self.media_width = len(media) * t.d("media_button") + (len(media) - 1) * t.px(2)
        # タイトルとメッセージは間を空けずに重ね、2段まとめて行の縦中央に置く
        text = QVBoxLayout()
        text.setSpacing(0)
        text.addStretch(1)
        text.addLayout(top)
        # メディアのアイコンは行の右端に重ねて置く(_place_media)。タイトルの幅を削らないため、
        # 幅を譲るのはメッセージの段だけにする(§2.6)
        msg = QHBoxLayout()
        msg.setSpacing(0)
        msg.addWidget(NoticeLabel(model, entries), 1)
        if self.media_width:
            msg.addSpacing(self.media_width + t.px(4))
        text.addLayout(msg)
        text.addStretch(1)
        g.addLayout(text, 0, 1)
        g.setColumnStretch(1, 1)

    def _place_media(self) -> None:
        """メディアのアイコンを行の右端へ重ねて置く。クリックできる高さは行の2段分を保つ(§2.6)。"""
        if self.media_box is None:
            return
        x = self.width() - self.pad - self.border - self.media_width
        self.media_box.setGeometry(x, self.inset, self.media_width, self.height() - self.inset * 2)
        self.media_box.raise_()

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self._place_media()

    def _hit(self, e) -> bool:
        """背景を描く範囲(上下 row_inset を除いた内側)だけをクリック対象にする。
        行の高さは変えずに、隣の行との間に反応しない隙間を作る(14_design_tokens.md §4)。"""
        return self.inset <= e.position().y() < self.height() - self.inset

    def _set_hot(self, hot: bool) -> None:
        if self.property("hot") != hot:
            self.setProperty("hot", hot)
            self.setCursor(Qt.PointingHandCursor if hot else Qt.ArrowCursor)
            repolish(self)

    def set_kbfocus(self, on: bool) -> None:
        if self.property("kbfocus") != on:
            self.setProperty("kbfocus", on)
            repolish(self)

    def enterEvent(self, e) -> None:  # noqa: N802
        self._set_hot(self._hit(e))

    def mouseMoveEvent(self, e) -> None:  # noqa: N802
        self._set_hot(self._hit(e))

    def leaveEvent(self, _e) -> None:  # noqa: N802
        self._set_hot(False)

    def focusInEvent(self, e) -> None:  # noqa: N802
        """フォーカスの枠はキーボードで移したときだけ出す(クリックした直後は出さない)。"""
        super().focusInEvent(e)
        if self.owner is not None:
            if e.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason):
                self.owner.kb_focus = True
            self.set_kbfocus(self.owner.kb_focus)

    def focusOutEvent(self, e) -> None:  # noqa: N802
        super().focusOutEvent(e)
        self.set_kbfocus(False)

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton and self._hit(e):
            if self.owner is not None:
                self.owner.kb_focus = False
            self.set_kbfocus(False)
            if self.focusPolicy() != Qt.NoFocus:
                self.setFocus(Qt.MouseFocusReason)
            self.clicked.emit(self.rid)

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton and self._hit(e):
            self.double_clicked.emit(self.rid)

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
            if self.owner is not None:
                self.owner.kb_focus = True
            self.clicked.emit(self.rid)
            return
        super().keyPressEvent(e)


class ToolList(QScrollArea):
    """左ペインの行(本体機能行・ツール行)を並べるスクロール領域。上下キーは表示中の行だけを移動する(§6.3)。
    つまみは幅を確保せず、行の上に重ねて出す(§1)。"""

    def __init__(self, model: AppModel, owner) -> None:
        super().__init__()
        self.model, self.owner = model, owner
        self.bar = OverlayScrollBar(self, model.tokens.px(12))

    def keyPressEvent(self, e) -> None:  # noqa: N802
        if e.key() in (Qt.Key_Up, Qt.Key_Down):
            m = self.model
            self.owner.kb_focus = True
            ids = ["core", *m.left_order()]
            i = ids.index(m.selected) if m.selected in ids else 0
            i += 1 if e.key() == Qt.Key_Down else -1
            m.select(ids[max(0, min(len(ids) - 1, i))])
            return
        super().keyPressEvent(e)


class StatusSummary(QWidget):
    """集計(§1.1)。タイトルバーの左端に 稼働 / 停止 / 通知 / エラー / 活動中 / メッセージ を1列で並べる。
    0件の項目も出して位置を固定し、薄く描く。
    項目の間隔はすべて同じにし、数字の欄は2桁分の幅を取る(99+ のときだけその項目が広がる)。"""

    DIM_OPACITY = 0.35

    def __init__(self, model: AppModel) -> None:
        super().__init__()
        m, t = model, model.tokens
        c = m.status_counts()
        row = QHBoxLayout(self)
        # 左寄せ。左端の余白は、すぐ下の左ペインの行の印と左端がそろう値にする(§1.1)
        row.setContentsMargins(t.summary_inset(), 0, 0, 0)
        row.setSpacing(t.d("summary_gap"))
        cells = [(Indicator(m, s), c[s], m.tr("ui.summary_state", state=m.tr(f"ui.state_{s}"), count=c[s]))
                 for s in ("ok", "idle", "warn", "error")]
        cells += [(ActivityMark(m, {"label": "", "stale": False}, blink=False), c["live"],
                   m.tr("ui.summary_live", count=c["live"])),
                  (BadgeMark(m, {"kind": "message", "count": c["message"], "label": ""}, show_count=False),
                   c["message"], m.tr("ui.summary_message", count=c["message"]))]
        for mark, count, text in cells:
            w = QWidget()
            cell = QHBoxLayout(w)
            cell.setContentsMargins(0, 0, 0, 0)
            cell.setSpacing(t.px(4))
            cell.addWidget(mark, 0, Qt.AlignVCenter)
            num = label(str(count) if count < 100 else "99+", "count")
            num.setMinimumWidth(num.fontMetrics().horizontalAdvance("99") + 1)
            cell.addWidget(num, 0, Qt.AlignVCenter)
            w.setToolTip(text)
            w.setAccessibleName(text)
            if not count:
                fx = QGraphicsOpacityEffect(w)
                fx.setOpacity(self.DIM_OPACITY)
                w.setGraphicsEffect(fx)
            row.addWidget(w)
        row.addStretch(1)


class PinnedRow(QFrame):
    """一覧の上端・下端に留めた行の複製(§7)。一覧の行の上へ重ね、一覧側との境に線を1本引く。"""

    def __init__(self, parent: QWidget, row: ToolRow, line: int) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setProperty("role", "pinned")
        v = QVBoxLayout(self)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.rules = []
        for _ in range(2):
            rule = QFrame()
            rule.setProperty("role", "pinRule")
            rule.setFixedHeight(line)
            self.rules.append(rule)
        v.addWidget(self.rules[0])
        v.addWidget(row)
        v.addWidget(self.rules[1])
        self.hide()

    def place(self, x: int, y: int, width: int, at_top: bool) -> None:
        self.rules[0].setVisible(not at_top)
        self.rules[1].setVisible(at_top)
        self.setGeometry(x, y, width, self.sizeHint().height())
        self.show()
        self.raise_()


class LeftPane(QWidget):
    """上部の「すべて表示」は固定し、行の一覧だけをスクロールする(§1)。
    活動表示・メディア使用表示のある行は、スクロールしても一覧の上端・下端に留める(§7)。"""

    def __init__(self, model: AppModel) -> None:
        super().__init__()
        self.model = model
        self.kb_focus = False                        # 直近の行の移動がキーボードによるものか
        self.setObjectName("LeftPane")
        self.setAttribute(Qt.WA_StyledBackground, True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.head = QVBoxLayout()
        self.head.setContentsMargins(0, 0, 0, 0)
        outer.addLayout(self.head)
        self.list = ToolList(model, self)
        outer.addWidget(self.list, 1)
        body = QWidget()
        self.box = QVBoxLayout(body)
        self.list.setWidget(body)
        self.sticky: list[ToolRow] = []
        self.rows: dict[str, ToolRow] = {}
        self.pins: dict[str, PinnedRow] = {}
        sb = self.list.verticalScrollBar()
        sb.valueChanged.connect(lambda _v: self.place_pins())
        sb.rangeChanged.connect(lambda *_: self.place_pins())
        # つまみはマウスが左ペインの上にある間だけ見せる(§1)。つまみを離した先が左ペインの外のこともあるので確認する
        self.list.bar.sliderReleased.connect(lambda: self.set_bar_away(not self.underMouse()))
        self.set_bar_away(True)
        self.list.viewport().installEventFilter(self)
        model.changed.connect(self.rebuild)
        self.rebuild()

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        if obj is self.list.viewport() and e.type() == QEvent.Resize:
            QTimer.singleShot(0, self.place_pins)
        return False

    # ------------------------------------------------------------------
    # スクロールバーのつまみは、マウスが左ペインの上にある間だけ見せる(§1)。
    # 幅は常に確保しているので、出し入れしても行の幅は動かない(10_ui_layout.md §3)。
    # Qt は入退出を親までまとめて送るため、行やボタンの上に入っても左ペインは「上にある」ままになる。
    def enterEvent(self, e) -> None:  # noqa: N802
        self.set_bar_away(False)
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:  # noqa: N802
        # つまみをつかんだままペインの外へ出たときは、操作中なので消さない
        self.set_bar_away(not self.list.bar.isSliderDown())
        super().leaveEvent(e)

    def set_bar_away(self, away: bool) -> None:
        sb = self.list.bar
        if sb.property("away") != away:
            sb.setProperty("away", away)
            repolish(sb)

    def _row(self, rid: str, pinned: bool = False) -> ToolRow:
        m = self.model
        if rid == "core":
            r = ToolRow(m, "core", m.core_state(), m.tr("ui.core_row"), m.core_entries(), m.selected == "core",
                        count=m.news_badge(), owner=self, on_count=lambda: m.select("core", "news"))
        else:
            p = m.plugin(rid)
            r = ToolRow(m, rid, m.display_state(p), m.name(rid), m.row_entries(p), m.selected == rid,
                        m.tr("ui.popped_badge") if rid in m.popped else None, m.tooltip(p),
                        activity=p["activity"], count=p["badge"], media=p["media"], owner=self, pinned=pinned)
            r.double_clicked.connect(m.toggle)       # ダブルクリックは起動/停止のみ(10_ui_layout.md §6.1)
        r.clicked.connect(lambda rid: m.select(rid))
        return r

    def rebuild(self) -> None:
        m, t = self.model, self.model.tokens
        # いまフォーカスを持っている部品で判定する。`self.focusWidget()` は最後に押した行を返し続けるので、
        # ツールの画面で入力している最中でも「左ペインにある」と判定し、行へフォーカスを奪ってしまう
        focus = QApplication.focusWidget()
        had_focus = focus is not None and self.isAncestorOf(focus)
        scroll = self.list.verticalScrollBar().value()
        self.setFixedWidth(t.d("left_width"))
        clear_layout(self.head)
        clear_layout(self.box)
        for pin in self.pins.values():
            pin.hide()
            pin.deleteLater()
        self.pins, self.sticky = {}, []

        head = QFrame()
        head.setProperty("role", "leftHead")
        hb = QHBoxLayout(head)
        # 左右の余白は下の行と同じ(左 radius / 右 gap)。右端は下の行の右端と揃える
        hb.setContentsMargins(t.d("radius"), t.px(6), t.d("gap"), t.px(2))
        hidden = m.hidden_count()
        # 枠も塗りもない地味な見た目にする代わり、文字だけでは埋もれるので ＝＝ で挟んで目立たせる(§6.2)
        show_all = button(SHOW_ALL_DECOR.format(m.tr("ui.show_all_off" if m.show_all else "ui.show_all")), "mini",
                          lambda: m.set_show_all(not m.show_all))
        show_all.setToolTip(m.tr("ui.show_all_off_hint") if m.show_all else m.tr("ui.show_all_hint", count=hidden))
        show_all.setAccessibleName(show_all.toolTip())
        show_all.setEnabled(m.show_all or hidden > 0)
        show_all.setProperty("active", m.show_all)   # すべて表示中だけ塗る
        # 中央に置き、幅は左ペインの約2/3で固定する(文言が変わっても押せる範囲を変えない。§6.2)。幅は QSS の #ShowAll
        show_all.setObjectName("ShowAll")
        hb.addStretch(1)
        hb.addWidget(show_all, 0, Qt.AlignVCenter)
        hb.addStretch(1)
        self.head.addWidget(head)

        # 左端の余白は radius 分だけにする。選択の縦線を画面の左端に寄せ、行の中身もその分だけ左へ寄せる(§4)。
        # 右端はつまみの幅を確保しない代わりに gap を空ける(§1)。つまみは出ている間だけ行の右端に重なる
        self.box.setContentsMargins(t.d("radius"), 0, t.d("gap"), t.d("pad"))
        self.box.setSpacing(t.px(2))
        rows = [self._row("core")]
        for pid in m.left_order():                   # 「一覧に表示」を外したツールは強い通知がある間だけ出す(§6)
            rows.append(self._row(pid))
            if sticky_in_left_pane(m.plugin(pid)):
                self.sticky.append(rows[-1])
        self.rows = {r.rid: r for r in rows}
        for r in rows:
            self.box.addWidget(r)
            if had_focus and r.property("selected"):
                r.setFocus()
        self.box.addStretch(1)
        for r in self.sticky:                        # 留めるときに重ねる複製。位置は place_pins で決める
            self.pins[r.rid] = PinnedRow(self.list.viewport(), self._row(r.rid, pinned=True), t.d("border_width"))
        restore_scroll(self, self.list, scroll)
        if m.scroll_to:                              # 並べ替えた行を追えるようにする(§3)
            self.reveal(m.scroll_to)
            m.scroll_to = None
        self.place_pins()

    def reveal(self, rid: str) -> None:
        """並べ替えた行を、上下に隣の行が見える位置までスクロールする(§3)。"""
        row = self.rows.get(rid)
        if row is None:
            return
        sb = self.list.verticalScrollBar()
        margin = self.model.tokens.d("row_height_wide")     # 上下に1行分を残し、移動先の前後が見えるようにする
        top = row.mapTo(self.list.widget(), QPoint(0, 0)).y()
        value = sb.value()
        if top - margin < value:
            value = top - margin
        elif top + row.height() + margin > value + self.list.viewport().height():
            value = top + row.height() + margin - self.list.viewport().height()
        sb.setValue(max(sb.minimum(), min(sb.maximum(), value)))

    def place_pins(self) -> None:
        """一覧の表示範囲から出る行を、上端・下端へ一覧の順に積んで留める。
        積む数は上下それぞれ表示範囲の高さの半分まで(それを超えた分は通常どおりスクロールで隠れる)。"""
        if not self.sticky:
            return
        vp = self.list.viewport()
        vh = vp.height()
        h = self.sticky[0].height() + self.model.tokens.d("border_width")
        cap = max(1, (vh // 2) // h)
        pos = {r.rid: r.mapTo(vp, QPoint(0, 0)) for r in self.sticky}
        top = [r.rid for i, r in enumerate(self.sticky) if pos[r.rid].y() < i * h]
        rest = [r for r in self.sticky if r.rid not in top]
        bottom = [r.rid for i, r in enumerate(reversed(rest)) if pos[r.rid].y() + r.height() > vh - i * h]
        top, bottom = top[-cap:], list(reversed(bottom[:cap]))
        for r in self.sticky:
            pin = self.pins[r.rid]
            if r.rid in top:
                pin.place(pos[r.rid].x(), top.index(r.rid) * h, r.width(), at_top=True)
            elif r.rid in bottom:
                pin.place(pos[r.rid].x(), vh - (len(bottom) - bottom.index(r.rid)) * h, r.width(), at_top=False)
            else:
                pin.hide()
        self.list.bar.raise_()               # 留めた行より手前に出す(つまみが隠れないように)
