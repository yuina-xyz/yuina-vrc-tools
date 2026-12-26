"""右ペイン: ツール行選択時の操作エリアと表示領域、ポップアウト(core/12_ui_right_pane/)。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QTimer, QUrl, Qt
from PySide6.QtWebEngineCore import QWebEnginePage
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import (QApplication, QFrame, QHBoxLayout, QMainWindow, QScrollArea, QVBoxLayout,
                               QWidget)

from ..localization import Msg
from .core_panel import CorePanel
from .model import AppModel
from .widgets import (ElidedLabel, Indicator, button, clear_layout, label, opbar, repolish,
                      set_min_text_width, setup_scroll)


LOAD_WAIT_MS = 3000          # これだけ待っても読み込みが終わらなければ、そのまま画面を出す(webview_host.md §1)
IDLE_MAIN_SEC = 20 * 60      # 本体の右ペインに出している画面を止めるまでの、操作が無い時間(webview_memory.md §2)
IDLE_POPOUT_SEC = 60 * 60    # ポップアウトの画面を止めるまでの、操作が無い時間(webview_memory.md §2)
COVER_MS = 150               # webview を付け替えた直後、地色で覆っておく時間(webview_host.md §1)


def cover_swap(parent: QWidget, top: int, ms: int = COVER_MS) -> None:
    """webview を付け替えた直後の数コマを、本体の地色で覆う(webview_host.md §1)。

    付け替えた直後の1〜3コマは、ページの内容でも本体が指定した下地でもなく、
    ブラウザ既定の地色(ダークでは `#121212`)が出る。ページ側の CSS でも
    `QWebEnginePage` の背景色でも消せないので、その間だけ上から隠す。
    """
    cover = QWidget(parent)
    cover.setObjectName("WebviewCover")
    cover.setAttribute(Qt.WA_StyledBackground, True)
    cover.setGeometry(0, top, parent.width(), max(0, parent.height() - top))
    cover.raise_()
    cover.show()
    QTimer.singleShot(ms, cover.deleteLater)


class ToolPage(QWebEnginePage):
    """ツールが伝えた URL の配下だけを表示する。別の URL へ移動する手段を持たせない。"""

    def __init__(self, base: str, parent=None) -> None:
        super().__init__(parent)
        self.base = base

    def acceptNavigationRequest(self, url, _type, _is_main_frame) -> bool:  # noqa: N802
        return url.toString().startswith(self.base)

    def createWindow(self, _type):  # noqa: N802
        return None


class FileDrop(QObject):
    """webview へ落とされたファイル・フォルダのパスを本体で受け取り、そのツールへ渡す(webview_host.md §2)。

    Chromium はページへ OS のパスを渡さない(中身だけを渡す)ので、パスが要る機能はここで受ける。
    受け取らずに放っておくと落としたファイルを webview が開いてしまい、ツールの画面が消えるため、
    ページがドロップを使う・使わないにかかわらず、ここで必ず止める。

    描画用の子ウィジェットは webview を作った後に増えるので、子が増えるたびに見張りを足す。
    """

    def __init__(self, view: QWebEngineView, pid: str, on_drop) -> None:
        super().__init__(view)
        self.view, self.pid, self.on_drop = view, pid, on_drop
        self._watch(view)

    def _watch(self, w: QWidget) -> None:
        w.setAcceptDrops(True)
        w.installEventFilter(self)
        for c in w.children():
            if isinstance(c, QWidget):
                self._watch(c)

    @staticmethod
    def _paths(mime) -> list[str]:
        """この PC のファイル・フォルダだけを取り出す(ブラウザからのリンクなどは受け取らない)。"""
        if mime is None or not mime.hasUrls():
            return []
        return [u.toLocalFile() for u in mime.urls() if u.isLocalFile()]

    def eventFilter(self, obj, ev):  # noqa: N802  Qt の名前
        kind = ev.type()
        if kind == QEvent.ChildAdded:
            child = ev.child()
            if isinstance(child, QWidget):
                self._watch(child)
            return False
        if kind in (QEvent.DragEnter, QEvent.DragMove):
            if self._paths(ev.mimeData()):
                ev.acceptProposedAction()
                return True
        elif kind == QEvent.Drop:
            paths = self._paths(ev.mimeData())
            if paths:
                ev.acceptProposedAction()
                x, y = self._page_pos(obj, ev)
                self.on_drop(self.pid, paths, x, y)
                return True
        return False

    def _page_pos(self, obj, ev) -> tuple[int, int]:
        """落とした場所を、ページの中の CSS ピクセル(左上が原点)にして返す(webview_host.md §2)。

        イベントを受け取るのは描画用の子ウィジェットのことがあるので、いったん画面の座標へ
        直してから webview の座標へ戻す。表示スケール(S/M/L)は webview のズーム倍率として
        掛かっているので、割ってページの座標系に合わせる。
        """
        try:
            local = self.view.mapFromGlobal(obj.mapToGlobal(ev.position().toPoint()))
            zoom = self.view.zoomFactor() or 1.0
            return round(local.x() / zoom), round(local.y() / zoom)
        except (AttributeError, ZeroDivisionError):
            return 0, 0


class GeometryWatcher(QObject):
    """webview が画面上のどこにあるかを、そのツールへ知らせ続ける(webview_host.md §3)。

    ページ(Chromium)からは自分の位置が分からない。webview に固有のウィンドウハンドルは無く、
    `window.screenX` はページではなく**窓**の左上を返すため、左ペインの幅が変わって webview が
    ずれても気づけない。本体はレイアウトを持っているので、ここで教える。

    **イベントではなく定期的に測る。** 位置は自分が動かなくても変わる(祖先の並びが変わった・
    別の窓へ移した・別の画素密度の画面へ移した)ので、どのウィジェットにどのイベントが来るかに
    頼らない。変わったときだけ送るので、動かしていない間は何も流れない。
    """

    INTERVAL_MS = 100

    def __init__(self, view: QWebEngineView, pid: str, on_change) -> None:
        super().__init__(view)
        self.view, self.pid, self.on_change = view, pid, on_change
        self.last = None
        timer = QTimer(self)
        timer.timeout.connect(self._check)
        timer.start(self.INTERVAL_MS)

    def _measure(self):
        """(窓のハンドル, 左, 上, 幅, 高さ)。左上は窓のクライアント領域が原点で、単位は実ピクセル。

        表示スケール(S/M/L)は webview のズーム倍率なのでここには掛からない。ページの中の座標は
        ページ側の `devicePixelRatio`(ズームを含む)で実ピクセルにするため、二重に掛けない。
        """
        view = self.view
        if not view.isVisible():
            return None
        window = view.window()
        if window is None or window is view:         # 付け替えの途中(親から外れている)
            return None
        dpr = window.devicePixelRatioF() or 1.0
        top_left = view.mapTo(window, QPoint(0, 0))
        return (int(window.winId()), round(top_left.x() * dpr), round(top_left.y() * dpr),
                round(view.width() * dpr), round(view.height() * dpr))

    def _check(self) -> None:
        now = self._measure()
        if now is None or now == self.last:
            return
        self.last = now
        self.on_change(self.pid, now[0], (now[1], now[2]), (now[3], now[4]))


class WebviewCache:
    """ツールごとの webview を1つだけ保持し、右ペインとポップアウトの間で付け替える。

    出していない画面は持っておかず、その場で破棄する(12_ui_right_pane/webview_memory.md §1)。
    画面は出していなくても中身が動き続け、そのぶん描画プロセスのメモリを使うため。
    """

    def __init__(self, model: AppModel) -> None:
        self.model = model
        self.views: dict[str, tuple[str, QWebEngineView]] = {}
        self.ready: set[str] = set()                 # 読み込みが終わって、出してよい画面(webview_host.md §1)

    def get(self, pid: str, url: str, zoom: float | None = None) -> QWebEngineView:
        cached = self.views.get(pid)
        if cached and cached[0] != url:
            self.drop(pid)
            cached = None
        if cached is None:
            v = QWebEngineView()
            v.setPage(ToolPage(url, v))
            v.setContextMenuPolicy(Qt.NoContextMenu)      # ブラウザ的UIは持たせない
            FileDrop(v, pid, self.model.files_dropped)    # ファイルのドロップは本体で受ける(webview_host.md §2)
            GeometryWatcher(v, pid, self.model.ui_geometry)  # 画面上の位置は本体だけが知っている(webview_host.md §3)
            v.loadFinished.connect(lambda _ok, p=pid, w=v: self._loaded(p, w))
            # 読み込みが終わらなくても、いつまでも待たせない
            QTimer.singleShot(LOAD_WAIT_MS, lambda p=pid, w=v: self._loaded(p, w))
            v.load(QUrl(url))
            self.views[pid] = (url, v)
        v = self.views[pid][1]
        # ページが描かれるまでの下地を本体の地色にする(既定は白で、出した瞬間に白く光る。webview_host.md §1)。
        # テーマを変えたときのために毎回入れ直す
        bg = self.model.tokens.qcolor("bg")
        v.page().setBackgroundColor(bg)
        # 付け替えた直後の1〜2コマは Qt 側の地が見えるので、こちらも同じ色で塗っておく
        pal = v.palette()
        pal.setColor(v.backgroundRole(), bg)
        v.setPalette(pal)
        v.setAutoFillBackground(True)
        # 表示スケールをページにも掛ける。ポップアウトは本体と別のスケールを選べる(10_ui_layout.md §7.3)
        v.setZoomFactor(self.model.tokens.k if zoom is None else zoom)
        return v

    def _loaded(self, pid: str, view) -> None:
        """作り直したあとに、前の画面の合図で出してしまわないよう、同じ画面かを確かめる。"""
        cached = self.views.get(pid)
        if cached is None or cached[1] is not view or pid in self.ready:
            return
        self.ready.add(pid)
        self.model.changed.emit()                    # 画面を出すために組み直す

    def is_ready(self, pid: str) -> bool:
        return pid in self.ready

    def render_pids(self) -> dict[str, int]:
        """{プラグインID: そのツールのページを描いているプロセスのID}(統計の集計に使う。
        core/09_statistics.md §7)。まだ描画プロセスが無いものは含めない。"""
        out = {}
        for plugin_id, (_url, v) in self.views.items():
            pid = v.page().renderProcessPid()
            if pid > 0:
                out[plugin_id] = int(pid)
        return out

    def detach_within(self, container: QWidget) -> None:
        for _url, v in self.views.values():
            if container.isAncestorOf(v):
                v.setParent(None)

    def drop(self, pid: str) -> None:
        self.ready.discard(pid)
        cached = self.views.pop(pid, None)
        if cached:
            cached[1].setParent(None)
            cached[1].deleteLater()

    def shown(self) -> set[str]:
        """いま画面を出しているツール(選択中とポップアウト中)。"""
        m = self.model
        return set(m.popped) | ({m.selected} if m.selected != "core" else set())

    def prune(self) -> None:
        """稼働中でなくなったツールの webview を破棄する(停止したら作り直す)。
        出していない画面も、その場で破棄する(webview_memory.md §1)。"""
        shown = self.shown()
        for pid in list(self.views):
            p = self.model.plugin(pid)
            if p is None or not self.model.webview_visible(p) or p["ui_url"] != self.views[pid][0]:
                self.drop(pid)
            elif pid in self.model.paused:      # 操作が無いので止めている画面(webview_memory.md §2)
                self.drop(pid)
            elif pid not in shown:              # 出していない画面は持っておかない(webview_memory.md §1)
                self.drop(pid)


def resume(model: AppModel, pid: str) -> None:
    """止めていた画面を再開する。操作を数えている側も入れ直すため、ウィンドウ側へ頼む。"""
    for w in QApplication.topLevelWidgets():
        if hasattr(w, "resume") and hasattr(w, "popouts"):
            w.resume(pid)
            return
    model.set_paused(pid, False)


def placeholder(model: AppModel, *parts: QWidget) -> QFrame:
    f = QFrame()
    f.setProperty("role", "placeholder")
    f.setMinimumHeight(model.tokens.px(320))
    box = QVBoxLayout(f)
    box.setAlignment(Qt.AlignCenter)
    box.setSpacing(model.tokens.d("gap"))
    for w in parts:
        box.addWidget(w, 0, Qt.AlignHCenter)
    return f


def state_head(model: AppModel, pid: str, p: dict) -> list[QWidget]:
    ds = model.display_state(p)
    row = QWidget()
    h = QHBoxLayout(row)
    h.setContentsMargins(0, 0, 0, 0)
    h.setSpacing(model.tokens.d("gap"))
    h.addWidget(Indicator(model, ds))
    h.addWidget(label(model.name(pid), "head"))
    return [row, label(model.tr(f"ui.state_{ds}"), "muted")]


def tool_body(model: AppModel, cache: WebviewCache, pid: str, in_popout: bool,
              zoom: float | None = None) -> QWidget:
    p = model.plugin(pid)
    if p["manifest"].ui_mode != "webview":
        return placeholder(model, *state_head(model, pid, p))
    if pid in model.popped and not in_popout:
        return placeholder(model, label(model.tr("ui.popped_out"), "head"),
                           button(model.tr("ui.popout_restore"), None, lambda: model.set_popped(pid, False)))
    if pid in model.paused:
        return placeholder(model, label(model.tr("ui.display_paused"), "head"),
                           label(model.tr("ui.display_paused_note"), "small"),
                           button(model.tr("ui.display_resume"), "primary", lambda: resume(model, pid)))
    if p["state"] == "error":
        parts = [*state_head(model, pid, p), label(model.tr("ui.ui_unavailable"))]
        if p["error"]:
            text = model.tr(p["error"])
            hint = model.i18n.hint(p["error"])
            detail = label("\n".join(x for x in (text, hint, p["error_detail"]) if x), "small", wrap=True)
            detail.setAlignment(Qt.AlignCenter)
            detail.setMaximumWidth(model.tokens.px(700))
            parts.append(detail)
        return placeholder(model, *parts)
    if p["state"] == "idle":
        return placeholder(model, *state_head(model, pid, p))
    if not model.webview_visible(p):          # 起動中: ui_ready までは真っ白なページを見せない
        return placeholder(model, label(model.tr("ui.ui_loading")),
                           label(model.tr(p["phase"] or Msg.of("plugin.starting")), "small"))
    view = cache.get(pid, p["ui_url"], zoom)  # ここで読み込みを始める(まだ出さない)
    if not cache.is_ready(pid):               # 描き終わるまでは本体側の表示のままにする(webview_host.md §1)
        return placeholder(model, label(model.tr("ui.ui_loading")),
                           label(model.tr(p["phase"] or Msg.of("plugin.starting")), "small"))
    return view


class RightPane(QWidget):
    def __init__(self, model: AppModel, cache: WebviewCache) -> None:
        super().__init__()
        self.model, self.cache = model, cache
        self.setObjectName("RightPane")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.box = QVBoxLayout(self)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(0)
        self.core_panel: CorePanel | None = None
        self._key = None
        model.changed.connect(self.rebuild)
        self.rebuild()

    def rebuild(self) -> None:
        m, t = self.model, self.model.tokens
        self.setFixedWidth(t.d("right_width"))
        self.cache.prune()
        if m.selected == "core":
            if self.core_panel is None:
                self._clear()
                self.core_panel = CorePanel(m, self.cache, self)
                self.box.addWidget(self.core_panel)
            else:
                self.core_panel.rebuild()
            return
        p = m.plugin(m.selected)
        if p is None:
            return
        key = (m.selected, p["state"], m.display_state(p), p["ui_url"], m.selected in m.popped, m.i18n.current,
               t.preset, t.theme, m.tr(p["error"]) if p["error"] else "", m.tr(p["phase"]) if p["phase"] else "",
               m.show_all, m.move_range(m.selected), m.selected in m.paused,
               self.cache.is_ready(m.selected))
        if key == self._key:
            return
        self._clear()
        self._key = key
        self.box.addWidget(self._opbar(m.selected, p))
        body = tool_body(m, self.cache, m.selected, False)
        if isinstance(body, QWebEngineView):
            # ページは自分でスクロールする。外側に余白もスクロール領域も付けないことで、
            # ページ上部のビュー切り替えが本体機能パネルのタブと同じ位置に来る(plugin/09_webview_ui/views.md §2.1)
            self.box.addWidget(body, 1)
            # 操作エリアの下(= webview の場所)を、描き始めるまで地色で覆う(webview_host.md §1)
            cover_swap(self, t.d("row_height") + t.d("gap") * 2)
            return
        area = QScrollArea()
        setup_scroll(area)
        inner = QWidget()
        v = QVBoxLayout(inner)
        v.setContentsMargins(t.d("side"), t.d("pad"), t.d("side") - t.px(12), t.d("pad"))
        v.addWidget(body, 1)
        v.addStretch(1)
        area.setWidget(inner)
        self.box.addWidget(area, 1)

    def _clear(self) -> None:
        self.cache.detach_within(self)
        clear_layout(self.box)
        self.core_panel = None
        self._key = None

    def _opbar(self, pid: str, p: dict) -> QWidget:
        """[ツール名] [▲][▼] [起動/停止] [ポップアウト](スクロールしても常に見える)。
        自動起動・一覧に表示はここには置かない。ツール自身の設定画面と本体機能パネルのプラグインタブで操作する
        (12_ui_right_pane/README.md §1)。"""
        m, t = self.model, self.model.tokens
        wrap, h = opbar(m.tokens)
        h.addWidget(ElidedLabel(m.name(pid), "head"), 1)
        # 並べ替えの ▲▼ は「すべて表示」中だけ出す(§1.2)。通常表示では隠れている行があり、
        # 押しても行が動いたように見えないため
        if m.show_all:
            can_up, can_down = m.move_range(pid)
            moves = QWidget()
            mh = QHBoxLayout(moves)
            mh.setContentsMargins(0, 0, 0, 0)
            mh.setSpacing(t.d("gap"))
            for text, delta, enabled, key in (("▲", -1, can_up, "ui.move_up"), ("▼", 1, can_down, "ui.move_down")):
                b = button(text, "compact", lambda d=delta: m.move(pid, d))
                b.setEnabled(enabled)
                b.setAccessibleName(m.tr(key, name=m.name(pid)))
                b.setToolTip(b.accessibleName())
                mh.addWidget(b)
            h.addWidget(moves)
        on = p["state"] in ("starting", "running")
        toggle = button(m.tr("ui.action_stop" if on else "ui.action_start"), None if on else "primary",
                        lambda: m.toggle(pid))
        set_min_text_width(toggle, m.tr("ui.action_start"), m.tr("ui.action_stop"))
        h.addWidget(toggle)
        pop = button(m.tr("ui.popout"), None, lambda: m.set_popped(pid, True))
        pop.setEnabled(p["manifest"].ui_mode == "webview" and p["state"] in ("starting", "running")
                       and pid not in m.popped)
        h.addWidget(pop)
        return wrap


class PopoutWindow(QMainWindow):
    """webview 部分だけを別ウィンドウへ付け替える。操作エリアは元のウィンドウに残す。
    本体と同じ独自のタイトルバーを持つが、本体より高くしてツール名を大きく出す(10_ui_layout.md §7.3)。

    幅は本体と同じ考え方で固定し、表示スケール(S/M/L)でのみ変わる。スケールはこのウィンドウだけのもので、
    本体の設定も `state.json` も書き換えない(閉じると既定へ戻る)。
    """

    RATIOS = {"ratio_square": 1.0, "ratio_tall": 1.25}      # 縦横比のボタン(縦幅 = 幅 × 比)

    def __init__(self, model: AppModel, cache: WebviewCache, pid: str) -> None:
        from .titlebar import FramelessHelper, TitleBar
        from .tokens import SCALES, preset_width
        from .window import FRAMELESS, FrameOverlay
        super().__init__(None, FRAMELESS)
        self.model, self.cache, self.pid = model, cache, pid
        self.closing_by_model = False
        self.maximized = False                              # 幅が固定なので最大化は持たない(§7.3)
        self.preset = model.preset                          # このウィンドウだけの表示スケール(保存しない)
        self._key = None
        self._scales, self._preset_width = SCALES, preset_width
        self.setWindowTitle(model.name(pid))
        frame = QWidget()
        frame.setObjectName("Root")
        v = QVBoxLayout(frame)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        self.title_bar = TitleBar(model, self, model.name(pid), [
            ("ratio_square", model.tr("ui.window_ratio_square"), lambda: self.set_ratio("ratio_square")),
            ("ratio_tall", model.tr("ui.window_ratio_tall"), lambda: self.set_ratio("ratio_tall")),
            ("minimize", model.tr("ui.window_minimize"), self.showMinimized),
            ("close", model.tr("ui.popout_restore"), self.close),
        ], left=self._scale_picker(), bar="popout")
        self.title_bar.buttons["close"].kind = "back"       # 閉じる = 本体の右ペインへ戻す
        v.addWidget(self.title_bar)
        self.body = QVBoxLayout()
        self.body.setContentsMargins(0, 0, 0, 0)
        v.addLayout(self.body, 1)
        self.setCentralWidget(frame)
        FrameOverlay(frame, model)
        FramelessHelper(self, Qt.TopEdge | Qt.BottomEdge, model.tokens.d("resize_grip"))
        from .window import IdleWatcher
        self.idle = IdleWatcher(self)          # 操作が無ければこの窓の画面も止める(webview_memory.md §2)
        g = model.state.tool(pid).get("popout_geometry")
        if isinstance(g, dict) and all(k in g for k in ("x", "y", "height")):
            self.setGeometry(g["x"], g["y"], self.fixed_width(), g["height"])
        else:
            self.resize(self.fixed_width(), model.tokens.px(640))
        self.apply_width()
        # 画面の部品の寸法(QSS)は本体の表示スケールに従う。このウィンドウの S/M/L は
        # ウィンドウの幅とページの拡大率だけを決める
        model.style_changed.connect(self._on_style)
        self.refresh()

    # ------------------------------------------------------------------
    def fixed_width(self) -> int:
        """このウィンドウの幅。本体の右ペインと同じ比率(ウィンドウ全体幅の 3/4)で表示スケールから決める。"""
        return int(self._preset_width(self.preset) * 3 / 4)

    def apply_width(self) -> None:
        self.setFixedWidth(self.fixed_width())
        self.setMinimumHeight(self.model.tokens.px(320))
        self.setMaximumHeight(16777215)

    def _on_style(self) -> None:
        self.title_bar.setFixedHeight(self.model.tokens.d("title_bar_popout"))
        self._key = None
        self.refresh()

    def _scale_picker(self) -> QWidget:
        """タイトルバー左端の表示スケール(S/M/L)。"""
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)
        self.scale_buttons = {}
        for name in ("S", "M", "L"):
            b = button(name, "titleSeg", lambda n=name: self.set_preset(n))
            b.setFocusPolicy(Qt.NoFocus)
            self.scale_buttons[name] = b
            h.addWidget(b)
        return w

    def set_preset(self, preset: str) -> None:
        if preset == self.preset:
            return
        self.preset = preset
        self.apply_width()
        self._key = None                                    # ズームを掛け直すため組み直す
        self.refresh()

    def set_ratio(self, kind: str) -> None:
        """幅に対する縦横比でウィンドウの高さを決める。画面の作業領域には収める。"""
        from PySide6.QtWidgets import QApplication
        screen = (self.screen() or QApplication.primaryScreen()).availableGeometry()
        h = min(int(self.width() * self.RATIOS[kind] + 0.5), screen.height())
        y = min(max(self.y(), screen.y()), screen.y() + max(0, screen.height() - h))
        self.setGeometry(self.x(), y, self.width(), h)

    def refresh(self) -> None:
        p = self.model.plugin(self.pid)
        if p is None:
            return
        key = (p["state"], p["ui_url"], self.preset, self.model.i18n.current,
               self.pid in self.model.paused, self.cache.is_ready(self.pid))
        if key == self._key:
            return
        self._key = key
        self.setWindowTitle(self.model.name(self.pid))
        self.title_bar.set_title(self.model.name(self.pid))
        for kind, key_ in (("ratio_square", "ui.window_ratio_square"), ("ratio_tall", "ui.window_ratio_tall"),
                           ("minimize", "ui.window_minimize"), ("close", "ui.popout_restore")):
            self.title_bar.buttons[kind].setToolTip(self.model.tr(key_))
            self.title_bar.buttons[kind].setAccessibleName(self.model.tr(key_))
        for name, b in self.scale_buttons.items():
            b.setToolTip(self.model.tr("ui.window_scale", preset=name))
            b.setAccessibleName(b.toolTip())
            b.setProperty("active", name == self.preset)
            repolish(b)
        while self.body.count():
            old = self.body.takeAt(0).widget()
            if isinstance(old, QWebEngineView):
                old.setParent(None)                  # webview はキャッシュが持つ。破棄しない
            elif old is not None:
                self.cache.detach_within(old)
                old.deleteLater()
        body = tool_body(self.model, self.cache, self.pid, True, self._scales[self.preset])
        self.body.addWidget(body, 1)
        if isinstance(body, QWebEngineView):
            cover_swap(self.centralWidget(), self.model.tokens.d("title_bar_popout"))

    def closeEvent(self, e) -> None:  # noqa: N802
        g = self.geometry()
        self.model.state.tool(self.pid)["popout_geometry"] = {"x": g.x(), "y": g.y(), "height": g.height()}
        self.model.state.changed()
        if not self.closing_by_model:
            self.model.set_popped(self.pid, False)
        super().closeEvent(e)
