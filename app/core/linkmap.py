"""連携マップの表示行を組み立てる(doc_v2/core/13_ui_core_panel/plugins_tab.md §1.3)。

動的なポートは manifest の宣言範囲ごとに1行へまとめる。OSCブリッジのように実行時のポートが
アドレスの数だけ増えるプラグインでも、行数が増えすぎないようにするため。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import topics

EXPAND_MAX = 8          # 宣言範囲に含まれる実際のポートがこの件数以下なら、まとめ行の下に1件ずつ並べる


@dataclass
class PeerSum:
    pid: str
    count: int          # 相手と繋がっているポートの件数(まとめ行)/ 相手側で一致したポートの件数(個別行)
    running: bool


@dataclass
class MapRow:
    port: object                        # manifest.Port
    state: str                          # "connected" | "idle" | "missing"
    peers: list[PeerSum]
    group: bool = False                 # 宣言範囲のまとめ行か
    count: int | None = None            # まとめ行: 実際のポートの件数。停止中などで分からなければ None
    children: list["MapRow"] = field(default_factory=list)


def _state_of(peers: list[PeerSum]) -> str:
    if any(p.running for p in peers):
        return "connected"
    return "idle" if peers else "missing"


def build(manifest_ports: list, rows: list, has_runtime: bool) -> list[MapRow]:
    """rows はスナップショットの (port, state, [(pid, count, running)])。manifest の宣言順に並べる。"""
    static: dict[tuple, MapRow] = {}
    base: dict[tuple, MapRow] = {}
    scopes = [p for p in manifest_ports if p.dynamic]
    members: dict[tuple, list[MapRow]] = {(p.direction, p.topic): [] for p in scopes}
    for port, state, peers in rows:
        r = MapRow(port, state, [PeerSum(*x) for x in peers])
        key = (port.direction, port.topic)
        if port.source == "manifest":
            (base if port.dynamic else static)[key] = r
            continue
        scope = next((s for s in scopes if s.direction == port.direction and topics.within(port.topic, s.topic)), None)
        if scope is not None:
            members[(scope.direction, scope.topic)].append(r)

    out: list[MapRow] = []
    for p in manifest_ports:
        key = (p.direction, p.topic)
        if not p.dynamic:
            if key in static:
                out.append(static[key])
            continue
        found = members.get(key, [])
        if not has_runtime:
            b = base.get(key)
            out.append(MapRow(p, b.state if b else "missing", b.peers if b else [], group=True))
            continue
        agg: dict[str, PeerSum] = {}
        for r in found:
            for peer in r.peers:
                s = agg.setdefault(peer.pid, PeerSum(peer.pid, 0, peer.running))
                s.count += 1
        peers = list(agg.values())
        group = MapRow(p, _state_of(peers), peers, group=True, count=len(found))
        if len(found) <= EXPAND_MAX:
            group.children = sorted(found, key=lambda r: r.port.topic)
        out.append(group)
    return out
