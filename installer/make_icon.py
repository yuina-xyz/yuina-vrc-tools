"""アイコンを描いて app\\core\\data\\ の icon.ico と icon-dev.ico(開発用のアプリ)に書く。形を変えるときだけ動かす。

    python prototype\\installer\\make_icon.py

Yuina の Y の字で、3つのツールが1か所につながる形。色は本体の配色(core\\ui\\tokens.py のダーク)に合わせる。
"""

import sys
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "app" / "core" / "data"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
BACK, LINE, HUB = "#1E2126", "#5A9BD8", "#3DD68C"
DEV_LINE, DEV_HUB = "#E5A13A", "#F4F4F4"       # 開発用は、並んでいても見分けられるように線の色を変える
CENTRE, ENDS = (128, 138), ((66, 70), (190, 70), (128, 206))
SCALE = 8


def draw(size: int, line: str = LINE, hub: str = HUB) -> Image.Image:
    """256 の座標で描いて縮める。小さいときは線と丸を太らせ、つぶれないようにする。"""
    k = 256 * SCALE // 256
    bold = 1.0 if size >= 48 else 1.15 if size >= 32 else 1.35
    im = Image.new("RGBA", (256 * k, 256 * k))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((8 * k, 8 * k, 248 * k - 1, 248 * k - 1), radius=54 * k, fill=BACK)
    for end in ENDS:
        d.line((CENTRE[0] * k, CENTRE[1] * k, end[0] * k, end[1] * k), fill=line, width=round(20 * bold * k))

    def dot(at, r, fill):
        r *= bold
        d.ellipse(((at[0] - r) * k, (at[1] - r) * k, (at[0] + r) * k, (at[1] + r) * k), fill=fill)
    for end in ENDS:
        dot(end, 25, line)
    dot(CENTRE, 30, hub)
    return im.resize((size, size), Image.LANCZOS)


def main() -> int:
    images = []
    for name, *colours in (("icon.ico",), ("icon-dev.ico", DEV_LINE, DEV_HUB)):
        one = [draw(s, *colours) for s in SIZES]
        one[-1].save(OUT / name, format="ICO", sizes=[(s, s) for s in SIZES], append_images=one[:-1], bitmap_format="bmp")
        images += one[-3:]
    if len(sys.argv) > 1:                                # 見比べる用の画像
        sheet = Image.new("RGBA", (1280, 300), "#F0F0F0")
        x = 10
        for im in reversed(images):
            sheet.paste(im, (x, 20), im)
            x += im.width + 10
        sheet.save(sys.argv[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
