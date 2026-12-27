"""画像の中の QR コードを読む(doc_v2/standard_plugins/image_share/behaviour_edit.md §2)。

読むのは元の写真(編集を入れる前)の全体で、見つかった QR コードを上から下、同じ高さなら左から右の順に返す。
読み取りは zxing-cpp に任せる。入っていないときは Unavailable を投げる。
"""

from __future__ import annotations

from urllib.parse import urlsplit

from PIL import Image

MAX_CODES = 20                           # 1枚から返す数の上限
MAX_TEXT = 4096                          # 1つの QR コードの文字数の上限(QR コードの最大はおよそ 4,300 文字)
UPSCALE_BELOW = 1600                     # 見つからなかったとき、長辺がこれより小さい画像は2倍にして読み直す


class Unavailable(Exception):
    """QR コードを読む部品(zxing-cpp)が入っていない。"""


def _reader():
    try:
        import zxingcpp
    except ImportError as e:
        raise Unavailable(str(e)) from e
    fmt = getattr(getattr(zxingcpp, "BarcodeFormat", None), "QRCode", None)

    def read(im: Image.Image) -> list:
        if fmt is None:
            return list(zxingcpp.read_barcodes(im))
        return list(zxingcpp.read_barcodes(im, formats=fmt))
    return read


def is_url(text: str) -> bool:
    """ブラウザで開いてよい URL か(http / https で、空白・制御文字を含まない)。"""
    text = text.strip()
    if not text or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in text):
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


def _box(result) -> tuple[float, float, float]:
    """(中心の x, 中心の y, 高さ)。位置が取れないときは (0, 0, 0)。"""
    pos = getattr(result, "position", None)
    try:
        pts = [pos.top_left, pos.top_right, pos.bottom_right, pos.bottom_left]
        xs, ys = [float(p.x) for p in pts], [float(p.y) for p in pts]
    except (AttributeError, TypeError, ValueError):
        return 0.0, 0.0, 0.0
    return sum(xs) / 4, sum(ys) / 4, max(ys) - min(ys)


def _order(found: list[tuple[str, float, float, float]]) -> list[str]:
    """上から下、同じ段(中心の高さの差が QR コードの高さの半分まで)は左から右に並べる。"""
    rows: list[list[tuple[str, float, float, float]]] = []
    for item in sorted(found, key=lambda f: (f[2], f[1])):
        if rows and abs(item[2] - rows[-1][0][2]) <= max(rows[-1][0][3], item[3]) / 2:
            rows[-1].append(item)
        else:
            rows.append([item])
    return [text for row in rows for text, *_ in sorted(row, key=lambda f: f[1])]


def scan(im: Image.Image, read=None) -> list[dict]:
    """画像の中の QR コード。[{"text": 中身, "url": ブラウザで開ける URL か}, ...]。同じ中身は1つにまとめる。"""
    read = read or _reader()
    results, scale = read(im), 1.0
    if not results and max(im.size) < UPSCALE_BELOW:
        scale = 2.0
        results = read(im.resize((im.width * 2, im.height * 2), Image.LANCZOS))
    found, seen = [], set()
    for r in results:
        if getattr(r, "valid", True) is False:
            continue
        text = str(getattr(r, "text", "") or "")[:MAX_TEXT]
        if not text.strip() or text in seen:
            continue
        seen.add(text)
        x, y, h = _box(r)
        found.append((text, x / scale, y / scale, h / scale))
    return [{"text": text, "url": is_url(text)} for text in _order(found)[:MAX_CODES]]
