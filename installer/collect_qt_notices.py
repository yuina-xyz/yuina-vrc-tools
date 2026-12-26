"""Qt と、その中の Chromium などのライセンス文を集め、licenses\\qt-third-party.txt を作る。

    python prototype\\installer\\collect_qt_notices.py

PySide6 の wheel には入っていないので、Qt の公式文書から取る。PySide6 を上げたら動かし直す(版が違うとビルドが止まる)。
"""

import html
import re
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "licenses" / "qt-third-party.txt"
# 同梱する Qt の部品(build.py の KEEP_PYSIDE6)
MODULES = ("qtcore", "qtgui", "qtnetwork", "qtqml", "qtquick", "qtsvg", "qtpositioning", "qtimageformats")


def get(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def text_of(page: str) -> str:
    """本文だけを文字にする。"""
    m = re.search(r'<h1 class="title">.*?(?=<div class="footer|<footer|</article>|</body>)', page, re.S)
    if m is None:
        raise SystemExit("ページの形が変わった")
    body = re.sub(r"<(script|style).*?</\1>", "", m[0], flags=re.S)
    body = re.sub(r"<(br|/p|/h\d|/li|/tr|/pre|/div)\b[^>]*>", "\n", body)
    body = html.unescape(html.unescape(re.sub(r"<[^>]+>", "", body)))      # 元の文書が二重に置き換えている
    body = body.replace("\xa0", " ")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(x.rstrip() for x in body.splitlines())).strip()


def main() -> int:
    pins = (HERE.parent / "app" / "core" / "requirements.txt").read_text(encoding="utf-8")
    version = re.search(r"PySide6==(\S+)", pins)[1]
    base = f"https://doc.qt.io/qt-{version.rsplit('.', 1)[0]}/"
    engine = re.findall(r'href="(qtwebengine-3rdparty-[^"#]+\.html)"', get(base + "qtwebengine-licensing.html"))
    others = re.findall(r'href="(\w+-attribution-[^"#]+\.html)"', get(base + "licenses-used-in-qt.html"))
    pages = sorted(set(engine)) + sorted({x for x in others if x.split("-")[0] in MODULES})
    if len(set(engine)) < 50 or len(pages) - len(set(engine)) < 20:
        raise SystemExit(f"一覧が少なすぎる。ページの形が変わったかもしれない: {len(pages)}")
    with ThreadPoolExecutor(8) as pool:
        texts = list(pool.map(lambda p: text_of(get(base + p)), pages))
    line = "=" * 78
    head = f"Third-party software included in Qt {version} (Qt WebEngine includes Chromium).\nCollected from {base}\n"
    OUT.write_text(head + "".join(f"\n{line}\n{t}\n" for t in texts), encoding="utf-8", newline="\n")
    print(f"{OUT.name}: {len(pages)} 件、{OUT.stat().st_size / 1e3:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
