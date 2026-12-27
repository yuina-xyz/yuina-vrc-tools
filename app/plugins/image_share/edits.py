"""写真ごとの編集(doc_v2/standard_plugins/image_share/behaviour_edit.md §1)。通信・画像処理は行わない。

編集は共有するファイルとプレビューにだけ反映し、元の写真は変えない。画面からは次の形の JSON で届く。
    {"rot": 0/90/180/270(時計回り), "fh": 左右反転, "fv": 上下反転,
     "crop": null または {"x", "y", "w", "h"}(回転・反転した後の画像に対する 0〜1 の割合),
     "adj": null または {"brightness", "contrast", "saturation", "hue", "gamma", "temperature", "effect"}}
処理の順: 回転 → 左右反転 → 上下反転 → 切り抜き → 画像調整。
"""

from __future__ import annotations

import json

ROTATIONS = (0, 90, 180, 270)
MIN_CROP = 0.02                          # 切り抜きの最小の幅・高さ(割合)
# 画像調整の項目: (最小, 最大)。どれも 0 が「変えない」
ADJUST_RANGES = {
    "brightness": (-100, 100),           # 明るさ
    "contrast": (-100, 100),             # コントラスト
    "saturation": (-100, 100),           # 彩度(色の濃さ)
    "hue": (-180, 180),                  # 色相(度)
    "gamma": (-100, 100),                # ガンマ。2 ** (値 / 100) で 0.5〜2.0
    "temperature": (-100, 100),          # 色温度。正で暖色(赤・黄)、負で寒色(青)
}
EFFECTS = ("none", "mono", "sepia", "invert")


def _int(value, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(round(float(value)))))
    except (TypeError, ValueError):
        return 0


def _unit(value) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


def normalize_crop(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    x, y = _unit(value.get("x")), _unit(value.get("y"))
    w, h = min(_unit(value.get("w")), 1.0 - x), min(_unit(value.get("h")), 1.0 - y)
    if w < MIN_CROP or h < MIN_CROP:
        return None
    if x <= 0 and y <= 0 and w >= 1 and h >= 1:
        return None                      # 全体なら切り抜かない
    return {"x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4)}


def normalize_adjust(value) -> dict | None:
    """すべて既定(0・効果なし)なら None。"""
    if not isinstance(value, dict):
        return None
    adj = {k: _int(value.get(k), lo, hi) for k, (lo, hi) in ADJUST_RANGES.items()}
    adj["effect"] = value.get("effect") if value.get("effect") in EFFECTS else "none"
    if adj["effect"] == "none" and not any(adj[k] for k in ADJUST_RANGES):
        return None
    return adj


def normalize(value) -> dict:
    """画面から届いた編集(dict か JSON の文字列)を検証する。読めないものは「編集なし」にする。"""
    if isinstance(value, str):
        try:
            value = json.loads(value) if value else {}
        except ValueError:
            value = {}
    if not isinstance(value, dict):
        value = {}
    rot = _int(value.get("rot"), 0, 270) // 90 * 90
    return {"rot": rot if rot in ROTATIONS else 0, "fh": bool(value.get("fh")), "fv": bool(value.get("fv")),
            "crop": normalize_crop(value.get("crop")), "adj": normalize_adjust(value.get("adj"))}


def key(edit: dict) -> str:
    """キャッシュのキーに使う文字列。"""
    return json.dumps(edit, sort_keys=True, separators=(",", ":"))


def geometry_key(edit: dict) -> str:
    """画像調整を除いた部分(回転・反転・切り抜き)のキー。"""
    return json.dumps({k: edit[k] for k in ("rot", "fh", "fv", "crop")}, sort_keys=True, separators=(",", ":"))
