"""ウィンドウの一覧に並べる絵(behaviour_capture.md §10)。

配信と同じ取り込みの土台で、窓ごとに1枚だけ取る。**取れなかった窓は一覧から外す**(配信もできないため)。
最小化中の窓は絵が来ないので、取らずに `minimized` として並べる。
土台は1回の取り直しで1つだけ作り、対象を差し替えながら読む(窓ごとに D3D のデバイスを作らない)。
"""

from __future__ import annotations

import struct
import threading

import numpy as np

import wgc

WIDTH, HEIGHT = 320, 180                # 一覧の1枚。16:9 の内側に収めて余白(配信と同じ合わせ方)
FRAME_TIMEOUT_MS = 500                  # 対象を差し替えてから最初の1枚を待つ上限
MAX_WINDOWS = 30                        # 並べる数の上限(rendering.md §1)


def bmp(bgra: np.ndarray) -> bytes:
    """高さ x 幅 x 4 の BGRA を 24bit の BMP にする。透明を持たせない(窓によってはアルファが 0 で来る)。"""
    h, w = bgra.shape[:2]
    rows = np.ascontiguousarray(bgra[::-1, :, :3])
    pad = (-w * 3) % 4
    if pad:
        rows = np.pad(rows.reshape(h, w * 3), ((0, 0), (0, pad)))
    data = rows.tobytes()
    head = struct.pack("<2sIHHI", b"BM", 54 + len(data), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(data), 2835, 2835, 0, 0)
    return head + info + data


def _open(hwnd: int) -> "wgc.Capture":
    cap = wgc.Capture(hwnd, [wgc.StreamSpec(WIDTH, HEIGHT, wgc.FMT_BGRA)], target_kind=wgc.TARGET_WINDOW,
                      cursor=False, crop_client_area=False)
    try:
        cap.start()
    except wgc.CaptureError:
        cap.close()
        raise
    return cap


def _read(cap: "wgc.Capture") -> bytes | None:
    frame = cap.read_latest(timeout_ms=FRAME_TIMEOUT_MS)
    if frame is None:
        return None
    with frame:
        raw = np.frombuffer(frame.buffer(), np.uint8, count=frame.stride * frame.height)
        pixels = raw.reshape(frame.height, frame.stride)[:, :frame.width * 4].reshape(frame.height, frame.width, 4)
        return bmp(pixels)


class Thumbs:
    """いちばん新しい取り直しの絵だけを持つ。取り直すたびに `gen` を進め、画面はそれを URL に入れる。"""

    def __init__(self, log=None) -> None:
        self.gen = 0
        self._images: dict = {}
        self._lock = threading.Lock()
        self._log = log or (lambda _text: None)

    def refresh(self, windows: list) -> list:
        """絵の取れた窓と最小化中の窓を、渡された順で返す。`thumb` は絵を取れたときだけ真。"""
        with self._lock:
            images, out = {}, []
            cap = None
            try:
                for w in windows:
                    if len(out) >= MAX_WINDOWS:
                        break
                    if w.get("minimized"):
                        out.append(dict(w, thumb=False))
                        continue
                    try:
                        if cap is None:
                            cap = _open(w["hwnd"])
                        else:
                            cap.set_target(w["hwnd"], wgc.TARGET_WINDOW)
                        image = _read(cap)
                    except (wgc.CaptureError, OSError) as e:
                        self._log("thumbnail {}: {!r}".format(w["hwnd"], e))
                        continue
                    if image is None:
                        continue
                    images[w["hwnd"]] = image
                    out.append(dict(w, thumb=True))
            finally:
                if cap is not None:
                    cap.close()
            self.gen += 1
            self._images = images
            return out

    def image(self, hwnd: int, gen: int) -> bytes | None:
        """その取り直しの絵。古い取り直しを指していれば None(画面は新しい URL で取りに来る)。"""
        return self._images.get(hwnd) if gen == self.gen else None
