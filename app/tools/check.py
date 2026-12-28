r"""コミット前の確認を1回で全部行う(doc_v2/build/02_testing.md §1.3)。

    python src\app\tools\check.py           全部(slow を含む)
    python src\app\tools\check.py --fast    プロセス起動を伴うテスト(slow)を除く

静的解析・共有ファイルのずれ・全テスト・画像共有サーバーのテストを、互いに独立したプロセスで同時に走らせる。
テストはファイルごとに分ける(同じファイルの中は順番どおり)。
**道具やモジュールが足りないときも失敗にする。** 確かめていないものを「通った」と見せないためである。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
SRC = APP.parent
SERVER = SRC / "server" / "image_share"            # 開発用のリポジトリだけにある
WORKERS = max(2, min(8, (os.cpu_count() or 4) // 2))     # PC を占有しない
TIMEOUT_S = 600
MISSING = re.compile(r"^SKIPPED .*could not import.*$", re.M)
NO_TESTS = 5                                             # pytest: 当てはまるテストが無い(--fast で slow だけのファイル)


def jobs(fast: bool) -> list[tuple[str, list[str]]]:
    py = [sys.executable, "-X", "utf8"]
    pytest = [*py, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", *(["-m", "not slow"] if fast else [])]
    tests = sorted((APP / "tests").glob("test_*.py"))
    # 時間のかかるものから始めると、全体が早く終わる
    tests.sort(key=lambda p: "mark.slow" not in p.read_text(encoding="utf-8"))
    out = [(p.name, [*pytest, str(p)]) for p in tests]
    if SERVER.is_dir():
        out.append(("server/image_share", [*pytest, str(SERVER)]))
    out.append(("ruff", [*py, "-m", "ruff", "check", str(SRC)]))
    out.append(("sync_shared --check", [*py, str(APP / "tools" / "sync_shared.py"), "--check"]))
    return out


def run(name: str, command: list[str]) -> tuple[str, bool, str, float]:
    start = time.monotonic()
    try:
        r = subprocess.run(command, cwd=SRC, capture_output=True, stdin=subprocess.DEVNULL, timeout=TIMEOUT_S)
        text = (r.stdout + r.stderr).decode("utf-8", "replace")
        ok = r.returncode == 0 or (r.returncode == NO_TESTS and "deselected" in text)
    except subprocess.TimeoutExpired as e:
        text, ok = (e.stdout or b"").decode("utf-8", "replace") + f"\n{TIMEOUT_S}秒で打ち切りました", False
    if MISSING.search(text):
        ok = False
        text += "\nモジュールが足りません: python -m pip install -r src\\requirements-dev.txt"
    return name, ok, text, time.monotonic() - start


def main() -> int:
    ap = argparse.ArgumentParser(description="コミット前の確認を1回で全部行う")
    ap.add_argument("--fast", action="store_true", help="プロセス起動を伴うテスト(slow)を除く")
    todo = jobs(ap.parse_args().fast)
    start, failed, passed, skipped = time.monotonic(), [], 0, []
    with ThreadPoolExecutor(WORKERS) as pool:
        for f in as_completed([pool.submit(run, *job) for job in todo]):
            name, ok, text, took = f.result()
            passed += sum(int(n) for n in re.findall(r"(\d+) passed", text))
            skipped += re.findall(r"^SKIPPED .*$", text, re.M)
            if not ok:
                failed.append(name)
                print(f"\n===== 失敗: {name}({took:.0f}秒)=====\n{text.strip()}\n", flush=True)
    for line in skipped:
        print(line)
    print(f"{len(todo)}項目・テスト{passed}件成功・skip {len(skipped)}件・{time.monotonic() - start:.0f}秒")
    print("失敗: " + ", ".join(sorted(failed)) if failed else "すべて通りました")
    return 1 if failed else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
