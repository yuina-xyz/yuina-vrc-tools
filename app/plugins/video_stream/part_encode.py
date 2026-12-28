"""符号化役の組み立てと、配信の開始・停止・停止タイマー・配信中の知らせ(doc_v2/standard_plugins/video_stream/behaviour_encode.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import json
import time

import config as C
import pipeline

LIVE_TOPIC = "button.out.stream.live"
# 配信元は変えず、待機画面を配信したまま待つ理由(behaviour_web.md §11)
STANDBY_WAIT_ERRORS = ("browser_not_running", "browser_not_ready")


class EncodeMixin:
    # ---- ffmpeg の能力 ----
    def caps(self, force_software: bool = False) -> dict:
        v = self.cfg["video"]
        want = "software" if force_software else v["encoder"]
        name, kind = self.probe.video_encoder(v["codec"], want)
        return {"video_encoder": name, "video_kind": kind,
                "audio_encoder": self.probe.audio_encoder(C.AUDIO_CODEC),
                "hwaccels": self.probe.hwaccels}

    # ---- 符号化役(配信している間だけ) ----
    def current_capture_key(self) -> str:
        """変わったら**取り込み役**を作り直す内容。

        **取り込み対象(どの画面・どの窓)は入れない。** 対象は土台が差し替えるので、
        渡し役も符号化役も止めずに切り替わる(behaviour_capture.md §7)。"""
        v, target = self.cfg["video"], self.resolve_target()
        return json.dumps([self.cfg["source"], self.cfg["camera"], self.cfg["file"],
                           target.get("standby", {}),
                           v["width"], v["height"], v["fps"],
                           self.cfg["capture"], target.get("error")], ensure_ascii=False, sort_keys=True)

    def stream_settings_key(self) -> str:
        """変わったら**符号化役**を起動し直す設定。配信中は入れ直さないので、
        次に始めたときから効く(behaviour.md §2.1)。"""
        a = self.cfg["audio"]
        # 何の音を取り込むかは配信中でもすぐ変わるので入れない(behaviour_audio.md §2)
        return json.dumps([self.cfg["video"], a["bitrate_kbps"], a["offset_ms"], self.cfg["output"],
                           self.cfg["extra_args"]], ensure_ascii=False, sort_keys=True)

    def encoder_plan(self, attempt: int, log_tail: list) -> dict:
        """入り直すたびに組み立て直す。2回目以降は符号化を1段ずつ落とす(behaviour_encode.md §6)。
        入力のパイプも作り直す(前のパイプは ffmpeg が閉じた時点で終わっている)。"""
        self.degraded = []
        text = " ".join(item.get("text", "") for item in log_tail).lower()
        if attempt >= 1:
            encoder_failed = any(w in text for w in ("nvenc", "qsv", "amf", "encoder", "driver"))
            if encoder_failed or attempt >= 2:
                self.degraded.append("encoder_software")
        target = self.ensure_producer(self.resolve_target())
        caps = self.caps(force_software="encoder_software" in self.degraded)
        feed = self.feed
        # ブラウザをまだ開いていないだけなら、待機画面を流しながら始める(behaviour_web.md §11)
        blocked = target.get("error", "") not in ("",) + STANDBY_WAIT_ERRORS
        pipe = feed.serve() if feed is not None and not blocked else ""
        dest = C.destination(self.cfg)
        # 映像のパイプを出せないときは配信そのものが始まらないので、音のパイプも作らない
        plan = pipeline.build_encoder(self.cfg, caps, {"pipe": pipe, "size": feed.size if feed else ()},
                                      dest, audio_pipe=self.serve_audio() if pipe else "")
        if blocked:
            plan["error"] = target["error"]
        plan["command"] = pipeline.command_text(self.probe.exe or "ffmpeg", plan["args"],
                                                dest, C.safe_destination(self.cfg))
        self.notes = plan["notes"] + self.degraded
        self.error = plan["error"]
        self.used.update({"encoder": caps["video_encoder"], "kind": caps["video_kind"],
                          "audio": caps["audio_encoder"]})
        self.capture_key = self.current_capture_key()
        self.applied_key = self.stream_settings_key()
        return plan

    def on_encoder_event(self, kind: str, detail: str) -> None:
        if kind == "error" and self.streaming:
            self.error = detail
            self.streaming = False
            self.set_live(False)
        self.report_status()

    # ---- 配信の開始・停止 ----
    def start(self) -> dict:
        if self.streaming:
            return {"ok": True}
        self.error = ""
        # 起動直後に押されたときは、使える符号化器を調べ終わるまで待つ(最初から通る組み合わせで始める)
        self.probe.wait_scanned(6.0, verified=True)
        if not self.probe.ready():
            return {"ok": False, "error": self.probe.error or "ffmpeg_missing"}
        if not self.cfg["profiles"]:                      # 配信にはいつも選んだプロファイルを使う
            self.error = "profile_missing"
            self.report_status()
            return {"ok": False, "error": "profile_missing"}
        if self.cfg["source"] == "web" and not self.browser.running():
            self.open_browser(show=False)             # 開いている途中なら、それが済むのを待つ
        target_error = self.resolve_target().get("error", "")
        if target_error in STANDBY_WAIT_ERRORS:
            target_error = ""                             # 待機画面を配信して、開かれるのを待つ
        error = (target_error or ("" if self.caps()["video_encoder"] else "encoder_missing")
                 or ("" if C.destination(self.cfg) else "destination_missing"))
        if error:
            self.error = error
            self.report_status()
            return {"ok": False, "error": error}
        self.streaming = True
        self.stop_timer.start(time.monotonic())       # 始めるたびに残り1時間から数える
        self.encoder.exe = str(self.probe.exe)
        self.encoder.start(self.encoder_plan)
        self.set_live(True)
        self.report_status()
        return {"ok": True}

    def stop(self) -> dict:
        self.error = ""
        self.streaming = False
        self.stop_timer.clear()
        # 入力を閉じて、ffmpeg に書き終えさせてから止める。取り込み役はプレビューが要る間は動かし続ける
        self.encoder.stop(end_inputs=self.end_encoder_inputs)
        self.release_audio_feed()
        self.set_live(False)
        self.report_status()
        return {"ok": True}

    def extend_timer(self) -> dict:
        """停止タイマーを30分延ばす。残りが3時間を超えるときは断る(behaviour.md §2.2)。"""
        error = self.stop_timer.extend(time.monotonic()) if self.streaming else "not_streaming"
        return {"ok": not error, "error": error, "timer": self.stop_timer.info(time.monotonic())}

    def tick_timer(self) -> None:
        """残り時間が尽きたら配信を止める。符号化役が自分から終わったときは数えるのもやめる。"""
        if not self.streaming:
            self.stop_timer.clear()
        elif self.stop_timer.expired(time.monotonic()):
            self.launcher.log("info", "stop timer expired")
            self.stop()

    def end_encoder_inputs(self) -> None:
        """符号化役の入力(映像と音のパイプ)を閉じる。ffmpeg は入力の終わりを受け取り、
        ファイルを書き終えてから自分で終わる。**渡し役と音源は閉じない**(プレビューで使い続ける)。"""
        feed = self.feed
        if feed is not None:
            feed.end_writers()
        self.release_audio_feed()

    def set_live(self, live: bool) -> None:
        if live == self.live:
            return
        self.live = live
        self.launcher.publish(LIVE_TOPIC, b"\x01" if live else b"\x00")
        self.launcher.activity(live, self.cat.t("activity.live") if live else "")
        self.update_media()

    def update_media(self) -> None:
        items = []
        if self.live:
            items.append({"kind": "stream", "muted": self.audio_muted(),
                          "label": C.safe_destination(self.cfg)})
            if self.cfg["source"] in ("screen", "window", "web"):
                items.append({"kind": "screen", "muted": self.muted,   # 左ペインの screen は配信ミュート
                              "label": self.cat.t("source." + self.cfg["source"])})
            if C.audio_kind(self.cfg) == "custom" and self.cfg["audio"]["input"]:
                items.append({"kind": "mic", "muted": self.audio_muted(),
                              "label": self.cfg["audio"]["input_device"]})
        if items != self.media_shown:
            self.media_shown = items
            self.launcher.media(items)
