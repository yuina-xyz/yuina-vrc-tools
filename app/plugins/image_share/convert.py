"""画像の変換と、1枚の画像からの動画作成(doc_v2/standard_plugins/image_share/behaviour.md §3・§5.4・§5.13)。

edit は edits.normalize() で検証したもの。回転・反転・切り抜き・画像調整を反映する(元の写真は変えない)。
"""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

from PIL import Image, ImageEnhance, ImageOps

MAX_SIDE = 2048
TARGET_BYTES = 1_000_000
QUALITIES = (90, 85, 80, 75, 70)
SHRINK = 0.85
MIN_SIDE = 320
VIDEO_W, VIDEO_H = 1920, 1080
KEYFRAME_S = 30                                        # キーフレームの間隔(秒)。静止画なので少なくてよい
VIDEO_CRF = (23, 30)                                   # 上限を超えたら2つ目の値で作り直す
CREATE_NO_WINDOW = 0x08000000


def open_rgb(src: Path, rotation: int) -> Image.Image:
    """回転(時計回り 0/90/180/270)を反映した RGB 画像。透過は白で塗る。メタデータは引き継がない。"""
    with Image.open(src) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            base = Image.new("RGB", rgba.size, (255, 255, 255))
            base.paste(rgba, mask=rgba.getchannel("A"))
            out = base
        else:
            out = im.convert("RGB")
    rotation %= 360
    if rotation:
        out = out.rotate(-rotation, expand=True)
    return out


def transform(im: Image.Image, edit: dict) -> Image.Image:
    """左右反転・上下反転・切り抜き(回転は open_rgb で済ませたもの)。"""
    if edit["fh"]:
        im = ImageOps.mirror(im)
    if edit["fv"]:
        im = ImageOps.flip(im)
    c = edit["crop"]
    if c:
        w, h = im.size
        left, top = min(w - 1, round(c["x"] * w)), min(h - 1, round(c["y"] * h))
        right, bottom = max(left + 1, round((c["x"] + c["w"]) * w)), max(top + 1, round((c["y"] + c["h"]) * h))
        im = im.crop((left, top, min(w, right), min(h, bottom)))
    return im


def _lut(fn) -> list[int]:
    return [max(0, min(255, round(fn(i)))) for i in range(256)]


def adjust(im: Image.Image, adj: dict | None) -> Image.Image:
    """画像調整(明るさ・コントラスト・彩度・色相・ガンマ・色温度の順)と、最後に効果(白黒・セピア・反転)。"""
    if not adj:
        return im
    if adj["brightness"]:
        im = ImageEnhance.Brightness(im).enhance(1 + adj["brightness"] / 100)
    if adj["contrast"]:
        im = ImageEnhance.Contrast(im).enhance(1 + adj["contrast"] / 100)
    if adj["saturation"]:
        im = ImageEnhance.Color(im).enhance(1 + adj["saturation"] / 100)
    if adj["hue"]:
        shift = round(adj["hue"] / 360 * 256)
        h, s, v = im.convert("HSV").split()
        im = Image.merge("HSV", (h.point(lambda x: (x + shift) % 256), s, v)).convert("RGB")
    if adj["gamma"]:
        g = 2 ** (adj["gamma"] / 100)                  # 1 より大きいと中間の明るさが上がる
        im = im.point(_lut(lambda i: 255 * (i / 255) ** (1 / g)) * 3)
    if adj["temperature"]:
        t = adj["temperature"] / 100 * 0.2             # 赤と青を最大 ±20% 動かす
        same = list(range(256))
        im = im.point(_lut(lambda i: i * (1 + t)) + same + _lut(lambda i: i * (1 - t)))
    effect = adj["effect"]
    if effect == "mono":
        im = ImageOps.grayscale(im).convert("RGB")
    elif effect == "sepia":
        im = ImageOps.colorize(ImageOps.grayscale(im), black=(38, 26, 14), white=(255, 244, 222), mid=(166, 128, 90))
    elif effect == "invert":
        im = ImageOps.invert(im)
    return im


def edited_base(src: Path, edit: dict) -> Image.Image:
    """回転・反転・切り抜きを反映した原寸の画像(画像調整の前)。"""
    return transform(open_rgb(src, edit["rot"]), edit)


def render(src: Path, edit: dict) -> Image.Image:
    return adjust(edited_base(src, edit), edit["adj"])


