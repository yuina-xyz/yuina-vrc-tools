"""Link Dispatcher(doc_v2/core/03_link_dispatcher.md)と流量カウンタ(09_statistics.md)。

- 受信スレッドは1本。全プラグインのリンクチャネルを `wait()` で多重待機する。
- 購読プラグインごとに有界キュー(256件, drop-oldest)+専用送信スレッドを持つ。
- ホットパスで行うのは、キャッシュ引き・キューへの追加・カウンタのインクリメントだけ。
  ルーティング判定・宣言チェックは (送信元, トピック) の初回にだけ行い、結果をキャッシュする。
"""

from __future__ import annotations

import threading
from collections import deque
from multiprocessing import Pipe
from multiprocessing.connection import wait

from . import topics

QUEUE_DEPTH = 256
DRAIN_MAX = 256                     # 受信スレッドが1つの接続から続けて読む最大件数


class Counters:
    __slots__ = ("sent", "recv", "dropped", "oversize")

    def __init__(self) -> None:
        self.sent = self.recv = self.dropped = self.oversize = 0

    def reset(self) -> None:
        self.sent = self.recv = self.dropped = self.oversize = 0


class SubscriberQueue:
    """1プラグイン分の送信キューと送信スレッド。詰まっても他へ影響しない。"""

    def __init__(self, pid: str, conn, counters: Counters, depth: int = QUEUE_DEPTH) -> None:
        self.pid = pid
        self.conn = conn
        self.counters = counters
        self.q: deque = deque(maxlen=depth)
        self.depth = depth
        self.event = threading.Event()
        self.closed = False
        self.thread = threading.Thread(target=self._run, name=f"link-send-{pid}", daemon=True)
        self.thread.start()

    def put(self, envelope: bytes) -> None:
        if len(self.q) == self.depth:
            self.counters.dropped += 1      # deque(maxlen) が最古を捨てる
        self.q.append(envelope)
        self.counters.recv += 1
        self.event.set()

    def close(self) -> None:
        self.closed = True
        self.event.set()

    def _run(self) -> None:
        q, send = self.q, self.conn.send_bytes
        while not self.closed:
            self.event.wait()
            self.event.clear()
            while q and not self.closed:
                try:
                    send(q.popleft())
                except IndexError:
                    break
                except (OSError, EOFError, ValueError):
                    self.closed = True
                    return


