"""独自のタイトルバーと、枠なしウィンドウの移動・リサイズ(core/10_ui_layout.md §7)。

Windows 標準のタイトルバーの代わりに、アプリの配色で描いたタイトルバーを置く。
- 中央にウィンドウのタイトル。本体では左端に集計(11_ui_left_pane/README.md §1.1)を1列で出す。
- 右端に操作ボタン。本体は [位置を初期化] [最小化] [閉じる]、
  ポップアウトは [1:1] [1:1.25] [最小化] [戻る]。ポップアウトは左端に表示スケール(S/M/L)を置く。
- ボタン以外の場所を押したまま動かすとウィンドウを移動する(OS の移動処理に任せる)。
- 縁を押したまま動かすとリサイズする。本体もポップアウトも幅が固定なので上下の縁だけが反応する。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QWidget

from .model import AppModel


def draw_bell(p: QPainter, r: QRectF) -> None:
    """ベルの輪郭(未読のお知らせの印)。色と太さは、呼ぶ側がペンで決める。"""
    def at(x: float, y: float) -> QPointF:
        return QPointF(r.left() + r.width() * x, r.top() + r.height() * y)
    path = QPainterPath(at(0.04, 0.78))
    path.cubicTo(at(0.24, 0.62), at(0.12, 0.06), at(0.5, 0.06))
    path.cubicTo(at(0.88, 0.06), at(0.76, 0.62), at(0.96, 0.78))
    path.closeSubpath()
    p.drawPath(path)
    p.drawLine(at(0.38, 0.97), at(0.62, 0.97))


class CaptionButton(QPushButton):
    """タイトルバーの操作ボタン。記号はフォントに頼らず線で描く(環境によって字形が変わらないように)。"""

    def __init__(self, model: AppModel, kind: str, tooltip: str, on_click, bar: str | None = None) -> None:
        super().__init__()
        self.model, self.kind = model, kind
        self.setProperty("variant", "captionClose" if kind == "close" else "caption")
        if bar:
            self.setProperty("bar", bar)           # ポップアウトは高さがタイトルバーに合わせて変わる
        self.setFocusPolicy(Qt.NoFocus)
        self.setToolTip(tooltip)
        self.setAccessibleName(tooltip)
        self.clicked.connect(lambda _=False: on_click())

    def paintEvent(self, e) -> None:  # noqa: N802
        super().paintEvent(e)
        t = self.model.tokens
        hot = self.underMouse()
        if self.kind == "update":
            color = t.qcolor("accent")
        elif self.kind == "news":
            color = t.qcolor("notify_badge")
        else:
            color = t.qcolor("bg" if hot and self.kind == "close" else "text" if hot else "text_muted")
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(color, max(1.0, t.k * 1.1), Qt.SolidLine, Qt.FlatCap, Qt.MiterJoin))
        s = t.px(10)
        box = QRectF((self.width() - s) / 2, (self.height() - s) / 2, s, s)
        if self.kind == "minimize":
            p.drawLine(QPointF(box.left(), box.center().y()), QPointF(box.right(), box.center().y()))
        elif self.kind == "maximize":
            p.drawRect(box)
        elif self.kind == "restore":
            d = s * 0.25
            p.drawRect(QRectF(box.left(), box.top() + d, s - d, s - d))
            p.drawPolyline([QPointF(box.left() + d, box.top() + d), QPointF(box.left() + d, box.top()),
                            QPointF(box.right(), box.top()), QPointF(box.right(), box.bottom() - d),
                            QPointF(box.right() - d, box.bottom() - d)])
        elif self.kind == "close":
            p.drawLine(box.topLeft(), box.bottomRight())
            p.drawLine(box.topRight(), box.bottomLeft())
        elif self.kind == "update":
            # 下向きの矢印と、その下の線(取り込む)
            x = box.center().x()
            p.setPen(QPen(color, max(1.0, t.k * 1.6), Qt.SolidLine, Qt.FlatCap, Qt.MiterJoin))
            p.drawLine(QPointF(x, box.top()), QPointF(x, box.top() + s * 0.72))
            p.drawPolyline([QPointF(x - s * 0.34, box.top() + s * 0.38), QPointF(x, box.top() + s * 0.72),
                            QPointF(x + s * 0.34, box.top() + s * 0.38)])
            p.drawLine(QPointF(box.left(), box.bottom()), QPointF(box.right(), box.bottom()))
        elif self.kind == "news":
            p.setPen(QPen(color, max(1.0, t.k * 1.4), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            draw_bell(p, box.adjusted(-t.px(1), -t.px(1), t.px(1), t.px(1)))
        elif self.kind == "back":
            # 左向きの矢印(ポップアウトを閉じて本体の右ペインへ戻す)
            y = box.center().y()
            p.drawLine(QPointF(box.right(), y), QPointF(box.left(), y))
            p.drawPolyline([QPointF(box.left() + s * 0.4, box.top() + s * 0.1),
                            QPointF(box.left(), y), QPointF(box.left() + s * 0.4, box.bottom() - s * 0.1)])
        elif self.kind in ("ratio_square", "ratio_tall"):
            # 縦横比の見本をそのまま描く。並べたときに形の違いが分かるよう、
            # 縦長のほうは幅を狭めるだけでなく、正方形より背を高くする
            w, hh = (s * 0.9, s * 0.9) if self.kind == "ratio_square" else (s * 0.72, s * 1.1)
            p.drawRect(QRectF(box.center().x() - w / 2, box.center().y() - hh / 2, w, hh))
        elif self.kind == "reset":
            # 画面の枠と、その中央の点(ウィンドウを画面の中央へ戻す)
            p.drawRect(QRectF(box.left(), box.top() + s * 0.1, s, s * 0.8))
            p.setBrush(color)
            p.drawEllipse(box.center(), s * 0.14, s * 0.14)


class TitleBar(QWidget):
    def __init__(self, model: AppModel, window, title: str, buttons: list[tuple[str, str, object]],
                 left: QWidget | None = None, maximizable: bool = False, bar: str | None = None) -> None:
        super().__init__()
        self.model, self.window_ = model, window
        self.maximizable = maximizable
        self.bar = bar
        self.setObjectName("TitleBar")
        self.setAttribute(Qt.WA_StyledBackground, True)
        t = model.tokens
        self.setFixedHeight(t.d(self.height_token))
        h = QHBoxLayout(self)
        # 左の部品(本体の集計・ポップアウトの表示スケール)は左端から置き、部品側で余白を取る
        h.setContentsMargins(0 if left is not None else t.d("pad"), 0, 0, 0)
        h.setSpacing(0)
        self.left = QHBoxLayout()
        self.left.setContentsMargins(0, 0, 0, 0)
        h.addLayout(self.left)
        if left is not None:
            self.left.addWidget(left)
        h.addStretch(1)
        self.buttons: dict[str, CaptionButton] = {}
        for kind, tip, fn in buttons:
            b = CaptionButton(model, kind, tip, fn, bar=bar)
            self.buttons[kind] = b
            h.addWidget(b)
        # タイトルはウィンドウ全体の中央に置く(左右の部品の幅に左右されない)。クリックは下へ通す
        self.title = QLabel(title, self)
        self.title.setProperty("role", "popoutTitle" if bar == "popout" else "windowTitle")
        self.title.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.title.setAlignment(Qt.AlignCenter)

    @property
    def height_token(self) -> str:
        return "title_bar_popout" if self.bar == "popout" else "title_bar"

    def set_left(self, widget: QWidget) -> None:
        while self.left.count():
            item = self.left.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self.left.addWidget(widget)

    def set_title(self, text: str) -> None:
        self.title.setText(text)
        self._place_title()

    def _place_title(self) -> None:
        w = self.title.sizeHint().width() + self.model.tokens.d("pad") * 2
        self.title.setGeometry(int((self.width() - w) / 2), 0, w, self.height())
        self.title.lower()

    def resizeEvent(self, e) -> None:  # noqa: N802
        super().resizeEvent(e)
        self._place_title()

    def mousePressEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton:
            handle = self.window_.windowHandle()
            if getattr(self.window_, "maximized", False):
                return                               # 最大化中は移動しない(戻してから動かす)
            if handle is not None:
                handle.startSystemMove()

    def mouseDoubleClickEvent(self, e) -> None:  # noqa: N802
        if e.button() == Qt.LeftButton and self.maximizable:
            self.window_.toggle_maximized()


class FramelessHelper(QObject):
    """枠なしウィンドウの縁でのリサイズ。ウィンドウ内のどの部品(webview を含む)の上でも縁を判定するため、
    アプリケーション全体のイベントを見る。"""

    def __init__(self, window, edges: Qt.Edge, grip: int) -> None:
        super().__init__(window)
        self.window_, self.allowed, self.grip = window, edges, grip
        self._cursor = False
        QApplication.instance().installEventFilter(self)

    def _edges(self, global_pos) -> Qt.Edge:
        w = self.window_
        if getattr(w, "maximized", False) or w.isMinimized():
            return Qt.Edge(0)
        pos = w.mapFromGlobal(global_pos)
        g = self.grip
        edges = Qt.Edge(0)
        if pos.x() < g:
            edges |= Qt.LeftEdge
        if pos.x() >= w.width() - g:
            edges |= Qt.RightEdge
        if pos.y() < g:
            edges |= Qt.TopEdge
        if pos.y() >= w.height() - g:
            edges |= Qt.BottomEdge
        return edges & self.allowed

    def _set_cursor(self, edges) -> None:
        shape = None
        if edges in (Qt.LeftEdge | Qt.TopEdge, Qt.RightEdge | Qt.BottomEdge):
            shape = Qt.SizeFDiagCursor
        elif edges in (Qt.RightEdge | Qt.TopEdge, Qt.LeftEdge | Qt.BottomEdge):
            shape = Qt.SizeBDiagCursor
        elif edges & (Qt.LeftEdge | Qt.RightEdge):
            shape = Qt.SizeHorCursor
        elif edges & (Qt.TopEdge | Qt.BottomEdge):
            shape = Qt.SizeVerCursor
        if shape is None:
            if self._cursor:
                QApplication.restoreOverrideCursor()
                self._cursor = False
            return
        if self._cursor:
            QApplication.changeOverrideCursor(shape)
        else:
            QApplication.setOverrideCursor(shape)
            self._cursor = True

    def eventFilter(self, obj, e) -> bool:  # noqa: N802
        kind = e.type()
        if kind not in (QEvent.MouseMove, QEvent.MouseButtonPress, QEvent.Leave):
            return False
        if kind == QEvent.Leave:
            if obj is self.window_ and self._cursor:
                self._set_cursor(Qt.Edge(0))
            return False
        if not isinstance(obj, QWidget) or obj.window() is not self.window_:
            return False
        edges = self._edges(e.globalPosition().toPoint())
        if kind == QEvent.MouseMove:
            if not e.buttons():
                self._set_cursor(edges)
            return False
        if e.button() == Qt.LeftButton and edges:
            handle = self.window_.windowHandle()
            if handle is not None:
                handle.startSystemResize(edges)
                return True
        return False
