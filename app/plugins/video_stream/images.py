"""画像を配信サイズの NV12 にして持つ(doc_v2/standard_plugins/video_stream/behaviour_image.md)。

待機画面・配信ミュートの画面・静止画の配信元は、**どれも同じ道で作った1枚**である。
画像を FFmpeg に1回だけ復号させ、配信サイズの NV12(BT.709 limited)にして `Bank` が持つ。
渡し役(`rawpipe.Feed.set_image`)と表示役(`player.Player.set_image`)には、その1枚を渡すだけである。

    画像ファイル ─ FFmpeg で1回だけ復号(配信サイズへ合わせて BGRA)─ NV12 ─┬─> 渡し役(置いた1枚を書き続ける)
                                                                         └─> 表示役(変わったときに1回だけ)

**画面の役割**(`ROLES`)ごとに、どの画像を使うかを決める。いまはどの役割も待機画面の1枚を指す。
役割を足すときは、ここに名前を足し、`role_path()` でその画像を返す。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import pipeline

CREATE_NO_WINDOW = 0x08000000
DECODE_TIMEOUT_S = 15.0
BUILTIN = Path(__file__).resolve().parent / "assets" / "standby.png"
BACKDROP = (0x1A, 0x16, 0x14)             # 画像を読めなかったときの下地(B, G, R の順)

# 画面の役割。配信に出すものを取り込みの代わりに差し替える1枚
STANDBY = "standby"                       # 配信元が「待機中」・取り込めない間
MUTE = "mute"                             # 配信ミュート中
SWITCHING = "switching"                   # 配信元を切り替えている間(予約。いまは使っていない)
ROLES = (STANDBY, MUTE, SWITCHING)

# BGR(uint8) -> BT.709 limited の YCbCr。取り込みの土台のシェーダと同じ係数
BT709_LIMITED = ((0.0620, 0.6142, 0.1826, 16.0),
                 (0.4392, -0.3386, -0.1006, 128.0),
                 (-0.0403, -0.3989, 0.4392, 128.0))


def builtin_path() -> str:
    """同梱の待機画像。設定で指していないときはこれを読む。"""
    return str(BUILTIN)


def flat_bgra(width: int, height: int, colour: tuple = BACKDROP) -> bytes:
    """一色の BGRA。画像を読めなかったときに、何も映らない時間を作らないために使う。"""
    return bytes((colour[0], colour[1], colour[2], 255)) * (int(width) * int(height))


def image_bgra(exe: str, path: str, width: int, height: int) -> bytes:
    """画像ファイルを ffmpeg に**1回だけ**復号させ、その大きさの BGRA で受け取る。

    配信サイズへの合わせ方は `pipeline.scale_chain` の1つだけである。"""
    args = [exe, "-hide_banner", "-loglevel", "error", "-nostdin", "-i", path,
            "-vf", pipeline.scale_chain(width, height) + ",format=bgra",
            "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "bgra", "-"]
    out = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         timeout=DECODE_TIMEOUT_S, creationflags=CREATE_NO_WINDOW).stdout
    want = width * height * 4
    if len(out) < want:
        raise ValueError("decoded {} of {} bytes".format(len(out), want))
    return out[:want]


def to_nv12(bgra: bytes, width: int, height: int) -> bytes:
    """BT.709 limited の NV12 にする。**取り込みの土台が作るものと同じ中身**にそろえるので、
    ffmpeg の入力側の色の宣言(behaviour_encode.md §3)がそのまま正しくなる。"""
    import numpy as np
    w, h = int(width), int(height)
    bgr = np.frombuffer(bgra, dtype=np.uint8).reshape(h, w, 4)[:, :, :3].astype(np.float32)
    plane = [bgr @ np.array(row[:3], dtype=np.float32) + row[3] for row in BT709_LIMITED]
    out = np.empty((h * 3 // 2, w), dtype=np.uint8)
    out[:h] = np.clip(plane[0], 0, 255).astype(np.uint8)
    # 色差は 2x2 の平均で半分にし、NV12 の並び(Cb, Cr の交互)に置く
    uv = np.stack(plane[1:], axis=-1).reshape(h // 2, 2, w // 2, 2, 2).mean(axis=(1, 3))
    out[h:].reshape(h // 2, w // 2, 2)[:] = np.clip(uv, 0, 255).astype(np.uint8)
    return out.tobytes()


@dataclass(frozen=True)
class Image:
    """配信サイズの NV12 にした画像1枚。**中身は書き換えない**(渡し役と表示役がそのまま持つ)。"""
    path: str
    size: tuple
    nv12: bytes
    error: str = ""                       # 読めなかった理由(一色へ落としても残す)


def load(exe: str, path: str, size: tuple) -> Image:
    """1枚を作る。読めなければ例外(静止画の配信元はそれを理由として出す)。"""
    w, h = int(size[0]), int(size[1])
    return Image(path, (w, h), to_nv12(image_bgra(exe, path, w, h), w, h))


def load_or_fall_back(exe: str, path: str, size: tuple) -> Image:
    """画面の役割に使う1枚。**読めなくても止まらない。** 指した画像が駄目なら同梱の画像、
    それも駄目なら一色の画面にする。画面の役割は、何も映らない時間を作らないためにある。"""
    w, h = int(size[0]), int(size[1])
    for candidate in dict.fromkeys((path, builtin_path())):
        try:
            image = load(exe, candidate, (w, h))
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
        if candidate != path:
            image = Image(image.path, image.size, image.nv12, error="standby_image_failed")
        return image
    return Image("", (w, h), to_nv12(flat_bgra(w, h), w, h), error="standby_image_failed")


class Bank:
    """本体プラグインが持つ画像の置き場。**画像と大きさの組ごとに1回だけ作る。**

    - 画面の役割(`role`)は、読めなくても一色の画面で必ず返す。
    - 静止画の配信元(`still`)は、読めなければ例外を上げる。
    - 使わなくなったものは `keep()` で手放す(配信サイズを変えたとき・画像を変えたとき)。
    """

    def __init__(self) -> None:
        self._images: dict = {}

    @staticmethod
    def role_path(cfg: dict, role: str) -> tuple:
        """その役割に使う画像のパスと、指した画像が見つからなかったか。
        **いまはどの役割も待機画面の1枚を使う**(`standby.path`・空なら同梱の画像)。"""
        want = cfg["standby"]["path"]
        if want and Path(want).is_file():
            return want, False
        return builtin_path(), bool(want)

    def role(self, exe: str, cfg: dict, role: str, size: tuple) -> Image:
        path = self.role_path(cfg, role)[0]
        key = ("role", path, tuple(size))
        image = self._images.get(key)
        if image is None:
            image = self._images[key] = load_or_fall_back(exe, path, size)
        return image

    def still(self, exe: str, path: str, size: tuple) -> Image:
        key = ("still", path, tuple(size))
        image = self._images.get(key)
        if image is None:
            image = self._images[key] = load(exe, path, size)
        return image

    def keep(self, images) -> None:
        """渡したもの以外を手放す。"""
        keep = {id(i) for i in images if i is not None}
        self._images = {k: v for k, v in self._images.items() if id(v) in keep}
