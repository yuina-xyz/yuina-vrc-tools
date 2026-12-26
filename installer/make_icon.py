"""アイコンを描いて app\\core\\data\\icon.ico に書く。形を変えるときだけ動かす。

    python prototype\\installer\\make_icon.py

Yuina の Y の字で、3つのツールが1か所につながる形。色は本体の配色(core\\ui\\tokens.py のダーク)に合わせる。
"""

import sys
from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "app" / "core" / "data" / "icon.ico"
SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
BACK, LINE, HUB = "#1E2126", "#5A9BD8", "#3DD68C"
CENTRE, ENDS = (128, 138), ((66, 70), (190, 70), (128, 206))
SCALE = 8


def draw(size: int) -> Image.Image:
    """256 の座標で描いて縮める。小さいときは線と丸を太らせ、つぶれないようにする。"""
    k = 256 * SCALE // 256
    bold = 1.0 if size >= 48 else 1.15 if size >= 32 else 1.35
    im = Image.new("RGBA", (256 * k, 256 * k))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((8 * k, 8 * k, 248 * k - 1, 248 * k - 1), radius=54 * k, fill=BACK)
    for end in ENDS:
        d.line((CENTRE[0] * k, CENTRE[1] * k, end[0] * k, end[1] * k), fill=LINE, width=round(20 * bold * k))

    def dot(at, r, fill):
        r *= bold
        d.ellipse(((at[0] - r) * k, (at[1] - r) * k, (at[0] + r) * k, (at[1] + r) * k), fill=fill)
    for end in ENDS:
        dot(end, 25, LINE)
    dot(CENTRE, 30, HUB)
    return im.resize((size, size), Image.LANCZOS)


def main() -> int:
    images = [draw(s) for s in SIZES]
    images[-1].save(OUT, format="ICO", sizes=[(s, s) for s in SIZES], append_images=images[:-1], bitmap_format="bmp")
    if len(sys.argv) > 1:                                # 見比べる用の画像
        sheet = Image.new("RGBA", (640, 300), "#F0F0F0")
        x = 10
        for im in reversed(images):
            sheet.paste(im, (x, 20), im)
            x += im.width + 10
        sheet.save(sys.argv[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
