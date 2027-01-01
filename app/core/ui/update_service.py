"""使っている間の更新(core/16_updater.md §2.1・§3・§4)。確認・裏の取得・ツールの入れ替えを受け持つ。

通信はワーカースレッドで行い、結果は `_post` で GUI スレッドへ戻す。この中の状態は GUI スレッドだけが書く。
"""

from __future__ import annotations

import threading
from datetime import datetime

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication

from .. import bundled
from ..localization import Msg
from ..manifest import is_custom
from ..update_rules import (PIN_SINCE, CorePlan, Expiry, Feed, FeedError, Handover, ToolRelease, best_tool,
                            blocked_reason, held, is_old, newer, old_state, replaced, usable)
from ..updater import Cancelled, UpdateError
from .update_window import handover_names

CHECK_MS = 6 * 60 * 60 * 1000
FIRST_RETRY_MS = 60 * 1000          # 起動時に確認できなかったとき
BACKGROUND_MS = 60 * 1000           # 途中で止めた裏の取得を、再開できるかを見る間隔


class UpdateService(QObject):
    changed = Signal()
    _post = Signal(object)

    def __init__(self, updater, model, log, *, enabled: bool, can_apply: bool, startup=None) -> None:
        super().__init__()
        self.updater, self.model, self.log = updater, model, log
        self.enabled = enabled                       # 確認してよいか(開発環境では False)
        self.can_apply = can_apply                   # 本体を入れ替えられるか
        self.feed: Feed | None = startup.feed if startup else None
        self.checked_at: datetime | None = datetime.now() if startup and startup.fetched else None
        self.check_failed = bool(startup and not startup.fetched)
        self.unsupported = bool(startup and startup.unsupported)
        self.warning: Msg | None = startup.warning if startup else None
        if startup and "failed" in startup.found:
            self.warning = Msg.of("update.apply_failed")
        self.checking = False
        self.busy: Msg | None = None                 # 進めている更新の文言
        self.busy_tool: str | None = None            # 進めているツール
        self.plan = CorePlan("none", False)
        self.expiry = updater.expiry(self.feed) if enabled else Expiry()     # 期限(§5.1)。使っている途中では止めない
        self.tools: list[ToolRelease] = []
        self.pending: tuple | None = None            # 終了したら入れ替える。finish_core に渡すもの
        self.restarting = False                      # 終了したら、今の版で起動し直す
        self._switched = False                       # 系統を変えてから、まだ確認していない
        self._background: threading.Thread | None = None
        self._stop_background = threading.Event()
        self._background_failed = False
        self._seed_news()
        self._post.connect(lambda fn: fn(), Qt.QueuedConnection)
        self.changed.connect(model.changed)
        model.changed.connect(self._note_running)
        self._timer = QTimer(self, interval=CHECK_MS, timeout=self.check)
        self._bg_timer = QTimer(self, interval=BACKGROUND_MS, timeout=self._maybe_background)
        if enabled:
            self._timer.start()
            self._bg_timer.start()
            if self.checked_at is None:
                QTimer.singleShot(FIRST_RETRY_MS, self.check)
            self._recompute()

    # ---- 参照 ----
    @property
    def has_offer(self) -> bool:
        return self.plan.kind != "none" or bool(self.tools)

    @property
    def failed_before(self) -> bool:
        """一度入れ替えに失敗した版か(ダウンロードページからの入れ直しを勧める)。"""
        return self.plan.release is not None and self.updater.status.get("attempted") == self.plan.release.version

    def offer_text(self) -> Msg:
        if self.plan.release is not None:
            return Msg.of("update.available", version=self.plan.release.version)
        return Msg.of("update.tools_available", count=len(self.tools))

    def offer_size(self) -> int:
        if self.plan.kind == "manual":
            return 0
        if self.plan.kind != "none":
            return 0 if self.updater.is_ready(self.plan) else self.plan.package.size
        return sum(t.package.size for t in self.tools if not self.updater.tool_ready(t))

    def waiting_stable(self) -> str | None:
        """安定版が追いつくのを待っているか(系統を変えても版は下げない。§7)。"""
        if self.updater.channel == "stable" and self.feed and newer(self.updater.version, self.feed.core.version):
            return self.updater.version
        return None

    def notices(self) -> list[Msg]:
        """本体機能行に黄で出すもの。"""
        out = []
        if blocked_reason(self.feed, "core", self.updater.version) is not None:
            out.append(Msg.of("update.core_blocked"))
        if self.unsupported:
            out.append(Msg.of("update.format_unsupported"))
        if self.warning:
            out.append(self.warning)
        if self.expiry_text() is not None:
            out.append(self.expiry_text())
        ending = [e.left for pid, p in self.model.plugins().items()
                  if (e := self.tool_expiry(pid, p["manifest"].version)).state != "ok"]
        if ending:
            out.append(Msg.of("update.tools_expiring", count=len(ending), left=min(ending)))
        return out

    def tool_expiry(self, pid: str, version: str) -> Expiry:
        return Expiry() if is_custom(pid) else old_state(self.feed, pid, version, self.updater.now())

    def tool_note(self, pid: str, version: str) -> str:
        """プラグインタブの行に出す、古い版・配布の終了の説明。無ければ空(13_ui_core_panel/plugins_tab.md §1.1)。"""
        e = self.tool_expiry(pid, version)
        h = self._passing(pid)
        if h is not None and pid not in self.updater.pins:
            return self.model.tr("handover.next_start", names=self.names(h.to))
        if e.state == "stop" or not e.reason and e.since == 0:      # 止まっているときは、エラーの文に出ている
            return ""
        if e.reason == "retired":
            return "\n".join(x for x in (self.model.tr("update.retired_note", left=e.left),
                                         self.text(self.feed.retired[pid][1])) if x)
        return self.model.tr("update.old_note", left=e.left)

    def expiry_text(self) -> Msg | None:
        """期限が近いことの知らせ。「止める」になっていても、使っている間は残り0日の警告として出す。"""
        e = self.expiry
        if e.state == "ok":
            return None
        if e.reason == "behind":
            return Msg.of("update.behind", left=e.left)
        return Msg.of("update.expiring", days=e.days, left=e.left)

    def additions(self) -> list[tuple[ToolRelease, bool]]:
        """まだ入っていないツールと、いま追加できるか(§4.4)。"""
        if self.feed is None:
            return []
        have = {*self.model.plugins(), *self.excluded()}
        core = self.updater.version
        rows = [(best_tool(self.feed, pid, core) or t, usable(t, self.feed, core) or best_tool(self.feed, pid, core) is not None)
                for pid, t in self.feed.tools.items() if pid not in have and pid not in self.feed.kept
                and (blocked_reason(self.feed, pid, t.version) is None or best_tool(self.feed, pid, core) is not None)]
        return sorted(rows, key=lambda r: self.text(r[0].name, r[0].id).lower())

    def text(self, table: dict, default: str = "") -> str:
        return self.model.i18n.pick(table["en-GB"], table) if table else default

    # ---- 確認 ----
    def set_channel(self, channel: str) -> None:
        self.updater.channel = channel
        self.feed, self.checked_at, self.unsupported = self.updater.cached_feed(), None, False
        self._feed_changed()
        self.plan, self.tools = CorePlan("none", False), []
        self._switched = True
        self._stop_background.set()
        self.changed.emit()
        self.check()

    def check(self) -> None:
        if not self.enabled or self.checking or self.busy:
            return
        self.checking = True
        channel = self.updater.channel

        def work():
            feed, error = None, None
            try:
                feed = self.updater.fetch_feed()
            except (OSError, FeedError, ImportError) as e:
                error = e
                self.log.core("INFO", "update", f"could not check for updates: {e!r}")
            self._post.emit(lambda: self._checked(channel, feed, error))
        threading.Thread(target=work, name="update-check", daemon=True).start()
        self.changed.emit()

    def _checked(self, channel: str, feed: Feed | None, error) -> None:
        self.checking = False
        if channel != self.updater.channel:          # 確認している間に系統を変えた
            self.check()
            return
        self.check_failed = error is not None
        self.unsupported = isinstance(error, FeedError) and error.unsupported
        if feed is not None:
            self.feed, self.checked_at = feed, datetime.now()
            self._feed_changed()
            kept = sorted(feed.kept.keys() & self.updater.installed_ids())
            if self._switched and kept:                  # 残すか消すかを選んでもらう(16_updater.md §7.1)
                self.model.question.emit({"kind": "kept_tools", "tools": kept})
            self._switched = False
        self._background_failed = False
        self.expiry = self.updater.expiry(self.feed)
        self._recompute()

    def _feed_changed(self) -> None:
        """ツールの確認(17_tool_guard.md)に使う更新情報も、新しいものにする。"""
        if self.model.pm.guard is not None:
            self.model.pm.guard.set_feed(self.feed)
        self._seed_news()

    # ---- お知らせ(13_ui_core_panel/other_tabs.md §5) ----
    def _seed_news(self) -> None:
        """新しく入れた人には、そのときまでのお知らせを既読として扱う。"""
        if self.feed is not None and self.model.state.news_read is None:
            self.model.state.mark_news_read([n["id"] for n in self.feed.news])

    def news(self) -> list[tuple[dict, bool]]:
        """(お知らせ, 未読か)。未読が先で、それぞれ新しい順。"""
        read = self.model.state.news_read or []
        rows = [(n, n["id"] not in read) for n in (self.feed.news if self.feed is not None else ())]
        rows.sort(key=lambda r: r[0]["date"], reverse=True)
        return sorted(rows, key=lambda r: not r[1])

    def unread_news(self, important: bool = False) -> list[dict]:
        return [n for n, unread in self.news() if unread and (not important or (n["important"] and self._concerns_me(n)))]

    def _concerns_me(self, n: dict) -> bool:
        """引き継ぎのお知らせは、関わるツールを使っている人にだけ、起動時の窓を出す。"""
        linked = [h for h in self.feed.handovers if h.news == n["id"]]
        have = self.updater.installed_tools(self.feed) if linked else {}
        return not linked or any(h.key in self.updater.handed or h.waiting(have) for h in linked)

    def news_done(self, n: dict) -> str:
        """お知らせに足す、この PC で実際に行った入れ替え。"""
        rows = []
        for h in self.feed.handovers:
            record = self.updater.handed.get(h.key) if h.news == n["id"] else None
            if record is not None:
                rows.append(self.model.tr("handover.news_done", old=self.names([p for p in h.sources if p in record["before"]]),
                                          new=self.names(h.to)))
        return "\n".join(rows)

    def mark_read(self, ids: list[str]) -> None:
        self.model.state.mark_news_read(ids)
        self.changed.emit()

    def _recompute(self, then_tools: bool = False) -> None:
        """何を更新できるかを見直す。ツールのハッシュを数えるのでワーカーで行う。then_tools なら、ツールはそのまま更新する。"""
        feed = self.feed

        def work():
            tools = self.updater.plan_tools(feed)
            self._post.emit(lambda: apply(tools))

        def apply(tools):
            if feed is not self.feed:
                return
            self.plan, self.tools = self.updater.plan_core(feed), tools
            self.changed.emit()
            if then_tools and tools and not self.busy:
                self._start_tools(tools)
                return
            self._maybe_background()
        threading.Thread(target=work, name="update-plan", daemon=True).start()

    # ---- 更新を裏で取る(§2.1) ----
    def _maybe_background(self) -> None:
        """取得だけをしておく。展開と入れ替えは、押したときか次の起動で行う。"""
        plan, tools, up = self.plan, list(self.tools), self.updater
        if self.busy or self._background_failed or (self._background and self._background.is_alive()):
            return
        core = self.can_apply and plan.appliable and plan.automatic and not up.is_ready(plan)
        jobs = [(plan.package, up.file_for(plan), plan.release.version)] if core else []
        jobs += [(t.package, up.tool_file(t), None) for t in tools if not up.tool_ready(t)]
        if not jobs:
            return
        self._stop_background.clear()

        def work():
            try:
                up.prune(plan, tools)
            except OSError as e:                     # 消せなくても取得はできる
                self.log.core("INFO", "update", f"could not remove old downloads: {e}")
            for pkg, dest, version in jobs:
                if self._stop_background.is_set():
                    return
                try:
                    up.download(pkg, dest, None, self._stop_background.is_set)
                except Cancelled:
                    return
                except (UpdateError, OSError) as e:  # 知らせない。次の確認でまた試す
                    self.log.core("INFO", "update", f"background download failed: {e}")
                    self._post.emit(lambda: setattr(self, "_background_failed", True))
                    continue
                self.log.core("INFO", "update", f"downloaded {dest.name} in the background")
                if version is not None:
                    self._post.emit(lambda v=version: self.model.core_op(Msg.of("update.ready", version=v)))
                self._post.emit(self.changed.emit)
        self._background = threading.Thread(target=work, name="update-background", daemon=True)
        self._background.start()

    def _join_background(self) -> None:
        """裏の取得が止まるまで待つ(同じファイルへ2か所から書かない)。ワーカーから呼ぶ。"""
        self._stop_background.set()
        if self._background:
            self._background.join()

    # ---- 押したときの更新(§3) ----
    def start(self) -> None:
        if self.busy or not self.has_offer or self.plan.kind == "manual":
            return
        self.warning = None
        if self.plan.kind != "none":
            self._start_core(self.plan)
        else:
            self._start_tools(list(self.tools))

    def _progress(self, tool: str | None = None):
        """進み具合を画面へ送る関数。百分率が変わったときだけ送る。"""
        last = [-1]

        def report(done: int, total: int) -> None:
            percent = done * 100 // max(1, total)
            if percent != last[0]:
                last[0] = percent
                self._post.emit(lambda: self._set_busy(Msg.of("update.downloading", percent=percent), tool))
        return report

    def _set_busy(self, msg: Msg | None, tool: str | None = None) -> None:
        self.busy, self.busy_tool = msg, tool
        self.changed.emit()

    def _failed(self, e: Exception) -> None:
        msg_id = getattr(e, "msg_id", "update.apply_failed")
        self.log.core("ERROR", "update", f"update failed: {e}", msg_id)
        self.warning = Msg.of(msg_id)

    # ---- 版を選ぶ(§6) ----
    def versions(self, target: str) -> list[dict]:
        """選べる版を新しい順に。期限切れ・使用停止・今の本体で動かないもの・自分では入れ替えられないものは出さない。"""
        feed, up = self.feed, self.updater
        if feed is None or (target != "core" and target not in feed.tools):
            return []
        now = up.installed_version(target)
        newest = feed.core if target == "core" else best_tool(feed, target, up.version)
        out, seen = [], set()
        for r in (feed.core if target == "core" else feed.tools[target], *feed.past.get(target, ())):
            old = old_state(feed, target, r.version, up.now())
            if r.version in seen or blocked_reason(feed, target, r.version) is not None or old.state == "stop":
                continue
            if target == "core":
                plan = up.plan_switch(r)
                if newer(PIN_SINCE, r.version) or not plan.appliable:
                    continue
                size, settings = plan.package.size, up.core_settings(r.version)
            else:
                if not usable(r, feed, up.version):
                    continue
                size, settings = r.package.size, up.tool_settings(target, r.version)
            seen.add(r.version)
            out.append({"release": r, "latest": newest is not None and r.version == newest.version,
                        "steady": feed.steady.get(target) == r.version, "left": old.left if old.since else None,
                        "newer": newer(r.version, now), "size": size, "settings": settings})
        return out

    def is_old(self, target: str) -> bool:
        return self.feed is not None and is_old(self.feed, target, self.updater.installed_version(target))

    def switch(self, target: str, row: dict, then: bool) -> None:
        """versions() の1つへ替える。最新でなければ、その版に固定する。then は、その版の頃の設定に戻すか。"""
        if self.busy:
            return
        self.warning = None
        settings = row["settings"] if then else None
        if target == "core":
            self._start_core(self.updater.plan_switch(row["release"]), not row["latest"], settings)
        else:
            self._switch_tool(row["release"], not row["latest"], settings)

    # ---- 引き継ぎ(§4.5) ----
    def names(self, ids) -> str:
        return handover_names(self.model.i18n, self.feed, ids)

    def _have(self) -> dict[str, str]:
        return {pid: p["manifest"].version for pid, p in self.model.plugins().items()}

    def excluded(self) -> set[str]:
        """単独では入れさせないツール。入れると、同じ働きのものが二重になる。"""
        have = self._have()
        return held(self.feed, have) | replaced(self.feed, have)

    def _passing(self, pid: str) -> Handover | None:
        """次の起動で、ほかのツールに引き継がれる元のツールか。固定していて、引き継いでいないときも返す。"""
        have = self._have()
        return next((h for h in (self.feed.handovers if self.feed else ()) if pid in h.gone and pid in h.waiting(have)
                     and all(t in self.feed.tools or t in self.feed.past for t in h.to)), None)

    def forward(self, pid: str) -> Handover | None:
        """引き継ぐ前の版に固定しているツールの、引き継ぐ先。"""
        h = next((h for h in (self.feed.handovers if self.feed else ()) if pid in h.waiting(self._have())), None)
        return h if h is not None and pid in self.updater.pins else None

    def back(self, pid: str) -> Handover | None:
        """引き継ぐ前の組み合わせに戻せるツールか。古い版を使えるようにしたときと、まだ一度も動いていないときに戻せる。"""
        for h in self.feed.handovers if self.feed else ():
            if pid in h.to and h.done(self._have()):
                fresh = pid in (self.updater.handed.get(h.key) or {}).get("waiting", [])
                p = self.model.plugins().get(pid)
                if (self.updater.allow_old or (fresh and p is not None and p["state"] == "error")) \
                        and self.updater.plan_back(self.feed, h):
                    return h
        return None

    def back_ids(self, h: Handover) -> list[str]:
        return list(self.updater.plan_back(self.feed, h) or ())

    def hand(self, h: Handover, back: bool) -> None:
        """引き継ぐ前へ戻す・引き継ぎ直す。本体を起動し直し、ツールが動いていないうちに入れ替える。"""
        if self.busy or not self.enabled:
            return
        try:
            if back:
                self.updater.save_status(hand_back=h.key)
            else:
                self.updater.save_status(pins={k: v for k, v in self.updater.pins.items() if k not in h.ids} or None)
        except OSError as e:
            self._failed(e)
            self.changed.emit()
            return
        self.restarting = True
        QApplication.instance().quit()

    def _note_running(self) -> None:
        """引き継いだ先のツールが動いたら記録し、残しておいた元のツールを片付ける。"""
        if not any(r.get("waiting") for r in self.updater.handed.values()):
            return
        try:
            old = self.updater.tools_ran({pid for pid, p in self.model.plugins().items() if p["state"] == "running"})
        except OSError as e:
            self.log.core("WARN", "update", f"could not write status.json: {e}")
            return
        if old:
            threading.Thread(target=self.updater.clean_handed, args=(old,), name="handover-clean", daemon=True).start()

    def set_allow_old(self, on: bool) -> None:
        """「古い版を使えるようにする」。オフにしたら、固定をすべて外して最新に上げる。"""
        try:
            self.updater.set_allow_old(on)
            if not on and self.updater.pins:
                core = "core" in self.updater.pins
                self.updater.save_status(pins=None)
                plan = self.updater.plan_core(self.feed)
                if core and plan.appliable:
                    self._start_core(plan)               # ツールは、新しい本体で起動したときに上がる
                else:
                    self._recompute(then_tools=True)
        except OSError as e:
            self._failed(e)
        self.changed.emit()

    def _start_core(self, plan: CorePlan, pin: bool = False, settings=None) -> None:
        if not self.can_apply:
            return
        self._set_busy(Msg.of("update.checking"))

        def work():
            error = None
            try:
                self._join_background()
                self.updater.fetch_core(plan, self._progress())
            except (UpdateError, Cancelled, OSError) as e:
                error = e
            self._post.emit(lambda: done(error))

        def done(error):
            if error is not None:
                self._failed(error)
                self._set_busy(None)
                return
            self._set_busy(Msg.of("update.installing"))
            self.pending = (plan, pin, settings)
            QApplication.instance().quit()           # 全ツールを止めたあと finish() が入れ替え役を起動する
        threading.Thread(target=work, name="update-core", daemon=True).start()

    def finish(self) -> None:
        """本体の終了処理の最後(全ツールを止め、state.json を書いたあと)に呼ぶ。"""
        self._stop_background.set()
        if self.restarting:
            self.updater.restart()
            return
        if self.pending is None:
            return
        try:
            self.updater.finish_core(*self.pending)
        except (UpdateError, OSError) as e:
            self._failed(e)
            self.updater.restart(self.warning.id)

    # ---- ツール(§4.3・§4.4) ----
    def _start_tools(self, tools: list[ToolRelease]) -> None:
        self._set_busy(Msg.of("update.checking"))

        def work():
            errors, count = [], 0
            self._join_background()
            for tool in tools:
                try:
                    staged = self.updater.fetch_tool(tool, self._progress(tool.id))
                except (UpdateError, Cancelled, OSError) as e:
                    errors.append(e)
                    continue
                self._post.emit(lambda: self._set_busy(Msg.of("update.installing")))
                ended, result = threading.Event(), []
                self.model.pm.replace_plugin(tool.id, lambda t=tool, s=staged: self.updater.install_tool(t, s),
                                             lambda e, r=result, ev=ended: (r.append(e), ev.set()))
                ended.wait()
                if result[0] is not None:
                    errors.append(result[0])
                else:
                    count += 1
            self._post.emit(lambda: self._tools_done(errors, Msg.of("update.tools_done", count=count) if count else None))
        threading.Thread(target=work, name="update-tools", daemon=True).start()

    def _tools_done(self, errors: list, done: Msg | None) -> None:
        for e in errors:
            self._failed(e)
        self._set_busy(None)
        if done:
            self.model.core_op(done)
        self._recompute()

    def restore_source(self, pid: str) -> ToolRelease | str | None:
        """「配布時の状態に戻す」で入れるもの。更新情報のツールか、同梱版が同じか新しければ "bundled"。無ければ None。"""
        pinned = self.updater.pins.get(pid)
        if pinned and self.feed is not None:             # 固定している版のまま、配布時の状態に戻す
            found = next((t for t in self.feed.past.get(pid, ()) if t.version == pinned), None)
            if found is not None:
                return found
        tool = (self.feed.tools.get(pid) or next(iter(self.feed.past.get(pid, ())), None)) if self.feed is not None else None
        if tool is not None and not usable(tool, self.feed, self.updater.version):
            tool = None
        if pid in bundled.bundled_ids():
            version = bundled.version_text(bundled.paths.BUNDLED_PLUGINS_DIR / pid)
            if tool is None or not newer(tool.version, version):
                return "bundled"
        return tool

    def restore(self, pid: str) -> None:
        """書き換えられた配布ツールを、配布版で上書きする(17_tool_guard.md §2.3)。起動はしない。"""
        source = self.restore_source(pid)
        if self.busy or source is None:
            return
        self.warning = None
        self._set_busy(Msg.of("update.checking"), pid)
        name = self.model.name(pid)

        def work():
            errors = []
            self._join_background()
            try:
                if source == "bundled":
                    def swap():
                        bundled.redeploy(pid)
                else:
                    staged = self.updater.fetch_tool(source, self._progress(pid))

                    def swap():
                        self.updater.install_tool(source, staged, restore=True)
                ended, result = threading.Event(), []
                self.model.pm.replace_plugin(pid, swap, lambda e: (result.append(e), ended.set()))
                ended.wait()
                errors += [e for e in result if e is not None]
            except (UpdateError, Cancelled, OSError) as e:
                errors.append(e)
            self._post.emit(lambda: self._tools_done(errors, None if errors else Msg.of("update.tool_restored", name=name)))
        threading.Thread(target=work, name="update-restore", daemon=True).start()

    def _switch_tool(self, tool: ToolRelease, pin: bool, settings) -> None:
        self._set_busy(Msg.of("update.checking"), tool.id)
        name = self.model.name(tool.id)

        def work():
            errors = []
            self._join_background()
            try:
                staged = self.updater.fetch_tool(tool, self._progress(tool.id))

                def swap():
                    self.updater.install_tool(tool, staged, settings=settings)
                    self.updater.set_pin(tool.id, tool.version if pin else None)
                ended, result = threading.Event(), []
                self.model.pm.replace_plugin(tool.id, swap, lambda e: (result.append(e), ended.set()))
                ended.wait()
                errors += [e for e in result if e is not None]
            except (UpdateError, Cancelled, OSError) as e:
                errors.append(e)
            done = None if errors else Msg.of("update.tool_switched", name=name, version=tool.version)
            self._post.emit(lambda: self._tools_done(errors, done))
        threading.Thread(target=work, name="update-switch", daemon=True).start()

    def add(self, tool: ToolRelease) -> None:
        """「ツールを追加」。起動はしない。"""
        if self.busy:
            return
        self.warning = None
        self._set_busy(Msg.of("update.checking"), tool.id)

        def work():
            errors = []
            self._join_background()
            try:
                staged = self.updater.fetch_tool(tool, self._progress(tool.id))
                if tool.id in self.updater.installed_ids():     # 取得している間に利用者が置いた
                    raise UpdateError("update.apply_failed", f"'{tool.id}' already exists")
                self.updater.install_tool(tool, staged)
            except (UpdateError, Cancelled, OSError) as e:
                errors.append(e)
            self.model.pm.scan()
            name = self.text(tool.name, tool.id)
            self._post.emit(lambda: self._tools_done(errors, None if errors else Msg.of("update.tool_added", name=name)))
        threading.Thread(target=work, name="update-add", daemon=True).start()
