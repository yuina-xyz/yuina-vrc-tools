"""OSC転送の設定の検証(doc_v2/standard_plugins/osc_forward/behaviour.md §4・§6)。"""

from __future__ import annotations

import re
import uuid

BINDS = ("127.0.0.1", "0.0.0.0")
LOOPBACK_NAMES = ("localhost", "0.0.0.0", "::1")
_HOST = re.compile(r"^[A-Za-z0-9.\-:]{1,253}$")


def _port(value) -> int | None:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return None
    return v if 1 <= v <= 65535 else None


def is_local(host: str) -> bool:
    h = host.strip().lower()
    return h in LOOPBACK_NAMES or h.startswith("127.")


def _id(value) -> str:
    text = str(value or "")
    return text if re.match(r"^[a-z0-9]{1,16}$", text) else uuid.uuid4().hex[:8]


def normalize(data: dict) -> dict:
    """形だけを整える(値の妥当性は validate で見る)。"""
    data = data if isinstance(data, dict) else {}
    inputs, outputs = [], []
    for e in data.get("inputs") or []:
        if isinstance(e, dict):
            inputs.append({"id": _id(e.get("id")), "name": str(e.get("name") or "")[:64],
                           "enabled": bool(e.get("enabled", True)),
                           "bind": e.get("bind") if e.get("bind") in BINDS else "127.0.0.1",
                           "port": _port(e.get("port")) or 0})
    for e in data.get("outputs") or []:
        if isinstance(e, dict):
            outputs.append({"id": _id(e.get("id")), "name": str(e.get("name") or "")[:64],
                            "enabled": bool(e.get("enabled", True)),
                            "host": str(e.get("host") or "").strip()[:253], "port": _port(e.get("port")) or 0,
                            "from_vrchat": bool(e.get("from_vrchat", True)),
                            "to_vrchat": bool(e.get("to_vrchat", True))})
    return {"schema_version": 1, "inputs": inputs, "outputs": outputs}


def validate(cfg: dict, bridge_ports: tuple[int, ...]) -> dict[str, str]:
    """行IDごとのエラー(メッセージキー)。無効にしている行も検証する。"""
    errors: dict[str, str] = {}
    listen = {}
    for e in cfg["inputs"]:
        if not e["port"]:
            errors[e["id"]] = "error.port_range"
        elif e["port"] in bridge_ports:
            errors[e["id"]] = "error.bridge_port"
        elif e["port"] in listen:
            errors[e["id"]] = "error.port_duplicate"
        else:
            listen[e["port"]] = e["id"]
    for e in cfg["outputs"]:
        if not e["host"] or not _HOST.match(e["host"]):
            errors[e["id"]] = "error.host"
        elif not e["port"]:
            errors[e["id"]] = "error.port_range"
        elif not (e["from_vrchat"] or e["to_vrchat"]):
            errors[e["id"]] = "error.no_source"
        elif is_local(e["host"]) and (e["port"] in listen or e["port"] in bridge_ports):
            errors[e["id"]] = "error.loop"                  # 自分の受信口・OSCブリッジへ戻すと循環する
    return errors


def subscriptions(cfg: dict) -> list[dict]:
    """有効な送信先が必要とする分だけ購読する。"""
    active = [e for e in cfg["outputs"] if e["enabled"]]
    subs = []
    if any(e["from_vrchat"] for e in active):
        subs.append({"topic": "osc.out.vrc/*", "kind": "osc"})
    if any(e["to_vrchat"] for e in active):
        subs.append({"topic": "osc.in.vrc", "kind": "osc"})
    return subs
