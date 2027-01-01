"""デザイントークン(doc_v2/core/14_design_tokens.md)。

色・寸法はここからのみ参照する。寸法は M(1.0x)基準値にスケール係数を掛けて算出し、
プリセットごとの個別定義は持たない。1つの定義から QSS と CSS の2形式を生成する。
フォントファミリは指定しない(OS の UI 既定フォントに従う。15_localization.md §12)。
"""

from __future__ import annotations

import math

from PySide6.QtGui import QColor

SCALES = {"S": 0.75, "M": 1.0, "L": 1.25}

COLORS = {
    "light": {
        "bg": "#F4F5F7", "surface": "#FFFFFF", "surface_alt": "#EDEFF2", "surface_hover": "#E4E7EB",
        "border": "#D7DBE0", "text": "#1F2328", "text_muted": "#5C636A", "text_disabled": "#9AA0A6",
        "accent": "#3B6EA5", "accent_text": "#FFFFFF",
        "status_idle": "#9AA0A6", "status_ok": "#2E9E5B", "status_warn": "#C98A00", "status_error": "#D13438",
        "notify_live": "#C2378A", "notify_badge": "#1590B8",
        "sidebar": "#E8EBEF", "sidebar_hover": "#DCE0E5", "sidebar_selected": "#FFFFFF",
    },
    "dark": {
        "bg": "#1E2126", "surface": "#272B31", "surface_alt": "#2F343B", "surface_hover": "#353B43",
        "border": "#3A4047", "text": "#E6E8EA", "text_muted": "#9BA2AA", "text_disabled": "#666C73",
        "accent": "#5A9BD8", "accent_text": "#12161A",
        "status_idle": "#868C93", "status_ok": "#3DD68C", "status_warn": "#E8B931", "status_error": "#FF6B6E",
        "notify_live": "#FF7EC7", "notify_badge": "#52C7EA",
        "sidebar": "#17191D", "sidebar_hover": "#2E333A", "sidebar_selected": "#272B31",
    },
}
SIDEBAR_COLORS = ("sidebar", "sidebar_hover", "sidebar_selected")   # 本体の左ペイン専用。webview の tokens.css には出さない

DIMENSIONS = {
    # 文字は VR のオーバーレイ越しに読まれる前提で一段大きく取る(14_design_tokens.md §3.1)。
    # font_micro は「切り詰めると意味が失われる文字列」専用の例外で、既定では使わない。
    "font_micro": 13, "font_small": 16, "font_base": 18, "font_head": 22,
    "row_height": 44, "row_height_wide": 66, "row_inset": 3, "hit_min": 36, "gap": 8, "pad": 12, "side": 20,
    "indicator": 14, "border_width": 1, "radius": 4, "radius_card": 10, "focus_ring": 2, "select_bar": 5,
    "title_bar": 40, "title_bar_popout": 52, "title_button": 46, "resize_grip": 6,
    "summary_gap": 16, "media_icon": 16, "media_button": 28,
    "window_width": 1200, "left_width": 300, "right_width": 900,
}

MONO_FONT = '"Consolas", "BIZ UDGothic", monospace'


def preset_width(preset: str) -> int:
    return int(math.floor(DIMENSIONS["window_width"] * SCALES[preset] + 0.5))


