"""Process Manager(doc_v2/core/02_process_lifecycle.md)。

スレッド構成(01_architecture.md §3):
- 管理スレッド(Control I/O)1本 ... コントロールチャネルの送受信・ハートビート・タイムアウト・再起動・
  ポートレジストリの更新。状態はすべてこのスレッドだけが書き換える。
- 準備ワーカー ...................... 起動操作のたびに使い捨て。venv 準備・パイプ待ち受け・プロセス起動。
- プロセス監視スレッド 1本 .......... 終了を検知して管理スレッドへ知らせる。

GUI へは `snapshot`(不変の dict)を定期的に差し替えて渡す。GUI はそれをポーリングで読むだけ。
GUI からの操作は `call()` でキューに積み、管理スレッドで実行する。
"""

from __future__ import annotations

import os
import queue
import secrets
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from multiprocessing import AuthenticationError, Pipe
from multiprocessing.connection import Client, Listener, wait
from pathlib import Path

from . import deps, guard, paths
from .link import LinkDispatcher
from .localization import Msg
from .manifest import Manifest, is_custom, load as load_manifest
from .registry import Registry
from .winproc import KillOnCloseJob, kill_tree

HELLO_TIMEOUT_MS = 5000
LINK_TIMEOUT_MS = 8000
UI_READY_TIMEOUT_MS = 15000
MAX_RESTARTS = 5
STABLE_RESET_SEC = 300
BACKOFF_CAP_SEC = 30
DEBOUNCE_SEC = 0.5
DROP_WINDOW_SEC = 5
PERMISSION_CATEGORIES = ("links.publish", "links.subscribe", "links.discovery", "external_programs")
BADGE_KINDS = ("message", "generic")
BLOCK_ERRORS = ("update.tool_blocked", "update.tool_expired", "update.tool_retired")
NOTICE_LEVELS = ("normal", "info", "success", "warn", "error", "live", "count")   # plugin/03_control_channel/to_core.md §1
NOTICE_MAX = 10
TOOL_REQUEST_MAX = 50                         # プラグインから届いた「本体での扱い」の変更要求の保持上限
MEDIA_KINDS = ("audio", "screen", "mic", "stream")   # 表示順。plugin/03_control_channel/to_core.md §1 `media`
DROP_MAX = 20                                # webview へ一度に落とせるファイル・フォルダの上限(plugin/03_control_channel/to_plugin.md §1 files_dropped)
FLOOD_RATE = 5000                            # 上流(件/秒)がこれを超える状態が
FLOOD_SEC = 5                                # この秒数続いたら異常とみなして強制終了する(09_statistics.md §6)
SHUTDOWN_WAVE_SEC = 1.0                      # 本体終了時、中継役(shutdown_last)を止めるまでに他を待つ上限(§5.1)


@dataclass
class Plugin:
    manifest: Manifest
    state: str = "idle"                     # idle | starting | running | error
    gen: int = 0
    phase: Msg | None = None
    error: Msg | None = None
    error_detail: str = ""
    plugin_warn: str | None = None
    activity: dict | None = None             # {"label", "stale"} — 02_process_lifecycle.md §2.3
    badge: dict | None = None                # {"kind", "count", "label"}
    plugin_notices: list = field(default_factory=list)   # [{"text", "level"}] — プラグインが丸ごと置き換える
    media: list = field(default_factory=list)            # [{"kind", "muted", "label"}] — プラグインが丸ごと置き換える
    last_log: str | None = None
    proc: subprocess.Popen | None = None
    child_pid: int | None = None
    ctrl: object | None = None
    link_connected: bool = False
    hello: bool = False
    ui_ready: bool = False
    ui_url: str | None = None
    spawned_at: float | None = None
    running_since: float | None = None
    last_pong: float = 0.0
    last_pong_wall: float | None = None
    next_ping: float = 0.0
    ping_seq: int = 0
    stopping: bool = False
    stop_deadline: float | None = None
    bye: bool = False
    expect_exit: bool = False
    attempts: int = 0
    restart_at: float | None = None
    pipes: tuple | None = None               # (ctrl_addr, link_addr, authkey) — accept 待ちを解くため
    notices: list = field(default_factory=list)
    drop_hist: deque = field(default_factory=lambda: deque(maxlen=64))
    dropping: int = 0
    sent_prev: int | None = None
    sent_rate: float = 0.0
    flood_count: int = 0
    catalog_watch: dict | None = None
    catalog_sent_rev: int = -1
    link_status_sent: dict | None = None
    tool_settings_sent: dict | None = None
    pending_manifest: Manifest | None = None

    @property
    def pid(self) -> str:
        return self.manifest.id

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None


