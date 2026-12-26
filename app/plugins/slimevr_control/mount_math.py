"""取り付け向きの表し方(doc_v2/standard_plugins/slimevr_control/behaviour.md §5)。

保存は「8方向プリセット + オフセット角」で持ち、サーバーへ送るときだけクォータニオンへ直す。
合成順は **ヨー → ピッチ → ロール**(プリセット基準のローカル軸)で固定する。
    q = Ry(preset_yaw + offset.yaw) * Rx(offset.pitch) * Rz(offset.roll)
回転は順序で結果が変わるため、この順序をこのプラグイン唯一の定義とする。

プリセットのヨー角は公式GUIと同じ向き付け(後ろ向き=0°、前向き=180°、左=90°、右=-90°)。
公式GUI の getYawInDegrees() が back:0 / front:180 / left:90 / right:-90 としているのに合わせてある。
ネットワーク越しの値には触れない純粋な計算だけを置く(実サーバー無しで _selftest.py から試せる)。
"""

from __future__ import annotations

import math

# 画面に並べる順(後・後左・左・前左・前・前右・右・後右)
PRESET_ORDER = ["BACK", "BACK_LEFT", "LEFT", "FRONT_LEFT", "FRONT", "FRONT_RIGHT", "RIGHT", "BACK_RIGHT"]
PRESET_YAW = {"BACK": 0.0, "BACK_LEFT": 45.0, "LEFT": 90.0, "FRONT_LEFT": 135.0,
              "FRONT": 180.0, "FRONT_RIGHT": -135.0, "RIGHT": -90.0, "BACK_RIGHT": -45.0}
ZERO_OFFSET = {"yaw": 0.0, "pitch": 0.0, "roll": 0.0}
DEFAULT_MOUNT = {"preset": "BACK", "offset_deg": dict(ZERO_OFFSET)}
AXES = ("yaw", "pitch", "roll")


def norm180(deg: float) -> float:
    """-180 < deg <= 180 に正規化する(連打で一周しても値が壊れないように)。"""
    deg = math.fmod(float(deg), 360.0)
    if deg <= -180.0:
        deg += 360.0
    elif deg > 180.0:
        deg -= 360.0
    return deg + 0.0          # -0.0 を 0.0 にする


def _axis_quat(axis: str, deg: float) -> tuple:
    """単軸の回転(x, y, z, w)。"""
    h = math.radians(deg) / 2.0
    s, c = math.sin(h), math.cos(h)
    return {"x": (s, 0.0, 0.0, c), "y": (0.0, s, 0.0, c), "z": (0.0, 0.0, s, c)}[axis]


def _mul(a: tuple, b: tuple) -> tuple:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz)


def _normalize(q: tuple) -> tuple:
    n = math.sqrt(sum(v * v for v in q))
    if n < 1e-9:
        return (0.0, 0.0, 0.0, 1.0)
    return tuple(v / n for v in q)


def clean_offset(offset) -> dict:
    """欠けている軸を 0 で埋め、-180〜180 に正規化した3軸のオフセットにする。"""
    src = offset if isinstance(offset, dict) else {}
    out = {}
    for axis in AXES:
        try:
            out[axis] = norm180(float(src.get(axis, 0.0)))
        except (TypeError, ValueError):
            out[axis] = 0.0
    return out


def clean_mount(mount) -> dict:
    """保存された向きを正す。未知のプリセットは BACK にする。"""
    src = mount if isinstance(mount, dict) else {}
    preset = src.get("preset")
    if preset not in PRESET_YAW:
        preset = "BACK"
    return {"preset": preset, "offset_deg": clean_offset(src.get("offset_deg"))}


def to_quat(mount) -> dict:
    """プリセット + オフセット → クォータニオン(サーバーへ送る形)。"""
    m = clean_mount(mount)
    off = m["offset_deg"]
    q = _axis_quat("y", PRESET_YAW[m["preset"]] + off["yaw"])
    q = _mul(q, _axis_quat("x", off["pitch"]))
    q = _mul(q, _axis_quat("z", off["roll"]))
    x, y, z, w = _normalize(q)
    return {"x": x, "y": y, "z": z, "w": w}


def _to_matrix(q: tuple):
    x, y, z, w = _normalize(q)
    return (
        (1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)),
        (2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)),
        (2 * (x * z - y * w), 2 * (x * w + y * z), 1 - 2 * (x * x + y * y)),
    )


def from_quat(quat) -> dict:
    """クォータニオン → 最も近いプリセット + 残差(公式GUIで設定された向きの取り込み)。

    合成が Ry * Rx * Rz なので、その順のオイラー角へ戻す。
    ヨーの残差は必ず ±22.5° 以内に収まる。
    """
    if not isinstance(quat, dict):
        return dict(DEFAULT_MOUNT)
    try:
        q = (float(quat.get("x", 0.0)), float(quat.get("y", 0.0)),
             float(quat.get("z", 0.0)), float(quat.get("w", 1.0)))
    except (TypeError, ValueError):
        return dict(DEFAULT_MOUNT)
    if all(abs(v) < 1e-9 for v in q):
        return dict(DEFAULT_MOUNT)

    m = _to_matrix(q)
    sin_pitch = max(-1.0, min(1.0, -m[1][2]))
    pitch = math.degrees(math.asin(sin_pitch))
    if abs(sin_pitch) > 0.999999:                       # ジンバルロック: ロールへ寄せず 0 にする
        yaw = math.degrees(math.atan2(-m[2][0], m[0][0]))
        roll = 0.0
    else:
        yaw = math.degrees(math.atan2(m[0][2], m[2][2]))
        roll = math.degrees(math.atan2(m[1][0], m[1][1]))

    preset = nearest_preset(yaw)
    return {"preset": preset,
            "offset_deg": {"yaw": round(norm180(yaw - PRESET_YAW[preset]), 3),
                           "pitch": round(norm180(pitch), 3),
                           "roll": round(norm180(roll), 3)}}


def nearest_preset(yaw_deg: float) -> str:
    """ヨー角に最も近い8方向プリセット。"""
    return min(PRESET_ORDER, key=lambda p: abs(norm180(yaw_deg - PRESET_YAW[p])))


def total_yaw(mount) -> float:
    """プリセットとオフセットを合わせたヨー角(表示用)。"""
    m = clean_mount(mount)
    return norm180(PRESET_YAW[m["preset"]] + m["offset_deg"]["yaw"])


def is_custom(mount) -> bool:
    """8方向ちょうどではないか(画面に「カスタム」と添えるため)。"""
    off = clean_mount(mount)["offset_deg"]
    return any(abs(off[axis]) > 1e-6 for axis in AXES)


def nudge(mount, axis: str, delta_deg: float) -> dict:
    """1軸のオフセットを増減させる(調整ビューの [<] [>] など)。"""
    m = clean_mount(mount)
    if axis in AXES:
        m["offset_deg"][axis] = norm180(m["offset_deg"][axis] + float(delta_deg))
    return m


def same_quat(a, b, tol: float = 1e-3) -> bool:
    """同じ回転か(符号違いの同一クォータニオンも同じとみなす)。"""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return a == b
    va = [float(a.get(k, 0.0)) for k in ("x", "y", "z", "w")]
    vb = [float(b.get(k, 0.0)) for k in ("x", "y", "z", "w")]
    plus = sum(abs(p - q) for p, q in zip(va, vb, strict=True))
    minus = sum(abs(p + q) for p, q in zip(va, vb, strict=True))
    return min(plus, minus) <= tol