class LinkDispatcher:
    def __init__(self, log, on_disconnect=None) -> None:
        self.log = log
        self.on_disconnect = on_disconnect          # (pid) -> None。受信スレッドから呼ばれる
        self.counters: dict[str, Counters] = {}
        self._conns: dict[str, object] = {}
        self._senders: dict[str, SubscriberQueue] = {}
        self._prefix: dict[str, bytes] = {}
        self._routes: tuple[dict, list] = ({}, [])   # exact: {topic: (pid, ...)}, prefixes: [(prefix, pid)]
        self._publish_scope: dict[str, list[str]] = {}
        self._cache: dict = {}
        self._pending_close: list = []
        self._lock = threading.Lock()
        self._wake_r, self._wake_w = Pipe(duplex=False)
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="link-recv", daemon=True)
        self._thread.start()
        log.core("INFO", "link", "dispatcher started")

    # ---- 管理(Process Manager から呼ぶ) ----
    def counter(self, pid: str) -> Counters:
        c = self.counters.get(pid)
        if c is None:
            c = self.counters[pid] = Counters()
        return c

    def attach(self, pid: str, conn) -> None:
        with self._lock:
            old = self._conns.pop(pid, None)
            if old is not None:
                self._pending_close.append(old)
            prev = self._senders.pop(pid, None)
            if prev:
                prev.close()
            self._conns = {**self._conns, pid: conn}
            self._senders = {**self._senders, pid: SubscriberQueue(pid, conn, self.counter(pid))}
            self._prefix[pid] = bytes([len(pid.encode())]) + pid.encode()
            self._cache = {}
        self._wake()

    def detach(self, pid: str) -> None:
        with self._lock:
            conn = self._conns.get(pid)
            if conn is None:
                return
            self._conns = {k: v for k, v in self._conns.items() if k != pid}
            sender = self._senders.get(pid)
            self._senders = {k: v for k, v in self._senders.items() if k != pid}
            self._pending_close.append(conn)
            self._cache = {}
        if sender:
            sender.close()
        self._wake()

    def connected(self, pid: str) -> bool:
        return pid in self._conns

    def set_routes(self, subscriptions: dict[str, list[str]], publish_scope: dict[str, list[str]]) -> None:
        """subscribe 宣言からルーティングテーブルを作り直す(宣言のみ。接続状態は配送時に見る)。"""
        exact: dict[bytes, list[str]] = {}
        prefixes: list[tuple[bytes, str]] = []
        for pid, pats in subscriptions.items():
            for pat in pats:
                if topics.is_pattern(pat):
                    prefixes.append((topics.prefix_of(pat).encode(), pid))
                else:
                    exact.setdefault(pat.encode(), []).append(pid)
        with self._lock:
            self._routes = ({k: tuple(v) for k, v in exact.items()}, prefixes)
            self._publish_scope = {k: list(v) for k, v in publish_scope.items()}
            self._cache = {}

    def reset_counters(self) -> None:
        for c in self.counters.values():
            c.reset()

    def close(self) -> None:
        self._stop = True
        self._wake()

    # ---- 受信スレッド ----
    def _wake(self) -> None:
        try:
            self._wake_w.send_bytes(b"\0")
        except OSError:
            pass

    def _run(self) -> None:
        wake_r = self._wake_r
        while not self._stop:
            conns = self._conns
            by_conn = {c: pid for pid, c in conns.items()}
            try:
                ready = wait([wake_r, *by_conn])
            except OSError:
                ready = [wake_r]
            for obj in ready:
                if obj is wake_r:
                    while wake_r.poll():
                        wake_r.recv_bytes()
                    self._close_pending()
                    continue
                pid = by_conn.get(obj)
                if pid is None or self._conns.get(pid) is not obj:
                    continue
                try:
                    # 届いている分はまとめて読む。1件ごとに wait() へ戻ると、GUI スレッドとの GIL の
                    # 受け渡しで1件ずつ待たされ、流量が多いときに受信が追いつかなくなる。
                    # 他の接続を待たせないよう、1回に読む数は DRAIN_MAX までにする
                    for _ in range(DRAIN_MAX):
                        self._route(pid, obj.recv_bytes())
                        if self._conns.get(pid) is not obj or not obj.poll():
                            break
                except (EOFError, OSError):
                    self.detach(pid)
                    if self.on_disconnect:
                        self.on_disconnect(pid)
                    continue

    def _close_pending(self) -> None:
        with self._lock:
            pending, self._pending_close = self._pending_close, []
        for c in pending:
            try:
                c.close()
            except OSError:
                pass

    def _route(self, pid: str, raw: bytes) -> None:
        counters = self.counters[pid]
        counters.sent += 1
        if not raw:
            return
        n = raw[0]
        if len(raw) < 1 + n or n == 0:
            self.log.once(("malformed", pid), "WARN", "link", f"plugin '{pid}' sent a malformed envelope")
            return
        topic = raw[1:1 + n]
        if len(raw) - 1 - n > topics.MAX_PAYLOAD_BYTES:
            counters.oversize += 1
            self.log.once(("oversize", pid, topic), "WARN", "link",
                          f"[link.payload_too_large] plugin '{pid}' payload on '{topic.decode(errors='replace')}' "
                          f"is {len(raw) - 1 - n} bytes; dropped")
            return
        key = (pid, topic)
        cache = self._cache
        targets = cache.get(key)
        if targets is None and key not in cache:
            targets = self._resolve(pid, topic)
            cache[key] = targets
        if targets:
            envelope = self._prefix[pid] + raw
            for q in targets:
                q.put(envelope)

    def _resolve(self, pid: str, topic: bytes):
        name = topic.decode("utf-8", errors="replace")
        if topic.startswith(b"system."):
            self.log.once(("reserved", pid, topic), "WARN", "link",
                          f"[link.reserved_topic] plugin '{pid}' published to reserved topic '{name}'; dropped")
            return None
        scope = self._publish_scope.get(pid, [])
        if not any(topics.publish_matches(name, pat) for pat in scope):
            self.log.once(("undeclared", pid, topic), "WARN", "link",
                          f"[link.undeclared_topic] plugin '{pid}' published undeclared topic '{name}'")
        exact, prefixes = self._routes
        found = set(exact.get(topic, ()))
        found.update(sub for prefix, sub in prefixes if topic.startswith(prefix))
        found.discard(pid)                              # 自己配送はしない(§3.2)
        senders = self._senders
        return tuple(senders[s] for s in sorted(found) if s in senders)
