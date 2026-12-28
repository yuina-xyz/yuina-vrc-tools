"""音源の出し入れと、アプリごとの出力先の振り分け(doc_v2/standard_plugins/video_stream/behaviour_audio.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import time
from pathlib import Path

import appaudio
import approute
import audio
import config as C
import rawpipe

ROUTE_GRACE_S = 3.0                      # 出力先の振り分けがこれだけ確かめられなければ、理由を出す(behaviour_audio.md §5)


class AudioMixin:
    # ---- 音声(behaviour_audio.md §1) ----
    def ensure_audio(self):
        """音源を、いまの設定と配信元に合わせて出し入れする。

        **配信していなくても、「配信」の画面を見ている間は動かす。** レベルゲージは
        配信を始める前に音を確かめるためのものなので、そこで止めては用をなさない(ui.md §1.2)。"""
        kind = C.audio_kind(self.cfg)
        with self.audio_lock:
            # 無音でも、選んだもの(カスタムで何も入れていない等)で理由が変わるので鍵に入れる
            key = (kind, C.source_audio(self.cfg), tuple(C.custom_parts(self.cfg)) if kind == "custom" else (),
                   (self.cfg["file"]["path"], self.file_audio_error()) if kind in ("file", "app_file") else "")
            if self.capture is not None and not self.capture.closed and key == self.audio_key:
                return self.capture
            # **新しい音源を作ってから差し替える。** 先に外すと、作っている間(アプリ音声では
            # COM の読み込みに 0.1秒ほどかかる)音の出どころが無くなり、その分だけずれる
            source = self.make_source(kind)
            source.set_muted(self.audio_muted())
            old, self.capture = self.capture, source
            self.audio_key = key
            if old is not None:
                old.close()
            if source.error:
                self.launcher.log("info", "audio: " + source.error)
            return source

    def make_source(self, kind: str):
        muted = self.audio_muted()
        if kind == "custom":
            # PC の音と入力の音。1つならそのまま、2つなら足し合わせる(behaviour_audio.md §2.1)
            parts = C.custom_parts(self.cfg)
            return audio.Device(*parts[0], muted) if len(parts) == 1 else audio.Mix(parts, muted)
        if kind in ("app_window", "app_web"):
            # 画面に出す名前。Web 画面はいま開いているページ(設定には残らない)
            label = (self.browser.state.get("title") or self.browser.state.get("url", "")
                     if kind == "app_web" else self.cfg["window"]["title"])
            if kind == "app_web":
                # **自前の窓はこのプラグインのプロセスのもので、ページの音はブラウザのプロセスが鳴らす**
                # (behaviour_audio.md §3)。窓からプロセスを引くと、無音しか取れない
                return audio.App(lambda: self.browser.pid(), label, muted)
            return audio.App(lambda: appaudio.pid_of_window(self.bound_hwnd), label, muted)
        if kind in ("file", "app_file"):
            # 動画の音は mpv が鳴らす。ウィンドウと同じくプロセスループバックで取る(behaviour_audio.md §4)
            error = self.file_audio_error()
            if error:
                return audio.Silence(muted, error=error)
            return audio.App(lambda: appaudio.pid_of_window(self.bound_hwnd), Path(self.cfg["file"]["path"]).name,
                             muted)
        # 無音。「カスタム」で何も入れていないときだけ理由を出す
        empty = C.source_audio(self.cfg) == "custom"
        return audio.Silence(muted, error="custom_empty" if empty else "")

    def file_audio_error(self) -> str:
        """ファイルの音声を使えない理由。空なら使える(behaviour_audio.md §4)。"""
        path = self.cfg["file"]["path"]
        if not path or not Path(path).is_file():
            return "file_missing"
        if C.is_still(path):
            return "file_no_audio"
        if not self.probe.media_has_audio(path):
            return "file_no_audio"
        return ""

    def release_audio(self) -> None:
        with self.audio_lock:
            capture, self.capture = self.capture, None
            self.audio_key = ()
        if capture is not None:
            capture.close()

    def serve_audio(self) -> str:
        """符号化役へ音を渡すパイプを1本用意し、その名前を返す。
        **入り直すたびに作り直す**(前のパイプは ffmpeg が閉じた時点で終わっている)。

        溜まっている音はここで捨てる。ffmpeg が配信先へつなぐまでの分をそのまま渡すと、
        その古い音が配信の先頭に貼り付き、以後ずっと音が遅れる(behaviour_audio.md §6)。
        **読むのは `Tap` 越し**なので、配信中に配信元が変わって音源が入れ替わっても続く。
        **無音でもパイプで渡す。** 配信中に配信元を変えると音も変わるので、入力の形を変えない(behaviour_audio.md §1)。"""
        self.release_audio_feed()
        source = self.ensure_audio()
        if source is not None:
            source.flush()
        self.audio_feed = rawpipe.PcmFeed(audio.block_bytes(), block_s=audio.BLOCK_MS / 1000.0)
        tap = audio.Tap(lambda: self.capture)
        return self.audio_feed.serve(tap.read)

    def release_audio_feed(self) -> None:
        feed, self.audio_feed = self.audio_feed, None
        if feed is not None:
            feed.close()

    def audio_stats(self, raw: bool = False) -> dict:
        """音の受け渡しの様子(behaviour_audio.md §9)。**未読が居座るなら、その分だけ音が遅れている。**"""
        feed, capture = self.audio_feed, self.capture
        if feed is None:
            return {}
        rate = C.SAMPLE_RATE * C.CHANNELS * C.PCM_SAMPLE_BYTES
        stats = feed.stats()
        out = {"written": stats["written"], "filled": stats["filled"],
               "dropped": capture.dropped if capture is not None else 0,
               "unread_ms": round(max(0, stats["unread"]) * 1000.0 / rate),
               "rates": self.rates.per_second_all("audio")}
        return out if raw else self.counters.apply("audio", (feed, capture), out)

    # ---- 出力先の振り分け(behaviour_audio.md §5) ----
    def apply_routes(self) -> None:
        """配信するアプリの音を、設定のオーディオデバイスへ流す。
        **exe 単位で Windows に残る**ので、対象が変わったら前のプロセスを必ず戻す。"""
        self.route("web", self.browser.pid(), self.cfg["web"]["audio_device"])
        hwnd = self.bound_hwnd if self.cfg["source"] == "window" else 0
        self.route("window", appaudio.pid_of_window(hwnd), self.cfg["window"]["audio_device"])
        # 動画の mpv は、**閉じるまで振り分けたままにする。** 設定の配信元で決めると、配信元を変えてから
        # mpv を閉じるまで(落ち着くのを待つ 0.8秒)の間、既定のスピーカーから鳴る。戻すのは `release_mpv`
        player = self.mpv
        if player is not None and player.alive() and self.mpv_key[:1] == ("file",):
            self.route("file", player.pid, self.cfg["file"]["audio_device"])

    def route(self, slot: str, pid: int, device_id: str) -> bool:
        """`slot` の相手の出力先を合わせる。**指定したあと読み戻して確かめられたときだけ済んだことにする**
        (`approute.set_output`)。確かめられなければ記録しないので、次の周期で試し直す。済んでいれば True。
        起動した直後のプロセスには効かないため、1回で済むとは限らない(behaviour_audio.md §5)。"""
        now = (int(pid or 0), str(device_id or ""))
        with self.route_lock:
            was = self.routed.get(slot, (0, ""))
            if was == now:
                return True
            # 前の相手を既定へ戻してから、次へ移る。同じ相手へ別のデバイスを書くときは上書きで済む
            if was[0] and was[1] != "" and (was[0] != now[0] or not now[1]):
                error = approute.reset(was[0])
                if error and was[0] == now[0]:
                    return self.route_failed(slot, now, error)
                # 相手が違うなら、戻せなくても次へ移る。前の相手は終わっていて指定が残る(音量ミキサーで戻せる)
            if now[0] and now[1]:
                error = approute.set_output(now[0], now[1])
                if error:
                    return self.route_failed(slot, now, error)
            self.routed[slot] = now
            waiting = self.route_waiting.pop(slot, None)
            if waiting is not None and waiting["logged"]:
                self.launcher.log("info", "audio route %s: applied" % slot)
            return True

    def route_failed(self, slot: str, target: tuple, error: str) -> bool:
        """確かめられなかった振り分け。**効いたかどうか分からない**ので、相手は同じ・デバイスは不明として残し、
        次の周期で試し直す。`ROUTE_GRACE_S` を過ぎても確かめられなければ、1回だけログに残し、理由を画面に出す。"""
        self.routed[slot] = (target[0], None)
        now = time.monotonic()
        waiting = self.route_waiting.get(slot)
        if waiting is None or waiting["target"] != target:
            waiting = self.route_waiting[slot] = {"target": target, "since": now, "logged": False}
        waiting["error"] = error
        if not waiting["logged"] and now - waiting["since"] >= ROUTE_GRACE_S:
            waiting["logged"] = True
            self.launcher.log("warn", "audio route %s: %s (retrying)" % (slot, error))
        return False

    def route_error(self) -> str:
        """出力先を変えられていない理由。`ROUTE_GRACE_S` 確かめられないものがある間だけ出す。"""
        now = time.monotonic()
        with self.route_lock:
            for waiting in self.route_waiting.values():
                if now - waiting["since"] >= ROUTE_GRACE_S:
                    return waiting["error"]
        return ""

    def clear_routes(self) -> None:
        """**対象が終わる前に戻す。** 終わってしまうと PID から exe を引けず、指定が残る。"""
        for slot in list(self.routed):
            self.route(slot, 0, "")