class Tokens:
    def __init__(self, preset: str = "M", theme: str = "dark") -> None:
        self.preset = preset
        self.theme = theme

    @property
    def k(self) -> float:
        return SCALES[self.preset]

    def px(self, base: float) -> int:
        # 仕様は四捨五入(0.5は切り上げ)。組み込みの round() は偶数丸めなので使わない
        return max(1, int(math.floor(base * self.k + 0.5)))

    def d(self, name: str) -> int:
        return self.px(DIMENSIONS[name])

    def summary_inset(self) -> int:
        """タイトルバーの集計の左の余白(11_ui_left_pane/README.md §1.1)。

        固定値ではなく、**左ペインの行の状態インジケータと左端がそろう位置**を算出する。
        行の印の左位置は 一覧の左余白(`radius`)+ 選択の縦線(`select_bar`)+ 行の内側余白(`gap`)。
        どのプリセットでも端数の丸めごと一致する。
        """
        return self.d("radius") + self.d("select_bar") + self.d("gap")

    def c(self, name: str) -> str:
        return COLORS[self.theme][name]

    def qcolor(self, name: str) -> QColor:
        return QColor(self.c(name))

    def css(self) -> str:
        """webview 向けの tokens.css(プラグインはこれをコピーして使う)。"""
        lines = [f"  --{k.replace('_', '-')}: {v};" for k, v in COLORS[self.theme].items() if k not in SIDEBAR_COLORS]
        lines += [f"  --{k.replace('_', '-')}: {self.d(k)}px;" for k in DIMENSIONS]
        return ":root {\n" + "\n".join(lines) + "\n}\n"

    def qss(self) -> str:
        c, d, px = self.c, self.d, self.px
        return f"""
* {{ font-size: {d('font_base')}px; color: {c('text')}; }}
#Root, #RightPane, #RightPane QScrollArea, #RightPane QScrollArea > QWidget > QWidget, #CorePanel {{ background: {c('bg')}; }}
QToolTip {{ background: {c('surface')}; color: {c('text')}; border: {d('border_width')}px solid {c('border')}; padding: {px(6)}px; }}
QMessageBox, QDialog {{ background: {c('surface')}; }}

/* 左ペインは右ペインと別の地色で区切り、境界線は引かない(右上部の帯と色が並んで線が浮くのを避ける) */
#LeftPane, #LeftPane QScrollArea, #LeftPane QScrollArea > QWidget > QWidget {{ background: {c('sidebar')}; }}
#LeftPane {{ border: none; }}
QFrame[role="leftHead"] {{ background: transparent; border: none; }}
QScrollArea {{ border: none; }}
/* 枠の幅は状態によらず同じにして、選択・フォーカスで中身の位置が動かないようにする。
   選択の縦線は左ペインの左端いっぱいに置く長方形にするため、左側の角は丸めない(11_ui_left_pane/list.md §2) */
ToolRow {{ border-top-right-radius: {d('radius')}px; border-bottom-right-radius: {d('radius')}px;
  background: transparent; margin: {d('row_inset')}px 0;
  border: {d('focus_ring')}px solid transparent; border-left: {d('select_bar')}px solid transparent; }}
ToolRow[hot="true"] {{ background: {c('sidebar_hover')}; }}
ToolRow[selected="true"] {{ background: {c('sidebar_selected')}; border-left-color: {c('accent')}; }}
ToolRow[pinned="true"] {{ background: {c('sidebar')}; }}
ToolRow[pinned="true"][hot="true"] {{ background: {c('sidebar_hover')}; }}
ToolRow[pinned="true"][selected="true"] {{ background: {c('sidebar_selected')}; }}
ToolRow[kbfocus="true"] {{ border-color: {c('accent')}; }}
QFrame[role="pinRule"] {{ background: {c('border')}; border: none; }}
QFrame[role="pinned"] {{ background: {c('sidebar')}; border: none; }}
QLabel[role="rowTitle"] {{ font-weight: 700; }}
QLabel[role="rowMsg"], QLabel[role="small"] {{ font-size: {d('font_small')}px; color: {c('text_muted')}; }}
QLabel[tone="error"] {{ color: {c('status_error')}; }}
QLabel[tone="warn"], QLabel[tone="success"] {{ color: {c('text')}; }}
QLabel[tone="info"] {{ color: {c('accent')}; }}
QLabel[tone="live"] {{ color: {c('notify_live')}; }}
QLabel[tone="badge"] {{ color: {c('notify_badge')}; }}
QLabel[role="badge"] {{ font-size: {d('font_micro')}px; color: {c('text_muted')}; border: {d('border_width')}px solid {c('border')};
  border-radius: {px(11)}px; padding: 0 {px(6)}px; background: {c('surface')}; }}
QLabel[role="badge"][tone="badge"] {{ color: {c('notify_badge')}; border-color: {c('notify_badge')}; }}
QLabel[role="badge"][tone="warn"] {{ color: {c('text')}; border-color: {c('status_warn')}; }}

QLabel[role="head"] {{ font-size: {d('font_head')}px; font-weight: 700; }}
QLabel[role="muted"] {{ color: {c('text_muted')}; }}
QLabel[role="mono"] {{ font-family: {MONO_FONT}; font-size: {d('font_small')}px; }}
QLabel[role="mono"][tone="muted"] {{ color: {c('text_muted')}; }}
/* font_micro は例外(14_design_tokens.md §3.1.1)。幅が決まっていて切り詰められない文字列だけに使う */
QLabel[role="micro"] {{ font-size: {d('font_micro')}px; color: {c('text_muted')}; }}
QLabel[role="micro"][tone="mono"] {{ font-family: {MONO_FONT}; }}
QLabel[tone="disabled"] {{ color: {c('text_disabled')}; }}
QPushButton {{ min-height: {d('hit_min')}px; min-width: {d('hit_min')}px; padding: 0 {px(14)}px;
  border: {d('border_width')}px solid {c('border')}; border-radius: {d('radius')}px; background: {c('surface')}; }}
QPushButton:hover {{ background: {c('surface_hover')}; }}
QPushButton:focus {{ border: {d('focus_ring')}px solid {c('accent')}; }}
QPushButton:disabled {{ color: {c('text_disabled')}; background: transparent; }}
QPushButton[variant="primary"] {{ background: {c('accent')}; color: {c('accent_text')}; border-color: {c('accent')}; font-weight: 700; }}
QPushButton[variant="danger"] {{ color: {c('status_error')}; }}
QPushButton[variant="small"], QPushButton[variant="danger"] {{ font-size: {d('font_small')}px; }}
QPushButton[variant="mini"] {{ font-size: {d('font_small')}px; min-height: {px(30)}px; padding: 0 {px(10)}px; }}
/* 「すべて表示」: 枠も塗りも持たず、すべて表示中だけ塗る(11_ui_left_pane/list.md §4.2)。
   枠の幅はフォーカスリング分を常に確保し、状態で中身の位置が動かないようにする */
QPushButton#ShowAll {{ min-width: {d('left_width') * 2 // 3}px; max-width: {d('left_width') * 2 // 3}px;
  border: {d('focus_ring')}px solid transparent; background: transparent; color: {c('text_muted')}; }}
QPushButton#ShowAll:hover {{ background: {c('sidebar_hover')}; color: {c('text')}; }}
QPushButton#ShowAll[active="true"] {{ background: {c('sidebar_selected')}; color: {c('text')}; }}
QPushButton#ShowAll:focus {{ border-color: {c('accent')}; }}
QPushButton#ShowAll:disabled {{ background: transparent; color: {c('text_disabled')}; }}
QPushButton[variant="compact"] {{ padding: 0; min-width: {px(44)}px; max-width: {px(44)}px; }}
QPushButton[variant="seg"] {{ border-radius: 0; margin: 0; }}
QPushButton[variant="seg"]:checked {{ background: {c('accent')}; color: {c('accent_text')}; border-color: {c('accent')}; font-weight: 700; }}
QProgressBar {{ min-height: {px(8)}px; max-height: {px(8)}px; border: none; border-radius: {px(4)}px; background: {c('border')}; }}
QProgressBar::chunk {{ border-radius: {px(4)}px; background: {c('accent')}; }}
QCheckBox {{ min-height: {d('hit_min')}px; spacing: {px(6)}px; }}
QCheckBox::indicator {{ width: {px(20)}px; height: {px(20)}px; }}
QComboBox {{ min-height: {d('hit_min')}px; padding: 0 {px(8)}px; border: {d('border_width')}px solid {c('border')};
  border-radius: {d('radius')}px; background: {c('surface')}; }}
QComboBox QAbstractItemView {{ background: {c('surface')}; selection-background-color: {c('accent')}; selection-color: {c('accent_text')}; }}

/* 操作エリア・本体機能パネルのタイトル行: 左右に余白を空けた角丸のカード。全幅の帯にはしない
   (12_ui_right_pane/README.md §1)。中身の左右は gap で、外の pad と合わせて下のタブ・本文と同じ side になる */
QFrame[role="opbar"] {{ background: {c('surface')}; border: none; border-radius: {d('radius_card')}px; }}
QFrame[role="card"] {{ background: {c('surface')}; border: {d('border_width')}px solid {c('border')}; border-radius: {d('radius')}px; }}
QFrame[role="placeholder"] {{ background: transparent; border: {d('border_width')}px dashed {c('border')}; border-radius: {d('radius')}px; }}
QFrame[role="port"] {{ background: {c('surface_alt')}; border: none; border-radius: {d('radius')}px; }}
QFrame[role="divider"] {{ background: {c('border')}; border: none; max-height: {d('border_width')}px; min-height: {d('border_width')}px; }}
QFrame[role="headRule"] {{ background: {c('text_disabled')}; border: none; max-height: {px(2)}px; min-height: {px(2)}px; }}
QFrame[role="chip"] {{ background: {c('surface')}; border: {d('border_width')}px solid {c('border')}; border-radius: {px(13)}px; }}

QTableWidget {{ background: {c('surface')}; alternate-background-color: {c('surface_alt')}; border: {d('border_width')}px solid {c('border')};
  border-radius: {d('radius')}px; gridline-color: {c('border')}; font-size: {d('font_small')}px; }}
QTableWidget::item {{ padding: 0 {px(8)}px; }}
QHeaderView::section {{ background: {c('surface_alt')}; color: {c('text_muted')}; border: none;
  border-bottom: {d('border_width')}px solid {c('border')}; padding: 0 {px(8)}px; min-height: {d('hit_min')}px; font-size: {d('font_small')}px; }}
QTableCornerButton::section {{ background: {c('surface_alt')}; border: none; }}

QLabel[role="count"] {{ font-family: {MONO_FONT}; font-size: {d('font_small')}px; }}

/* 独自のタイトルバー(10_ui_layout.md §7)。地色は右ペインと同じ `bg`。ホバーだけは `sidebar_hover` のまま */
#TitleBar {{ background: {c('bg')}; }}
QLabel[role="windowTitle"] {{ font-size: {d('font_small')}px; color: {c('text_muted')}; }}
QPushButton[variant="caption"] {{ border: none; border-radius: 0; background: transparent; color: {c('text_muted')};
  min-width: {d('title_button')}px; max-width: {d('title_button')}px; min-height: {d('title_bar')}px; padding: 0; }}
QPushButton[variant="caption"]:hover {{ background: {c('sidebar_hover')}; color: {c('text')}; }}
QPushButton[variant="captionClose"] {{ border: none; border-radius: 0; background: transparent; color: {c('text_muted')};
  min-width: {d('title_button')}px; max-width: {d('title_button')}px; min-height: {d('title_bar')}px; padding: 0; }}
QPushButton[variant="captionClose"]:hover {{ background: {c('status_error')}; color: {c('bg')}; }}
/* ポップアウトのタイトルバーは本体より高く、ツール名も大きく出す(10_ui_layout.md §7.3) */
QPushButton[variant="caption"][bar="popout"], QPushButton[variant="captionClose"][bar="popout"] {{
  min-height: {d('title_bar_popout')}px; }}
QLabel[role="popoutTitle"] {{ font-size: {d('font_head')}px; color: {c('text')}; }}
/* ポップアウトのタイトルバー左端の表示スケール(S/M/L)。枠も塗りも持たず、選んだものだけ accent で示す */
QPushButton[variant="titleSeg"] {{ border: none; border-radius: 0; background: transparent; color: {c('text_muted')};
  min-width: {px(32)}px; max-width: {px(32)}px; min-height: {d('title_bar_popout')}px; padding: 0;
  font-size: {d('font_small')}px; }}
QPushButton[variant="titleSeg"]:hover {{ background: {c('sidebar_hover')}; color: {c('text')}; }}
QPushButton[variant="titleSeg"][active="true"] {{ color: {c('accent')}; font-weight: 700; }}
#WindowFrame {{ border: {d('border_width')}px solid {c('border')}; }}
/* webview を付け替えた直後を覆う面(12_ui_right_pane/webview_host.md §1) */
#WebviewCover {{ background: {c('bg')}; }}

QScrollBar:vertical {{ width: {px(12)}px; background: transparent; margin: 0; }}
QScrollBar::handle:vertical {{ background: {c('border')}; border-radius: {px(4)}px; min-height: {px(28)}px; margin: {px(2)}px; }}
/* つまみを消しても幅は確保したままなので、内容の幅は動かない(10_ui_layout.md §3) */
QScrollBar[empty="true"]::handle:vertical, QScrollBar[away="true"]::handle:vertical {{ background: transparent; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
"""
