"""トピック名・パターンの検証と照合。

文法 ...... doc_v2/plugin/05_topic_naming/README.md §1
パターン .. doc_v2/core/03_link_dispatcher.md §3.1
ピア照合 .. doc_v2/core/04_port_registry.md §4.1
"""

from __future__ import annotations

import re

KINDS = ("axis", "button", "vector", "state", "event", "cmd", "osc", "stream", "opaque")
MAX_TOPIC_BYTES = 255
MAX_PAYLOAD_BYTES = 1024 * 1024
_SEGMENT = re.compile(r"^[a-z0-9_]{1,64}$")
_OSC_OUT = re.compile(r"^osc\.out\.([a-z0-9_]{1,64})(/.*)?$")
_OSC_IN = re.compile(r"^osc\.in\.([a-z0-9_]{1,64})$")


def is_pattern(topic: str) -> bool:
    return topic.endswith("*")


def prefix_of(topic: str) -> str:
    return topic[:-1] if topic.endswith("*") else topic


def pattern_error(pattern: str) -> str | None:
    """パターンとして不正なら理由を返す。`*` は末尾かつ `.` / `/` の直後にのみ置ける。"""
    if pattern == "*":
        return "subscribing to everything ('*') is not allowed"
    if "*" in pattern[:-1]:
        return "'*' may only appear at the end"
    if pattern.endswith("*") and pattern[-2:-1] not in (".", "/"):
        return "'*' must follow '.' or '/'"
    return None


def topic_error(topic: str, allow_pattern: bool) -> str | None:
    """トピック(またはパターン)の文法違反を返す。問題なければ None。"""
    if not isinstance(topic, str) or not topic:
        return "empty topic"
    if len(topic.encode("utf-8")) > MAX_TOPIC_BYTES:
        return "longer than 255 bytes"
    if is_pattern(topic):
        if not allow_pattern:
            return "patterns are not allowed here"
        err = pattern_error(topic)
        if err:
            return err
    body = prefix_of(topic).rstrip("./")

    # OSC: osc.out.<domain>/<アドレス>(アドレス部は検証しない)/ osc.in.<domain>
    if body.startswith("osc."):
        if _OSC_OUT.match(body) or _OSC_IN.match(body):
            return None
        if is_pattern(topic) and body in ("osc", "osc.out", "osc.in"):
            return None
        return "invalid osc topic"

    segs = body.split(".")
    if not all(_SEGMENT.match(s) for s in segs):
        return "segments must match [a-z0-9_]{1,64}"
    if segs[0] == "system":
        return None if len(segs) >= 2 else "invalid system topic"
    if segs[0] not in KINDS:
        return f"unknown kind '{segs[0]}'"
    if len(segs) >= 2 and segs[1] not in ("out", "in"):
        return "second segment must be 'out' or 'in'"
    if not is_pattern(topic) and len(segs) < 4:
        return "expected <kind>.<direction>.<domain>.<name>"
    if len(segs) > 5:
        return "too many segments"
    return None


def domain_of(topic: str) -> str | None:
    body = prefix_of(topic)
    m = _OSC_OUT.match(body.rstrip("/")) or _OSC_IN.match(body)
    if m:
        return m.group(1)
    segs = body.split(".")
    return segs[2] if len(segs) >= 4 or (len(segs) == 3 and not body.endswith(".")) else None


def publish_matches(topic: bytes | str, pattern: str) -> bool:
    """配送用の照合。`*` を除いた前置部分のバイト列前方一致でしかない。"""
    if isinstance(topic, bytes):
        topic = topic.decode("utf-8", errors="replace")
    if is_pattern(pattern):
        return topic.startswith(prefix_of(pattern))
    return topic == pattern


def ports_connect(pub: str, sub: str) -> bool:
    """publish ポートと subscribe ポートが接続しているとみなすか(§4.1)。"""
    pp, sp = is_pattern(pub), is_pattern(sub)
    if not pp and not sp:
        return pub == sub
    if sp and not pp:
        return pub.startswith(prefix_of(sub))
    a, b = prefix_of(pub), prefix_of(sub)
    if pp and not sp:
        return b.startswith(a)
    return a.startswith(b) or b.startswith(a)


def within(pattern_or_topic: str, scope: str) -> bool:
    """runtime の宣言が manifest の宣言範囲内か(04_port_registry.md §3.1)。"""
    if is_pattern(scope):
        return prefix_of(pattern_or_topic).startswith(prefix_of(scope)) and \
            (is_pattern(pattern_or_topic) or pattern_or_topic != prefix_of(scope))
    return pattern_or_topic == scope