class ProcessManager:
    def __init__(self, log, localizer, theme: str, lang: str) -> None:
        self.log = log
        self.i18n = localizer
        self.theme = theme
        self.lang = lang
        self.plugins: dict[str, Plugin] = {}
        self.registry = Registry()
        self.link = LinkDispatcher(log, on_disconnect=lambda pid: self.call(self._on_link_lost, pid))
        self.job = KillOnCloseJob()
        # 使用停止と古い版の期限(core/16_updater.md §5)。(id, 版) -> (文言, 理由の文) か None。起動時に main が決め、
        # 使っている間は変えない
        self.block_rule = lambda pid, version: None
        self.guard: guard.ToolGuard | None = None    # 起動してよいかの確認。main が入れる。開発環境では None のまま
        self._held: set[str] = set()             # 入れ替え中のプラグイン。終わるまで起動させない
        self.last_scan: float | None = None
        self.last_scan_count = 0
        self.snapshot: dict = {"plugins": {}, "linkmap": {}, "scan_seq": 0, "last_scan": None, "scan_count": 0,
                               "questions": [], "tool_requests": []}
        self._linkmap: dict = {}                 # 連携マップ。ポートの構成が変わったとき(registry.revision)だけ作り直す
        self._linkmap_rev = -1
        self.catalog_rev = 0
        # 「本体での扱い」(一覧に表示・自動起動・位置)。GUI から届いた最新の値と文言を保ち、稼働中のプラグインへ送る
        self.tool_settings: dict[str, dict] = {}
        self.tool_labels: dict = {}
        self._tool_requests: list[dict] = []     # プラグインから届いた変更の要求(GUI が処理して ack する)
        self._tool_req_seq = 0
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._wake_r, self._wake_w = Pipe(duplex=False)
        self._stop = False
        self._registry_dirty = False
        self._derived_due: float | None = None
        self._force_catalog = False
        self._scan_seq = 0
        self._questions: dict[int, dict] = {}
        self._question_seq = 0
        self._question_lock = threading.Lock()
        self._next_drop_sample = 0.0
        self._next_counter_log = time.monotonic() + 60
        self._watch: list = []
        self._watch_lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="control-io", daemon=True)
        self._monitor = threading.Thread(target=self._monitor_run, name="process-monitor", daemon=True)
        self._thread.start()
        self._monitor.start()

    # =====================================================================
    # GUI から呼ぶ API(どれもキューへ積むだけで即座に戻る)
    # =====================================================================
    def call(self, fn, *args) -> None:
        self._queue.put((fn, args))
        try:
            self._wake_w.send_bytes(b"\0")
        except OSError:
            pass

    def scan(self) -> None:
        self.call(self._scan)

    def start(self, pid: str) -> None:
        self.call(self._user_start, pid)

    def stop(self, pid: str) -> None:
        self.call(self._user_stop, pid)

    def set_theme(self, theme: str) -> None:
        self.call(self._broadcast_setting, "theme", theme)

    def set_language(self, lang: str) -> None:
        self.call(self._broadcast_setting, "lang", lang)

    def request_mute(self, pid: str, kind: str, muted: bool) -> None:
        self.call(self._request_mute, pid, kind, muted)

    def send_files_dropped(self, pid: str, paths: list[str], x: int = 0, y: int = 0) -> None:
        self.call(self._send_files_dropped, pid, list(paths), int(x), int(y))

    def send_ui_geometry(self, pid: str, hwnd: int, origin: tuple, size: tuple) -> None:
        self.call(self._send_ui_geometry, pid, int(hwnd),
                  (int(origin[0]), int(origin[1])), (int(size[0]), int(size[1])))

    def set_tool_settings(self, values: dict, labels: dict) -> None:
        """「本体での扱い」の現在値をプラグインへ伝える(plugin/03_control_channel/to_plugin.md §1 の tool_settings)。"""
        self.call(self._set_tool_settings, values, labels)

    def ack_tool_requests(self, last_id: int) -> None:
        self.call(self._ack_tool_requests, last_id)

    def reset_counters(self) -> None:
        self.link.reset_counters()
        self.log.core("INFO", "link", "counters reset")

    def delete_plugin(self, pid: str, complete: bool) -> None:
        self.call(self._delete, pid, complete)

    def clear_cache(self, pid: str) -> None:
        self.call(self._clear_cache, pid)

    def reinstall_deps(self, pid: str) -> None:
        self.call(self._reinstall, pid)

    def replace_plugin(self, pid: str, work, on_done) -> None:
        """止めてから work() で中身を入れ替え、読み直して、動いていたら起動し直す。

        work と on_done(成功なら None、失敗なら例外)はワーカースレッドで呼ぶ。
        """
        self.call(self._replace, pid, work, on_done)

    def answer(self, qid: int, value: bool) -> None:
        q = self._questions.get(qid)
        if q:
            q["answer"] = value
            q["event"].set()

    def shutdown_all(self, timeout: float = 10.0) -> None:
        """本体終了時の停止シーケンス。全プラグインが終わるか timeout まで待つ(GUI スレッドから呼ぶ)。"""
        done = threading.Event()
        self.call(self._shutdown_all, done)
        done.wait(timeout)
        self._stop = True
        self.link.close()

    # =====================================================================
    # 管理スレッド
    # =====================================================================
    def _run(self) -> None:
        last_snapshot = 0.0
        while not self._stop:
            ctrl = {p.ctrl: p for p in self.plugins.values() if p.ctrl is not None}
            try:
                ready = wait([self._wake_r, *ctrl], timeout=0.05)
            except OSError:
                ready = []
            for obj in ready:
                if obj is self._wake_r:
                    while self._wake_r.poll():
                        self._wake_r.recv_bytes()
                    continue
                p = ctrl.get(obj)
                if p is None or p.ctrl is not obj:
                    continue
                try:
                    while p.ctrl is obj and obj.poll():
                        self._on_control(p, obj.recv())
                except (EOFError, OSError):
                    self._on_ctrl_lost(p)
            while True:
                try:
                    fn, args = self._queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn(*args)
                except Exception as e:  # noqa: BLE001 管理スレッドを落とさない
                    self.log.core("ERROR", "process", f"internal error in {getattr(fn, '__name__', fn)}: {e!r}")
            now = time.monotonic()
            self._tick(now)
            if now - last_snapshot >= 0.1:
                last_snapshot = now
                self._publish_snapshot()

    def _monitor_run(self) -> None:
        while not self._stop:
            with self._watch_lock:
                items = list(self._watch)
            for entry in items:
                pid, proc = entry
                code = proc.poll()
                if code is not None:
                    with self._watch_lock:
                        if entry in self._watch:
                            self._watch.remove(entry)
                    self.call(self._on_exit, pid, proc, code)
            time.sleep(0.1)

    # ---- スキャン ----
    def _scan(self) -> None:
        paths.PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
        known = _load_known_domains()
        found: dict[str, Manifest] = {}
        for d in sorted(paths.PLUGINS_DIR.iterdir()):
            if d.is_dir() and not d.name.startswith((".", "_")) and not d.name.endswith((".new", ".old")):
                m = found[d.name] = load_manifest(d, self.log, known)
                if self.guard is not None and m.error is None and (error := self.guard.name_error(d.name)):
                    m.error = error
                    self.log.core("ERROR", "registry", f"plugin folder '{d.name}' is not a distributed tool", error.id)
        for pid, m in found.items():
            p = self.plugins.get(pid)
            if p is None:
                self.plugins[pid] = Plugin(m)
                if m.error:
                    self.plugins[pid].state, self.plugins[pid].error = "error", m.error
            elif p.state in ("running", "starting") or p.alive:
                p.pending_manifest = m          # 稼働中は再読込の影響を受けない
            else:
                p.manifest = m
                if m.error:
                    p.state, p.error = "error", m.error
                elif p.error and p.error.id in (
                        "plugin.manifest_invalid", "plugin.id_invalid", "plugin.api_version_unsupported",
                        "plugin.dev_only", "plugin.core_too_old", *guard.ERRORS):
                    p.state, p.error, p.error_detail = "idle", None, ""
        for pid in list(self.plugins):
            if pid not in found and not self.plugins[pid].alive and self.plugins[pid].state != "starting":
                del self.plugins[pid]
        for p in self.plugins.values():
            self._apply_block(p)
        self.registry.set_manifests({pid: p.manifest for pid, p in self.plugins.items()})
        self.last_scan = time.time()
        self.last_scan_count = len(found)
        self._scan_seq += 1
        self._registry_changed()
        self.log.core("INFO", "registry", f"loaded {len(found)} plugins")

    def _apply_block(self, p: Plugin) -> bool:
        """使用停止か期限切れの版なら、動いていないものを赤にする。更新などで外れていたら戻す。"""
        if p.alive or p.manifest.error:
            return False
        reason = self.block_rule(p.pid, p.manifest.version)
        if reason is not None:
            p.state, p.phase, p.restart_at = "error", None, None
            p.error, p.error_detail = reason
            return True
        if p.error is not None and p.error.id in BLOCK_ERRORS:
            p.state, p.error, p.error_detail = "idle", None, ""
        return False

    # ---- 起動 ----
    def _user_start(self, pid: str) -> None:
        p = self.plugins.get(pid)
        if p is None or pid in self._held:
            return
        p.attempts = 0                              # 手動の起動で連続失敗カウンタを戻す
        self._start(p, restart=False)

    def _start(self, p: Plugin, restart: bool) -> None:
        if p.pending_manifest and not p.alive:
            p.manifest, p.pending_manifest = p.pending_manifest, None
            self.registry.set_manifests({k: v.manifest for k, v in self.plugins.items()})
        m = p.manifest
        if m.error:
            p.state, p.error = "error", m.error
            return
        if self._apply_block(p):
            return
        if p.alive:
            self._teardown(p, kill=True)
        p.gen += 1
        gen = p.gen
        p.state = "starting"
        p.phase = Msg.of("plugin.restarting", attempt=p.attempts) if restart else Msg.of("plugin.starting")
        p.error, p.error_detail, p.plugin_warn = None, "", None
        p.activity = p.badge = None                 # 新しいプロセスは前回の活動を引き継がない
        p.plugin_notices, p.media = [], []
        p.sent_prev, p.flood_count = None, 0
        p.hello = p.ui_ready = p.link_connected = p.bye = p.stopping = p.expect_exit = False
        p.ui_url = p.child_pid = p.spawned_at = p.running_since = p.restart_at = p.pipes = None
        p.catalog_watch, p.catalog_sent_rev, p.link_status_sent, p.tool_settings_sent = None, -1, None, None
        self.log.core("INFO", "process", f"plugin '{m.id}' starting", "plugin.restarting" if restart else "plugin.starting")
        threading.Thread(target=self._prepare_and_spawn, args=(p, gen), name=f"prepare-{m.id}", daemon=True).start()

    def _prepare_and_spawn(self, p: Plugin, gen: int) -> None:
        m = p.manifest
        cancelled = lambda: p.gen != gen  # noqa: E731
        listeners = []
        try:
            if self.guard is not None:
                self.guard.check(m, lambda content, changed: self._ask_custom(m, content, changed))
                if cancelled():
                    return
            deps.prepare(m, self.log, lambda msg: self.call(self._set_phase, p, gen, msg),
                         self._ask_consent, cancelled)
            if cancelled():
                return
            for d in (paths.data_dir(m.id), paths.cache_dir(m.id)):
                d.mkdir(parents=True, exist_ok=True)
            authkey = secrets.token_bytes(32)
            ctrl_addr = rf"\\.\pipe\vrctl_{m.id}_ctrl_{uuid.uuid4().hex[:8]}"
            link_addr = rf"\\.\pipe\vrctl_{m.id}_link_{uuid.uuid4().hex[:8]}" if m.has_links else None
            ctrl_l = Listener(ctrl_addr, family="AF_PIPE", authkey=authkey)
            listeners.append(ctrl_l)
            link_l = Listener(link_addr, family="AF_PIPE", authkey=authkey) if link_addr else None
            if link_l:
                listeners.append(link_l)
            values = {
                "control_addr": ctrl_addr, "authkey": authkey.hex(), "plugin_dir": str(m.dir),
                "data_dir": str(paths.data_dir(m.id)), "cache_dir": str(paths.cache_dir(m.id)),
                "theme": self.theme, "lang": self.lang, "plugin_id": m.id,
            }
            if link_addr:
                values["link_addr"] = link_addr
            argv = [str(deps.venv_python(m.id)), *(_render(a, values, self.log, m.id) for a in m.args)]
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")}
            env.update({f"LAUNCHER_{k.upper()}": v for k, v in values.items()})
            env["PYTHONIOENCODING"] = "utf-8"
            if cancelled():
                return
            proc = self.job.spawn(argv, env, str(m.dir))
            self.call(self._on_spawned, p, gen, proc, (ctrl_addr, link_addr, authkey))
            conn = ctrl_l.accept()
            if cancelled():
                conn.close()
                return
            self.call(self._on_ctrl_connected, p, gen, conn)
            if link_l:
                lconn = link_l.accept()
                if cancelled():
                    lconn.close()
                    return
                self.call(self._on_link_connected, p, gen, lconn)
        except deps.PrepareError as e:
            self.call(self._on_prepare_failed, p, gen, e.msg, e.detail)
        except FileNotFoundError as e:
            self.call(self._on_prepare_failed, p, gen, Msg.of("plugin.exec_not_found", exec=str(e.filename)), str(e))
        except (OSError, EOFError, AuthenticationError) as e:
            if not cancelled():
                self.call(self._on_prepare_failed, p, gen, Msg.of("plugin.exited_unexpectedly", code="-"), repr(e))
        finally:
            for lst in listeners:
                try:
                    lst.close()
                except OSError:
                    pass

    def _set_phase(self, p: Plugin, gen: int, msg: Msg) -> None:
        if p.gen == gen and p.state == "starting":
            p.phase = msg

    def _on_prepare_failed(self, p: Plugin, gen: int, msg: Msg, detail: str) -> None:
        if p.gen != gen:
            return
        self.log.core("ERROR", "process", f"plugin '{p.pid}': {detail}", msg.id)
        p.state, p.error, p.error_detail = "error", msg, detail
        p.phase = None
        if p.alive:
            self._teardown(p, kill=True)

    def _on_spawned(self, p: Plugin, gen: int, proc, pipes) -> None:
        if p.gen != gen:
            kill_tree(proc)
            _poke(pipes)
            return
        p.proc, p.pipes, p.spawned_at = proc, pipes, time.monotonic()
        with self._watch_lock:
            self._watch.append((p.pid, proc))
        self.log.core("INFO", "process", f"plugin '{p.pid}' spawned (pid {proc.pid})")

    def _on_ctrl_connected(self, p: Plugin, gen: int, conn) -> None:
        if p.gen != gen or p.state != "starting":
            conn.close()
            return
        p.ctrl = conn

    def _on_link_connected(self, p: Plugin, gen: int, conn) -> None:
        if p.gen != gen or p.state != "starting":
            conn.close()
            return
        p.link_connected = True
        self.link.attach(p.pid, conn)
        self.log.core("INFO", "link", f"plugin '{p.pid}' link channel connected")
        self._send(p, self.registry.link_status(p.pid))
        self._check_ready(p)

    def _check_ready(self, p: Plugin) -> None:
        m = p.manifest
        if p.state != "starting" or not p.hello:
            return
        if m.has_links and not p.link_connected:
            return
        if m.ui_mode == "webview" and not p.ui_ready:
            return
        now = time.monotonic()
        p.state, p.phase = "running", None
        p.running_since = p.last_pong = now
        p.last_pong_wall = time.time()
        p.next_ping = now + m.heartbeat_timeout_ms / 3000
        self.registry.set_running(p.pid, True)
        self._registry_changed()
        self.log.core("INFO", "process", f"plugin '{p.pid}' running")

    # ---- コントロールメッセージ ----
    def _send(self, p: Plugin, msg: dict) -> None:
        if p.ctrl is None:
            return
        try:
            p.ctrl.send(msg)
        except (OSError, EOFError, ValueError):
            self._on_ctrl_lost(p)

    def _on_control(self, p: Plugin, msg) -> None:
        if not isinstance(msg, dict):
            return
        t = msg.get("type")
        now = time.monotonic()
        if t == "pong":
            p.last_pong, p.last_pong_wall = now, time.time()
        elif t == "hello":
            if p.hello:
                return
            p.hello = True
            p.child_pid = msg.get("pid") if isinstance(msg.get("pid"), int) else None
            if p.manifest.ui_mode == "webview":
                url = (msg.get("ui") or {}).get("url", "")
                if isinstance(url, str) and url.startswith("http://127.0.0.1:"):
                    p.ui_url = url
                else:
                    self.log.core("WARN", "process", f"plugin '{p.pid}' sent an invalid ui.url: {url!r}")
            self._send(p, {"type": "permissions", "granted": list(PERMISSION_CATEGORIES), "denied": []})
            self._send_tool_settings(p)
            self.log.core("INFO", "process", f"plugin '{p.pid}' hello ({msg.get('name')} {msg.get('version')})")
            self._check_ready(p)
        elif t == "ui_ready":
            p.ui_ready = True
            self._check_ready(p)
        elif t == "status":
            state, detail = msg.get("state"), str(msg.get("detail", ""))
            if state == "ok":
                p.plugin_warn = None            # エラーからはユーザーの起動操作でのみ戻る(§2.1)
            elif state == "warn":
                p.plugin_warn = detail or "warn"
                self.log.write("WARN", p.pid, "-", detail)
            elif state == "error":
                p.state, p.error, p.error_detail = "error", Msg.text(detail or "error"), ""
                self.log.write("ERROR", p.pid, "-", detail)
        elif t == "activity":
            if not msg.get("active"):
                if p.activity:
                    self.log.write("INFO", p.pid, "-", f"activity ended ({p.activity['label'] or 'active'})")
                p.activity = None
                return
            new = {"label": str(msg.get("label") or ""), "stale": False}
            if new != p.activity:
                self.log.write("INFO", p.pid, "-", f"activity: {new['label'] or 'active'}")
            p.activity = new
        elif t == "badge":
            count = msg.get("count")
            if not isinstance(count, int) or isinstance(count, bool):
                self._send(p, {"type": "error", "about": "badge", "code": "invalid", "detail": "count must be an integer"})
                return
            kind = msg.get("kind")
            p.badge = {"kind": kind if kind in BADGE_KINDS else "generic", "count": count,
                       "label": str(msg.get("label") or "")} if count > 0 else None
        elif t == "notices":
            items = msg.get("items")
            if not isinstance(items, list):
                self._send(p, {"type": "error", "about": "notices", "code": "invalid", "detail": "items must be a list"})
                return
            out = []
            for it in items:
                text = str(it.get("text") or "") if isinstance(it, dict) else ""
                if text:
                    level = it.get("level")
                    out.append({"text": text, "level": level if level in NOTICE_LEVELS else "normal"})
            p.plugin_notices = out[:NOTICE_MAX]
        elif t == "media":
            items = msg.get("items")
            if not isinstance(items, list):
                self._send(p, {"type": "error", "about": "media", "code": "invalid", "detail": "items must be a list"})
                return
            got = {}
            for it in items:
                kind = it.get("kind") if isinstance(it, dict) else None
                if kind in MEDIA_KINDS and kind not in got:      # 同じ種類は先の1件だけ
                    got[kind] = {"kind": kind, "muted": it.get("muted") is True, "label": str(it.get("label") or "")}
            new = [got[k] for k in MEDIA_KINDS if k in got]
            before = {x["kind"]: x["muted"] for x in p.media}
            after = {x["kind"]: x["muted"] for x in new}
            if before != after:
                self.log.write("INFO", p.pid, "-", "media: " + (", ".join(
                    k + (" (muted)" if m else "") for k, m in after.items()) or "none"))
            p.media = new
        elif t == "log":
            level ={"info": "INFO", "warn": "WARN", "error": "ERROR"}.get(msg.get("level"), "INFO")
            text = str(msg.get("text", ""))
            p.last_log = text
            self.log.write(level, p.pid, "-", text)
        elif t == "ports":
            rejected = self.registry.set_runtime(p.pid, msg.get("publish") or [], msg.get("subscribe") or [])
            for topic in rejected:
                self.log.core("WARN", "registry", f"plugin '{p.pid}' port outside declared scope: {topic}",
                              "link.out_of_scope")
                self._send(p, {"type": "error", "about": "ports", "code": "out_of_scope", "detail": topic})
            self._registry_changed()
        elif t == "discover":
            if not p.manifest.discovery:
                self.log.core("WARN", "registry", f"plugin '{p.pid}' sent discover without declaration",
                              "link.discovery_not_declared")
                self._send(p, {"type": "error", "about": "discover", "code": "not_declared",
                               "detail": "[links].discovery = true is not declared"})
                return
            p.catalog_watch = {"watch": bool(msg.get("watch")), "kinds": msg.get("kinds"),
                               "direction": msg.get("direction")}
            self._send_catalog(p)
        elif t == "set_tool_settings":
            req = self._tool_request(p, msg)
            if req is not None:
                self._tool_requests.append(req)
                self._tool_requests[:] = self._tool_requests[-TOOL_REQUEST_MAX:]
        elif t == "bye":
            p.bye = True
            self.log.core("INFO", "process", f"plugin '{p.pid}' bye ({msg.get('reason', '')})")

    def _tool_request(self, p: Plugin, msg: dict) -> dict | None:
        """プラグインからの「本体での扱い」の変更要求を、GUI が処理する形に直す。
        値の反映と保存は GUI 側が行う(state.json を持つのは GUI スレッドのため)。"""
        out: dict = {}
        for key in ("listed", "autostart"):
            if key in msg:
                if not isinstance(msg[key], bool):
                    self._send(p, {"type": "error", "about": "set_tool_settings", "code": "invalid",
                                   "detail": f"{key} must be true or false"})
                    return None
                out[key] = msg[key]
        if out.get("autostart") and self.guard is not None and is_custom(p.pid):
            # カスタムツールの自動起動は、本体の画面で本人がオンにしたときだけ(core/17_tool_guard.md §3)
            del out["autostart"]
            self._send(p, {"type": "error", "about": "set_tool_settings", "code": "denied",
                           "detail": "autostart of a custom tool can only be turned on in the launcher"})
            p.tool_settings_sent = None                  # ツールの画面を、いまの値に戻す
            self._send_tool_settings(p)
        if not out:
            return None
        self._tool_req_seq += 1
        return {"id": self._tool_req_seq, "plugin": p.pid, **out}

    def _set_tool_settings(self, values: dict, labels: dict) -> None:
        self.tool_settings, self.tool_labels = values, labels
        for p in self.plugins.values():
            self._send_tool_settings(p)

    def _send_tool_settings(self, p: Plugin) -> None:
        values = self.tool_settings.get(p.pid)
        if p.ctrl is None or not p.hello or values is None:
            return
        msg = {"type": "tool_settings", **values, "labels": self.tool_labels}
        if msg != p.tool_settings_sent:
            p.tool_settings_sent = msg
            self._send(p, msg)

    def _ack_tool_requests(self, last_id: int) -> None:
        self._tool_requests[:] = [r for r in self._tool_requests if r["id"] > last_id]

    def _request_mute(self, pid: str, kind: str, muted: bool) -> None:
        """左ペインのミュート操作。状態はプラグインが持ち、実際に切り替えたら media を送り直してくる。"""
        p = self.plugins.get(pid)
        if p is None or p.state != "running" or not any(x["kind"] == kind for x in p.media):
            return
        self._send(p, {"type": "mute", "kind": kind, "muted": bool(muted)})
        self.log.core("INFO", "process", f"plugin '{pid}' {'mute' if muted else 'unmute'} requested ({kind})")

    def _send_files_dropped(self, pid: str, paths: list[str], x: int = 0, y: int = 0) -> None:
        """webview へ落とされたファイル・フォルダのパスと落とした場所を、そのツールへ渡す
        (plugin/03_control_channel/to_plugin.md §1 の files_dropped)。存在するものだけを DROP_MAX 件まで渡す。"""
        p = self.plugins.get(pid)
        if p is None or p.state != "running" or p.manifest.ui_mode != "webview":
            return
        rows = []
        for value in paths:
            try:
                path = Path(str(value))
                if path.exists():
                    rows.append(str(path))
            except OSError:
                pass
            if len(rows) >= DROP_MAX:
                break
        if not rows:
            return
        self._send(p, {"type": "files_dropped", "paths": rows, "x": int(x), "y": int(y)})
        self.log.core("INFO", "ui", f"plugin '{pid}' received {len(rows)} dropped path(s)")

    def _send_ui_geometry(self, pid: str, hwnd: int, origin: tuple, size: tuple) -> None:
        """webview の画面上の位置を、そのツールへ渡す(plugin/03_control_channel/to_plugin.md §1 の ui_geometry)。

        位置が変わったときだけ届く。ログには書かない(窓を動かしている間は何度も変わるため)。
        """
        p = self.plugins.get(pid)
        if p is None or p.state != "running" or p.manifest.ui_mode != "webview":
            return
        self._send(p, {"type": "ui_geometry", "hwnd": int(hwnd),
                       "origin": [int(origin[0]), int(origin[1])],
                       "size": [int(size[0]), int(size[1])]})

    def _send_catalog(self, p: Plugin) -> None:
        w = p.catalog_watch
        if not w:
            return
        ports = self.registry.catalog(p.pid, self.i18n.pick, self._name, w.get("kinds"), w.get("direction"))
        self.catalog_rev += 1
        p.catalog_sent_rev = self.registry.revision
        self._send(p, {"type": "catalog", "revision": self.catalog_rev, "ports": ports})

    def _on_ctrl_lost(self, p: Plugin) -> None:
        if p.ctrl is not None:
            try:
                p.ctrl.close()
            except OSError:
                pass
            p.ctrl = None

    def _on_link_lost(self, pid: str) -> None:
        p = self.plugins.get(pid)
        if p:
            p.link_connected = False

    # ---- 終了・失敗 ----
    def _on_exit(self, pid: str, proc, code: int) -> None:
        p = self.plugins.get(pid)
        if p is None or p.proc is not proc:
            return
        p.proc = None
        if p.expect_exit:
            return
        if p.stopping or p.bye:
            self.log.core("INFO", "process", f"plugin '{pid}' stopped (exit code {code})", "plugin.stopped")
            self._teardown(p, kill=False)
            p.state, p.phase = "idle", None
            p.activity = p.badge = None
            p.plugin_notices, p.media = [], []
            return
        self._fail(p, Msg.of("plugin.exited_unexpectedly", code=code))

    def _fail(self, p: Plugin, msg: Msg, detail: str = "") -> None:
        self.log.core("ERROR", "process", f"plugin '{p.pid}' failed {detail}".rstrip(), msg.id)
        self._teardown(p, kill=True)
        if p.activity:                              # 活動の実体が残っている可能性があるため「状態不明」で残す
            p.activity = {**p.activity, "stale": True}
        p.badge = None
        p.plugin_notices, p.media = [], []      # プロセスが終われば音・画面・マイクの使用も終わる
        p.state, p.error, p.error_detail, p.phase = "error", msg, detail, None
        if not p.manifest.restart_on_crash:
            return
        if p.attempts >= MAX_RESTARTS:
            p.error = Msg.of("plugin.restart_gave_up", count=MAX_RESTARTS)
            self.log.core("ERROR", "process", f"plugin '{p.pid}' gave up restarting", "plugin.restart_gave_up")
            return
        p.attempts += 1
        delay = min(BACKOFF_CAP_SEC, 2 ** (p.attempts - 1))
        p.restart_at = time.monotonic() + delay
        p.state, p.phase = "starting", Msg.of("plugin.restarting", attempt=p.attempts)
        p.gen += 1                                  # 失敗した世代の残りのイベントを無効にする

    def _teardown(self, p: Plugin, kill: bool) -> None:
        """チャネルを閉じ、レジストリから外す。kill=True なら残っているプロセスを終わらせる。"""
        was_running = p.pid in self.registry.running
        self.registry.set_running(p.pid, False)
        if was_running:
            self._registry_changed()
        if self.link.connected(p.pid):
            self.link.detach(p.pid)
        p.link_connected = False
        self._on_ctrl_lost(p)
        if kill and p.proc is not None:
            p.expect_exit = True
            kill_tree(p.proc)
            p.proc = None
        self._unblock(p)
        p.stopping, p.stop_deadline = False, None
        p.hello = p.ui_ready = False
        p.ui_url = p.spawned_at = p.running_since = None

    def _unblock(self, p: Plugin) -> None:
        """準備ワーカーが accept() で待ち続けないよう、自分で接続して解く。"""
        pipes, p.pipes = p.pipes, None
        if pipes:
            _poke(pipes)

    # ---- 停止 ----
    def _user_stop(self, pid: str) -> None:
        p = self.plugins.get(pid)
        if p is None:
            return
        p.attempts, p.restart_at = 0, None
        self._stop_plugin(p)

    def _stop_plugin(self, p: Plugin) -> None:
        p.gen += 1
        if p.ctrl is not None and p.alive:
            self._send(p, {"type": "shutdown"})
            # リンクチャネルは切らない。後始末の最後の一報(心拍数 0 など)を配り終えるため、
            # 配送を止めるのはプロセスが実際に終わったとき(_teardown)にする(02_process_lifecycle.md §5)
            p.stopping = True
            p.stop_deadline = time.monotonic() + p.manifest.shutdown_timeout_ms / 1000
            self.log.core("INFO", "process", f"plugin '{p.pid}' shutdown requested")
        else:
            self._teardown(p, kill=True)
            self.log.core("INFO", "process", f"plugin '{p.pid}' stopped", "plugin.stopped")
        if p.manifest.error is None:
            p.state, p.error, p.phase = "idle", None, None
        p.plugin_warn = None
        p.activity = p.badge = None
        p.plugin_notices, p.media = [], []

    def _shutdown_all(self, done: threading.Event) -> None:
        """2波に分けて止める(§5.1)。中継役(`shutdown_last`)は、他が終わってから止めることで
        相手の最後の一報を受け取れるようにする。待つのは SHUTDOWN_WAVE_SEC までで、
        後始末の終わらないプラグインが本体の終了を妨げないようにする。"""
        last = [p.pid for p in self.plugins.values() if p.manifest.shutdown_last]
        for p in self.plugins.values():
            if p.pid not in last and (p.alive or p.state == "starting"):
                self._stop_plugin(p)

        def waiter():
            others = [p for p in self.plugins.values() if p.pid not in last]
            wave = time.monotonic() + SHUTDOWN_WAVE_SEC
            while last and time.monotonic() < wave and any(p.alive for p in others):
                time.sleep(0.05)
            self.call(self._stop_last, last)
            deadline = time.monotonic() + max([p.manifest.shutdown_timeout_ms for p in self.plugins.values()] + [0]) / 1000
            while time.monotonic() < deadline and any(p.alive for p in self.plugins.values()):
                time.sleep(0.05)
            for p in self.plugins.values():
                if p.alive:
                    self.log.core("WARN", "process", f"plugin '{p.pid}' force-stopped", "plugin.shutdown_timeout")
                    kill_tree(p.proc)
            done.set()
        threading.Thread(target=waiter, daemon=True).start()

    def _stop_last(self, pids: list[str]) -> None:
        for pid in pids:
            p = self.plugins.get(pid)
            if p is not None and (p.alive or p.state == "starting"):
                self._stop_plugin(p)

    # ---- 定期処理 ----
    def _tick(self, now: float) -> None:
        for p in list(self.plugins.values()):
            m = p.manifest
            if p.state == "starting" and p.restart_at is not None and now >= p.restart_at:
                p.restart_at = None
                self._start(p, restart=True)
                continue
            if p.state == "starting" and p.spawned_at is not None:
                elapsed = (now - p.spawned_at) * 1000
                if not p.hello and elapsed > HELLO_TIMEOUT_MS:
                    self._fail(p, Msg.of("plugin.hello_timeout", ms=HELLO_TIMEOUT_MS))
                    continue
                if m.has_links and not p.link_connected and elapsed > LINK_TIMEOUT_MS:
                    self._fail(p, Msg.of("plugin.link_timeout", ms=LINK_TIMEOUT_MS))
                    continue
                if m.ui_mode == "webview" and not p.ui_ready and elapsed > UI_READY_TIMEOUT_MS:
                    self._fail(p, Msg.of("plugin.ui_timeout", ms=UI_READY_TIMEOUT_MS))
                    continue
            # 起動完了後はハートビートを続ける(プラグインが status: error を報告して赤になっていても)
            if p.running_since is not None and p.ctrl is not None and not p.stopping:
                if now >= p.next_ping:
                    p.ping_seq += 1
                    self._send(p, {"type": "ping", "seq": p.ping_seq})
                    p.next_ping = now + m.heartbeat_timeout_ms / 3000
                if (now - p.last_pong) * 1000 > m.heartbeat_timeout_ms:
                    self._fail(p, Msg.of("plugin.no_heartbeat"))
                    continue
                if p.attempts and now - p.running_since >= STABLE_RESET_SEC:
                    p.attempts = 0
            if p.stopping and p.stop_deadline is not None and now > p.stop_deadline:
                self.log.core("WARN", "process", f"plugin '{p.pid}' did not stop in time", "plugin.shutdown_timeout")
                self._teardown(p, kill=True)
                p.last_log = None
                p.error = None

        if self._registry_dirty:
            self._registry_dirty = False
            self.link.set_routes(self.registry.subscriptions(), self.registry.publish_scopes())
            self._derived_due = now + DEBOUNCE_SEC
        if self._derived_due is not None and now >= self._derived_due:
            self._derived_due = None
            self._update_derived()
        if now >= self._next_drop_sample:
            elapsed = now - self._next_drop_sample + 1.0
            self._next_drop_sample = now + 1.0
            self._sample_drops(now)
            self._sample_flood(elapsed)
        if now >= self._next_counter_log:
            self._next_counter_log = now + 60
            parts = [f"{pid}:sent={c.sent},recv={c.recv},dropped={c.dropped},oversize={c.oversize}"
                     for pid, c in self.link.counters.items()]
            if parts:
                self.log.core("INFO", "link", "counters " + " ".join(parts))

    def _registry_changed(self) -> None:
        self._registry_dirty = True

    def _update_derived(self) -> None:
        """500ms デバウンス後に、通知理由・link_status・catalog を再計算して配る。"""
        for p in self.plugins.values():
            p.notices = self.registry.notices(p.pid, self._name)
            if p.link_connected and p.ctrl is not None:
                st = self.registry.link_status(p.pid)
                if st != p.link_status_sent:
                    p.link_status_sent = st
                    self._send(p, st)
            if p.catalog_watch and p.catalog_watch.get("watch") and \
                    (p.catalog_sent_rev != self.registry.revision or self._force_catalog):
                self._send_catalog(p)
        self._force_catalog = False

    def _sample_drops(self, now: float) -> None:
        for pid, c in self.link.counters.items():
            p = self.plugins.get(pid)
            if p is None:
                continue
            p.drop_hist.append((now, c.dropped))
            while p.drop_hist and now - p.drop_hist[0][0] > DROP_WINDOW_SEC:
                p.drop_hist.popleft()
            p.dropping = p.drop_hist[-1][1] - p.drop_hist[0][1] if len(p.drop_hist) > 1 else 0
            if p.dropping < 0:
                p.dropping = 0

    def _sample_flood(self, elapsed: float) -> None:
        """1秒ごとに上流のレートを見て、FLOOD_RATE を超える状態が FLOOD_SEC 秒続いたら異常終了として扱う。"""
        for pid, c in self.link.counters.items():
            p = self.plugins.get(pid)
            if p is None:
                continue
            prev, p.sent_prev = p.sent_prev, c.sent
            if p.state != "running" or prev is None or elapsed <= 0:
                p.sent_rate, p.flood_count = 0.0, 0
                continue
            p.sent_rate = max(0, c.sent - prev) / elapsed     # カウンタのリセットで負になったら0とみなす
            p.flood_count = p.flood_count + 1 if p.sent_rate > FLOOD_RATE else 0
            if p.flood_count >= FLOOD_SEC:
                rate = int(p.sent_rate)
                p.flood_count = 0
                self._fail(p, Msg.of("plugin.flood_stopped", rate=rate, limit=FLOOD_RATE, sec=FLOOD_SEC),
                           f"upstream {rate}/s exceeded {FLOOD_RATE}/s for {FLOOD_SEC}s")

    def _broadcast_setting(self, key: str, value: str) -> None:
        if key == "theme":
            self.theme = value
            msg = {"type": "theme_changed", "theme": value}
        else:
            self.lang = value
            msg = {"type": "language_changed", "lang": value}
            self._force_catalog = True
            self._derived_due = time.monotonic()
        n = 0
        for p in self.plugins.values():
            if p.state == "running" and p.ctrl is not None:
                self._send(p, msg)
                n += 1
        self.log.core("INFO", "ui", f"{msg['type']} ({value}) sent to {n} plugins")

    # ---- プラグイン一覧の操作 ----
    def _kill_for_maintenance(self, p: Plugin) -> bool:
        was = p.state in ("running", "starting") or p.alive
        if was:
            p.gen += 1
            self._teardown(p, kill=True)
            p.state, p.phase, p.restart_at = "idle", None, None
        p.activity = p.badge = None
        p.plugin_notices, p.media = [], []
        return was

    def _delete(self, pid: str, complete: bool) -> None:
        p = self.plugins.get(pid)
        if p is None:
            return
        self._kill_for_maintenance(p)
        targets = [p.manifest.dir]
        if complete:
            targets += [paths.data_dir(pid), paths.cache_dir(pid), paths.venv_dir(pid), paths.permission_file(pid),
                        paths.BACKUP_DIR / "tools" / pid]

        def work():
            time.sleep(0.3)          # プロセス終了でファイルの掴みが外れるのを待つ
            for t in targets:
                _remove(t)
            self.log.core("INFO", "process", f"plugin '{pid}' deleted ({'complete' if complete else 'plugin folder only'})")
            self.call(self._scan)
        threading.Thread(target=work, daemon=True).start()

    def _clear_cache(self, pid: str) -> None:
        d = paths.cache_dir(pid)
        if d.exists():
            for child in d.iterdir():
                _remove(child)
        self.log.core("INFO", "process", f"plugin '{pid}' cache cleared")

    def _reinstall(self, pid: str) -> None:
        p = self.plugins.get(pid)
        if p is None:
            return
        was = self._kill_for_maintenance(p)

        def work():
            time.sleep(0.3)
            _remove(paths.venv_dir(pid))
            self.log.core("INFO", "process", f"plugin '{pid}' venv removed")
            if was:
                self.call(self._user_start, pid)
        threading.Thread(target=work, daemon=True).start()

    def _replace(self, pid: str, fn, on_done) -> None:
        p = self.plugins.get(pid)
        was = p is not None and (p.state in ("running", "starting") or p.alive)
        self._held.add(pid)
        if was:
            self._user_stop(pid)

        def work():
            error = None
            try:
                # 自分で終わらないものは、停止の期限(shutdown_timeout_ms)で _tick が終わらせる
                while p is not None and p.alive and not self._stop:
                    time.sleep(0.05)
                time.sleep(0.3)      # プロセス終了でファイルの掴みが外れるのを待つ
                fn()
            except Exception as e:  # noqa: BLE001 失敗しても、止めたツールは必ず起動し直す
                error = e
            self.call(self._replaced, pid, was)
            on_done(error)
        threading.Thread(target=work, name=f"replace-{pid}", daemon=True).start()

    def _replaced(self, pid: str, was_running: bool) -> None:
        self._held.discard(pid)
        self._scan()
        if was_running:
            self._user_start(pid)

    def _ask_consent(self, m: Manifest, prog) -> bool:
        return self._ask({"kind": "download", "plugin": m.id, "program": prog.id, "url": prog.url,
                          "reason": prog.reason, "reason_i18n": prog.reason_i18n})

    def _ask_custom(self, m: Manifest, content: str, changed: bool) -> bool:
        return self._ask({"kind": "custom", "plugin": m.id, "author": m.author, "dir": str(m.dir), "content": content,
                          "changed": changed})

    def _ask(self, fields: dict) -> bool:
        """準備ワーカーから呼ばれる。GUI が答えるまで待つ。"""
        with self._question_lock:                        # 準備ワーカーは同時に何本も動く
            self._question_seq += 1
            qid = self._question_seq
        q = {"id": qid, **fields, "event": threading.Event(), "answer": False}
        self._questions[qid] = q
        q["event"].wait()
        self._questions.pop(qid, None)
        return q["answer"]

    # ---- GUI 向けスナップショット ----
    def _name(self, pid: str) -> str:
        p = self.plugins.get(pid)
        return self.i18n.pick(p.manifest.name, p.manifest.name_i18n) if p else pid

    def _current_linkmap(self) -> dict:
        """連携マップの材料。全プラグインの全ポートを突き合わせるので、構成が変わらない間は前のものを使い回す。
        渡したあとは書き換えない(GUI スレッドが読んでいる)。"""
        reg = self.registry
        if self._linkmap_rev != reg.revision:
            linkmap = {}
            for pid in reg.manifests:
                rows = []
                for port in reg.effective_ports(pid):
                    state, peers = reg.peers(pid, port)
                    rows.append((port, state, [(x.pid, x.count, x.running) for x in peers]))
                linkmap[pid] = {"rows": rows, "scopes": reg.dynamic_scopes(pid), "runtime": pid in reg.runtime}
            self._linkmap, self._linkmap_rev = linkmap, reg.revision
        return self._linkmap

    def _publish_snapshot(self) -> None:
        plugins = {}
        for pid, p in self.plugins.items():
            c = self.link.counters.get(pid)
            plugins[pid] = {
                "id": pid, "manifest": p.manifest, "state": p.state, "phase": p.phase, "error": p.error,
                "error_detail": p.error_detail, "plugin_warn": p.plugin_warn, "notices": list(p.notices),
                "activity": dict(p.activity) if p.activity else None, "badge": dict(p.badge) if p.badge else None,
                "plugin_notices": [dict(x) for x in p.plugin_notices],
                "media": [dict(x) for x in p.media],
                "proc_pid": p.proc.pid if p.proc else None,
                "dropping": p.dropping, "last_log": p.last_log, "pid": p.child_pid or (p.proc.pid if p.proc else None),
                "last_pong": p.last_pong_wall if p.state == "running" else None, "ui_url": p.ui_url,
                "attempts": p.attempts, "stopping": p.stopping,
                "counters": (c.sent, c.recv, c.dropped, c.oversize) if c else (0, 0, 0, 0),
            }
        self.snapshot = {
            "plugins": plugins, "linkmap": self._current_linkmap(), "scan_seq": self._scan_seq, "last_scan": self.last_scan,
            "scan_count": self.last_scan_count,
            "questions": [{k: v for k, v in q.items() if k != "event"} for q in self._questions.values()
                          if not q["event"].is_set()],
            "tool_requests": [dict(r) for r in self._tool_requests],
        }


def _poke(pipes: tuple) -> None:
    ctrl_addr, link_addr, authkey = pipes

    def run():
        for addr in (ctrl_addr, link_addr):
            if not addr:
                continue
            try:
                Client(addr, family="AF_PIPE", authkey=authkey).close()
            except (OSError, EOFError, AuthenticationError):
                pass
    threading.Thread(target=run, daemon=True).start()


def _render(arg: str, values: dict, log, pid: str) -> str:
    out = arg
    start = out.find("{{")
    while start != -1:
        end = out.find("}}", start)
        if end == -1:
            break
        name = out[start + 2:end].strip()
        if name not in values:
            log.once(("template", pid, name), "WARN", "process", f"plugin '{pid}' uses undefined template variable '{name}'")
        value = values.get(name, "")
        out = out[:start] + value + out[end + 2:]
        start = out.find("{{", start + len(value))
    return out


def _remove(path: Path) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
    except OSError:
        pass


def _load_known_domains() -> set:
    try:
        return {line.strip() for line in paths.KNOWN_DOMAINS_FILE.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.startswith("#")}
    except OSError:
        return set()
