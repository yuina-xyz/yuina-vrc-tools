"""Port Registry(doc_v2/core/04_port_registry.md)。

manifest の宣言(停止中のプラグインも含む)と、稼働中プラグインの runtime 宣言(`ports`)を集約し、
ルーティング表・ピア検出・警告・`link_status`・`catalog` の材料を作る。Process Manager のスレッドからのみ使う。
"""

from __future__ import annotations

from dataclasses import dataclass

from . import topics
from .localization import Msg
from .manifest import Manifest, Port, port_from_runtime


@dataclass
class Peer:
    pid: str
    count: int
    running: bool


class Registry:
    def __init__(self) -> None:
        self.manifests: dict[str, Manifest] = {}
        self.runtime: dict[str, list[Port]] = {}
        self.running: set[str] = set()
        self.revision = 0

    # ---- 入力 ----
    def set_manifests(self, manifests: dict[str, Manifest]) -> None:
        self.manifests = {pid: m for pid, m in manifests.items() if m.loaded}
        self.runtime = {pid: v for pid, v in self.runtime.items() if pid in self.manifests}
        self.revision += 1

    def set_running(self, pid: str, running: bool) -> None:
        before = pid in self.running
        if running:
            self.running.add(pid)
        else:
            self.running.discard(pid)
            self.runtime.pop(pid, None)
        if before != running:
            self.revision += 1

    def set_runtime(self, pid: str, publish: list, subscribe: list) -> list[str]:
        """runtime ポート集合を丸ごと置き換える。宣言範囲外は拒否してトピック名を返す。"""
        m = self.manifests.get(pid)
        if m is None:
            return []
        accepted: list[Port] = []
        rejected: list[str] = []
        for direction, raws in (("publish", publish), ("subscribe", subscribe)):
            scope = [p.topic for p in m.ports if p.direction == direction]
            for raw in raws or []:
                port = port_from_runtime(direction, raw)
                if port is None:
                    rejected.append(str(raw.get("topic") if isinstance(raw, dict) else raw))
                elif any(topics.within(port.topic, s) for s in scope):
                    accepted.append(port)
                else:
                    rejected.append(port.topic)
        self.runtime[pid] = accepted
        self.revision += 1
        return rejected

    # ---- 参照 ----
    def effective_ports(self, pid: str) -> list[Port]:
        """manifest の非動的ポート + (runtime を受け取っていればそれ、無ければ manifest の動的ポート)。"""
        m = self.manifests.get(pid)
        if m is None:
            return []
        rt = self.runtime.get(pid) if pid in self.running else None
        if rt is None:
            return list(m.ports)
        return [p for p in m.ports if not p.dynamic] + rt

    def dynamic_scopes(self, pid: str) -> list[str]:
        m = self.manifests.get(pid)
        return [p.topic for p in m.ports if p.dynamic] if m else []

    def subscriptions(self) -> dict[str, list[str]]:
        return {pid: [p.topic for p in self.effective_ports(pid) if p.direction == "subscribe"]
                for pid in self.running}

    def publish_scopes(self) -> dict[str, list[str]]:
        return {pid: [p.topic for p in m.ports if p.direction == "publish"] +
                [p.topic for p in self.runtime.get(pid, []) if p.direction == "publish"]
                for pid, m in self.manifests.items()}

    def peers(self, pid: str, port: Port) -> tuple[str, list[Peer]]:
        found: list[Peer] = []
        for other in self.manifests:
            if other == pid:
                continue            # 同一プラグイン内はマッチさせない
            n = 0
            for q in self.effective_ports(other):
                if q.direction == port.direction:
                    continue
                pub, sub = (port, q) if port.direction == "publish" else (q, port)
                if topics.ports_connect(pub.topic, sub.topic):
                    n += 1
            if n:
                found.append(Peer(other, n, other in self.running))
        if any(p.running for p in found):
            return "connected", found
        return ("idle" if found else "missing"), found

    def link_status(self, pid: str) -> dict:
        out = {"type": "link_status", "publish": {}, "subscribe": {}}
        for port in self.effective_ports(pid):
            state, peers = self.peers(pid, port)
            out[port.direction][port.topic] = {"peers": sum(1 for p in peers if p.running), "state": state}
        return out

    def notices(self, pid: str, name_of) -> list[Msg]:
        """稼働中のプラグインについて、相手不在・依存プラグイン未起動の通知理由を返す(§5)。"""
        if pid not in self.running:
            return []
        out: list[Msg] = []
        for port in self.effective_ports(pid):
            if port.expect_peer != "warn":
                continue
            state, peers = self.peers(pid, port)
            if state == "connected":
                continue
            pub = port.direction == "publish"
            if state == "missing":
                out.append(Msg.of("link.peer_missing_publish" if pub else "link.peer_missing_subscribe",
                                  topic=port.topic))
            else:
                names = ", ".join(name_of(p.pid) for p in peers)
                out.append(Msg.of("link.peer_stopped_publish" if pub else "link.peer_stopped_subscribe", name=names))
        m = self.manifests[pid]
        for req in m.requires_plugins:
            if req not in self.running:
                out.append(Msg.of("plugin.required_not_running", name=name_of(req) if req in self.manifests else req))
        return out

    def catalog(self, requester: str, pick, name_of, kinds=None, direction=None) -> list[dict]:
        rows = []
        for pid in self.manifests:
            if pid == requester:
                continue
            for p in self.effective_ports(pid):
                if kinds and p.kind not in kinds:
                    continue
                if direction and p.direction != direction:
                    continue
                label = pick(p.label, p.label_i18n) if p.source == "manifest" else p.label
                rows.append({
                    "plugin_id": pid, "plugin_name": name_of(pid), "running": pid in self.running,
                    "direction": p.direction, "topic": p.topic, "kind": p.kind,
                    "label": label or p.topic, "unit": p.unit, "range": p.range, "dims": p.dims,
                    "rate_hz": p.rate_hz, "dynamic": p.dynamic,
                    "description": pick(p.description, p.description_i18n) if p.source == "manifest" else p.description,
                })
        return rows
