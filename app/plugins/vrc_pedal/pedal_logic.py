"""VRCペダルコントローラーの計算部分(OS・通信に依存しない。テストから直接使う)。"""

from __future__ import annotations

import copy
import struct

DEFAULT_CONFIG = {
    "schema_version": 1,
    "param_names": {
        "run": "CPC2_Run",
        "in_station": "InStation",
        "accelerator_angle": "AcceleratorPedal_Angle",
        "brake_angle": "BrakePedal_Angle",
        "accelerator_sensitivity": "Accelerator_Sensitivity",
        "brake_sensitivity": "Brake_Sensitivity",
        "accelerator_value": "Accelerator_Value",
        "brake_value": "Brake_Value",
        "copy_1": "Copy_Seting_1",
        "copy_2": "Copy_Seting_2",
    },
    "sensitivity": {"accelerator": 0.5, "brake": 0.5},
    "multiplier": {
        "accelerator_base": 3.0,
        "brake_base": 3.0,
        "accelerator_sensitivity_max": 4.0,
        "brake_sensitivity_max": 4.0,
    },
    "mapping": {"low": 0.2, "high": 0.8},
    "run_timeout_seconds": 5.0,
    "manual_output_enabled": False,
    "auto_activate_window": True,
    "vrchat_process_name": "VRChat.exe",
    "copy_settings": {"1": {"text": "", "memo": ""}, "2": {"text": "", "memo": ""}},
    "xsoverlay": {"enabled": True, "host": "127.0.0.1", "port": 42069},
}
RECEIVED_PARAMS = ("run", "in_station", "accelerator_angle", "brake_angle", "accelerator_sensitivity",
                   "brake_sensitivity", "copy_1", "copy_2")
PEDALS = ("accelerator", "brake")


def clamp(v: float, lo: float, hi: float) -> float:
    return min(max(v, lo), hi)


def map_range(value: float, low: float, high: float) -> float:
    if high <= low:
        return 1.0 if value >= high else 0.0
    return clamp((value - low) / (high - low), 0.0, 1.0)


def sensitivity_blend(sensitivity: float, sensitivity_max: float) -> float:
    """感度 0.0 -> 1倍、1.0 -> sensitivity_max 倍の線形ブレンド。"""
    return 1.0 + clamp(sensitivity, 0.0, 1.0) * (sensitivity_max - 1.0)


def pedal_values(angle: float, sensitivity: float, base: float, sensitivity_max: float,
                 low: float, high: float) -> tuple[float, float]:
    """(VRChatへ返す値, コントローラー出力 0〜1) を返す。"""
    vrchat = clamp(clamp(angle, 0.0, 1.0) * base * sensitivity_blend(sensitivity, sensitivity_max), 0.0, 1.0)
    return vrchat, map_range(vrchat, low, high)


def merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if k not in out:
            continue
        if isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = merge(out[k], v)
        elif isinstance(out[k], bool):
            out[k] = bool(v)
        elif isinstance(out[k], (int, float)) and not isinstance(v, bool):
            try:
                out[k] = type(out[k])(v)
            except (TypeError, ValueError):
                pass
        elif isinstance(out[k], str):
            out[k] = str(v)
    return out


def validate(cfg: dict) -> dict:
    m = cfg["multiplier"]
    for k in m:
        m[k] = max(0.01, m[k])
    cfg["mapping"]["low"] = clamp(cfg["mapping"]["low"], 0.0, 1.0)
    cfg["mapping"]["high"] = clamp(cfg["mapping"]["high"], 0.0, 1.0)
    cfg["run_timeout_seconds"] = clamp(cfg["run_timeout_seconds"], 0.5, 60.0)
    for k in PEDALS:
        cfg["sensitivity"][k] = clamp(cfg["sensitivity"][k], 0.0, 1.0)
    cfg["xsoverlay"]["port"] = int(clamp(cfg["xsoverlay"]["port"], 1, 65535))
    for k, v in cfg["param_names"].items():
        cfg["param_names"][k] = v.strip() or DEFAULT_CONFIG["param_names"][k]
    cfg["vrchat_process_name"] = cfg["vrchat_process_name"].strip() or DEFAULT_CONFIG["vrchat_process_name"]
    return cfg


def osc_first_value(payload: bytes) -> float | None:
    """OSC メッセージの最初の引数を float で返す(f / i / d / T / F)。パーサを通さず直接読む。"""
    try:
        end = payload.index(b"\0")
        pos = (end + 4) & ~3
        tags_end = payload.index(b"\0", pos)
        if payload[pos:pos + 1] != b"," or tags_end - pos < 2:
            return None
        tag = payload[pos + 1:pos + 2]
        arg = (tags_end + 4) & ~3
        if tag == b"f":
            return struct.unpack(">f", payload[arg:arg + 4])[0]
        if tag == b"i":
            return float(struct.unpack(">i", payload[arg:arg + 4])[0])
        if tag == b"d":
            return struct.unpack(">d", payload[arg:arg + 8])[0]
        if tag == b"T":
            return 1.0
        if tag == b"F":
            return 0.0
    except (ValueError, struct.error):
        pass
    return None


def osc_float_message(address: str, value: float) -> bytes:
    def pad(b: bytes) -> bytes:
        b += b"\0"
        return b + b"\0" * (-len(b) % 4)
    return pad(address.encode("utf-8")) + pad(b",f") + struct.pack(">f", value)