def fit(im: Image.Image, max_side: int) -> Image.Image:
    w, h = im.size
    scale = max_side / max(w, h)
    if scale >= 1:
        return im
    return im.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)


def _jpeg(im: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def to_jpeg(src: Path, edit: dict, max_side: int = MAX_SIDE, target: int = TARGET_BYTES) -> tuple[bytes, tuple[int, int]]:
    """長辺 max_side 以下・target バイト以下を目標に JPEG へ変換する。

    品質を 90 → 70 と下げ、それでも大きければ品質 80 のまま解像度を 0.85 倍ずつ下げる。
    画像調整は縮小してから掛ける(結果はほぼ同じで速い)。
    """
    im = adjust(fit(edited_base(src, edit), max_side), edit["adj"])
    for q in QUALITIES:
        data = _jpeg(im, q)
        if len(data) <= target:
            return data, im.size
    while min(im.size) > MIN_SIDE:
        im = im.resize((max(1, round(im.size[0] * SHRINK)), max(1, round(im.size[1] * SHRINK))), Image.LANCZOS)
        data = _jpeg(im, 80)
        if len(data) <= target:
            break
    return data, im.size


def encode_preview(im: Image.Image) -> bytes:
    return _jpeg(im, 85)


def thumbnail(src: Path, size: int, rotation: int = 0, fh: bool = False, fv: bool = False) -> bytes:
    """rotation・fh・fv は履歴の一覧で、共有したときの回転・反転を見せるために使う。"""
    with Image.open(src) as im:
        im.draft("RGB", (size, size))                 # JPEG なら縮小しながら読む
        im = ImageOps.exif_transpose(im).convert("RGB")
        im.thumbnail((size, size), Image.BILINEAR)
    if rotation % 360:
        im = im.rotate(-(rotation % 360), expand=True)
    if fh:
        im = ImageOps.mirror(im)
    if fv:
        im = ImageOps.flip(im)
    return _jpeg(im, 80)


def video_command(ffmpeg: Path, still: Path, out: Path, seconds: int, fps: int, crf: int) -> list[str]:
    """1枚の画像を、無音の音声付き MP4(H.264 / yuv420p)にする。1920x1080 に余白付きで収める。"""
    vf = (f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=decrease:out_range=tv,"
          f"pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:(oh-ih)/2:color=black")
    return [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
            "-loop", "1", "-framerate", str(fps), "-i", str(still),
            "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", str(seconds), "-vf", vf, "-r", str(fps), "-pix_fmt", "yuv420p", "-color_range", "tv",
            "-c:v", "libx264", "-preset", "medium", "-tune", "stillimage", "-profile:v", "main", "-level", "4.0",
            "-crf", str(crf), "-g", str(max(1, fps * KEYFRAME_S)),
            "-c:a", "aac", "-b:a", "32k", "-movflags", "+faststart", str(out)]


def make_video(ffmpeg: Path, src: Path, edit: dict, work: Path, seconds: int, fps: int,
               limit: int, cancelled, timeout_s: float = 120.0) -> bytes:
    """動画を作って中身を返す。limit バイトを超えたら画質を下げて1回だけ作り直す。"""
    work.mkdir(parents=True, exist_ok=True)
    still, out = work / "still.jpg", work / "out.mp4"
    render(src, edit).save(still, "JPEG", quality=95)
    try:
        for crf in VIDEO_CRF:
            proc = subprocess.Popen(video_command(ffmpeg, still, out, seconds, fps, crf),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=CREATE_NO_WINDOW)
            try:
                while True:
                    try:
                        _, err = proc.communicate(timeout=0.2)
                        break
                    except subprocess.TimeoutExpired:
                        if cancelled():
                            proc.kill()
                            proc.communicate()
                            raise InterruptedError from None
                        timeout_s -= 0.2
                        if timeout_s <= 0:
                            proc.kill()
                            proc.communicate()
                            raise TimeoutError("ffmpeg") from None
            finally:
                if proc.poll() is None:
                    proc.kill()
            if proc.returncode != 0:
                lines = err.decode("utf-8", errors="replace").strip().splitlines()
                raise RuntimeError(lines[-1] if lines else "ffmpeg failed")
            data = out.read_bytes()
            if len(data) <= limit:
                return data
        return data
    finally:
        for f in (still, out):
            f.unlink(missing_ok=True)
