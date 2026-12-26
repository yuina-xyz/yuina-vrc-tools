"""WGC 経路で Python がやることになる変換のコストを測る(画面を使わない)。

測るもの(いずれも 1枚あたりのミリ秒):
  copy        いまの wgc.py がやっている np.array(..., copy=True)
  step        整数分の1への間引き + 複製(いまの全画面の経路)
  resize      cv2.resize で配信サイズへ
  bgra2i420   cv2.cvtColor(BGRA -> YUV I420)
  i420tonv12  I420 の U/V を組み替えて NV12 にする
  total       提案の経路(resize -> bgra2i420 -> i420tonv12)

使い方: <venv>\\Scripts\\python.exe bench_convert.py [--threads N]
"""

from __future__ import annotations

import argparse
import statistics
import time

import cv2
import numpy as np

OUT_W, OUT_H = 1920, 1080
REPEAT = 20

SOURCES = [
    ("8K   7680x4320", 7680, 4320),
    ("4K   3840x2160", 3840, 2160),
    ("WQHD 2560x1440", 2560, 1440),
    ("FHD  1920x1080", 1920, 1080),
]


def timed(fn, *args) -> tuple:
    """(中央値ms, 結果)。最初の数回は捨てる。"""
    for _ in range(3):
        out = fn(*args)
    samples = []
    for _ in range(REPEAT):
        t = time.perf_counter()
        out = fn(*args)
        samples.append((time.perf_counter() - t) * 1000.0)
    return statistics.median(samples), out


def i420_to_nv12(i420: np.ndarray, width: int, height: int) -> np.ndarray:
    """cv2 が返す I420 (h*3/2, w) を NV12 に組み替える。"""
    y = i420[:height]
    half = height // 4
    u = i420[height:height + half].reshape(height // 2, width // 2)
    v = i420[height + half:height + half * 2].reshape(height // 2, width // 2)
    out = np.empty((height * 3 // 2, width), dtype=np.uint8)
    out[:height] = y
    uv = out[height:].reshape(height // 2, width)
    uv[:, 0::2] = u
    uv[:, 1::2] = v
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--threads", type=int, default=0, help="cv2 のスレッド数(0 は既定)")
    args = ap.parse_args()
    if args.threads:
        cv2.setNumThreads(args.threads)

    print("cv2 {}  threads={}  出力 {}x{}  中央値 {}回".format(
        cv2.__version__, cv2.getNumThreads(), OUT_W, OUT_H, REPEAT))
    print()
    head = "{:<16}{:>8}{:>8}{:>10}{:>10}{:>12}{:>10}{:>10}"
    print(head.format("取り込み", "1枚MB", "copy", "step->FHD", "resizeA", "resizeL", "toI420", "toNV12"))
    print("-" * 86)

    for label, w, h in SOURCES:
        # 実際の画面に近い絵(単色だとキャッシュが効きすぎる)
        src = np.random.randint(0, 255, (h, w, 4), dtype=np.uint8)
        mb = src.nbytes / 1024 / 1024

        t_copy, _ = timed(lambda a: np.array(a, dtype=np.uint8, order="C", copy=True), src)

        step = max(1, min(w // OUT_W, h // OUT_H))
        t_step, stepped = timed(
            lambda a, s: np.array(a[::s, ::s], dtype=np.uint8, order="C", copy=True), src, step)

        t_area, small = timed(
            lambda a: cv2.resize(a, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA), src)
        t_lin, _ = timed(
            lambda a: cv2.resize(a, (OUT_W, OUT_H), interpolation=cv2.INTER_LINEAR), src)

        t_i420, i420 = timed(lambda a: cv2.cvtColor(a, cv2.COLOR_BGRA2YUV_I420), small)
        t_nv12, nv12 = timed(i420_to_nv12, i420, OUT_W, OUT_H)
        assert nv12.nbytes == OUT_W * OUT_H * 3 // 2

        print(head.format(label, "{:.1f}".format(mb),
                          "{:.2f}".format(t_copy), "{:.2f}".format(t_step),
                          "{:.2f}".format(t_area), "{:.2f}".format(t_lin),
                          "{:.2f}".format(t_i420), "{:.2f}".format(t_nv12)))

    print()
    print("提案の経路(resizeA + toI420 + toNV12)の合計と、1枚あたりの持ち時間")
    print("{:<16}{:>12}{:>12}{:>12}{:>12}".format("取り込み", "合計ms", "30fpsの%", "60fpsの%", "上限fps"))
    print("-" * 66)
    for label, w, h in SOURCES:
        src = np.random.randint(0, 255, (h, w, 4), dtype=np.uint8)
        t_area, small = timed(lambda a: cv2.resize(a, (OUT_W, OUT_H), interpolation=cv2.INTER_AREA), src)
        t_i420, i420 = timed(lambda a: cv2.cvtColor(a, cv2.COLOR_BGRA2YUV_I420), small)
        t_nv12, _ = timed(i420_to_nv12, i420, OUT_W, OUT_H)
        total = t_area + t_i420 + t_nv12
        print("{:<16}{:>12}{:>12}{:>12}{:>12}".format(
            label, "{:.2f}".format(total),
            "{:.0f}%".format(total / (1000 / 30) * 100),
            "{:.0f}%".format(total / (1000 / 60) * 100),
            "{:.0f}".format(1000 / total) if total else "-"))


if __name__ == "__main__":
    main()
