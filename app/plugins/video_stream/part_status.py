"""本体への報告と、動作状況の数値(リセット・10秒平均)(doc_v2/standard_plugins/video_stream/ui_status.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import json
import time

import config as C

STATUS_TOPIC = "state.out.stream.status"
# 動作状況のリセットで0に戻すもの(区分ごと・ui_status.md §3)。今の値(フレーム率・未読など)は戻さない
COUNTS = {
    "encoder": ("frame", "drop_frames", "dup_frames", "sent_bytes"),
    "capture": ("arrived", "rendered", "capped"),
    "pacing": ("sent", "repeats", "skipped", "forced", "moves", "jumps", "restamped", "smoothed", "readback_waits",
               "readback_failed"),
    "feed": ("arrived", "written", "duplicated", "behind"),
    "preview": (),                  # 表示役は vsp_reset_stats() で自分の値を0に戻す(差し引かない)
    "audio": ("written", "filled", "dropped"),
}
# 動作状況で「/秒(累計)」にする枚数・回数(区分ごと・ui_status.md §4)。10秒平均を添える
RATED = {
    "encoder": ("frame", "drop_frames", "dup_frames"),
    "capture": ("arrived", "rendered", "capped"),
    "pacing": ("sent", "repeats", "skipped", "forced", "restamped", "smoothed", "readback_waits"),
    "feed": ("arrived", "written", "duplicated", "behind"),
    "preview": ("gpu_frames", "cpu_frames", "presents", "presents_new", "drop_stale", "drop_limit",
                "drop_busy", "lock_timeouts"),
    "audio": ("written", "filled", "dropped"),
}


class StatusMixin:
    # ---- 本体への報告 ----
    def state(self) -> str:
        """画面に出す状態。配信中は符号化役の状態、それ以外は取り込み役が動いていれば preview。"""
        if self.streaming or self.encoder.state in ("retrying", "error"):
            return self.encoder.state
        if self.error:
            return "error"
        return "preview" if self.capture_alive() else "idle"

    def report_status(self) -> None:
        """本体へは ok / warn だけを送る。error を送ると本体はプラグインをエラー扱いにして画面を閉じ、
        起動し直すまで戻さない。配信できない理由はどれもこの画面で直せるため warn にする。"""
        state, detail = "ok", self.cat.t("status.idle")
        s = self.state()
        if s == "running":
            state, detail = "ok", self.cat.t("status.running", dest=C.safe_destination(self.cfg))
        elif s in ("retrying", "starting"):
            state, detail = "warn", self.cat.t("status.retrying", n=self.encoder.attempt)
        elif s == "error":
            state, detail = "warn", self.cat.t("status.error", reason=self.reason_text(self.error))
        elif not self.probe.ready():
            state, detail = "warn", self.cat.t("status.no_ffmpeg")
        self.launcher.status(state, detail)

    def live_notes(self) -> list:
        """画面に並べる短い札。ふだんと違う様子だけを出す(落とした設定・画像を読めなかった・
        RTMP で通らない形式・ミュート・待機画面への切り替え)。いつもの様子は各区分の表に出す。"""
        notes = list(self.notes) + list(self.reader_notes)
        if self.settings_pending():
            notes.append("settings_pending")
        if self.muted:
            notes.append("muted")
        elif self.audio_mute:
            notes.append("muted_audio")
        if self.capture_blocked():
            notes.append("standby_fallback")
        return notes

    def settings_pending(self) -> bool:
        """配信中に変えた映像・音声・配信先の設定が、この配信には効いていない
        (次に始めたときから効く・behaviour.md §2.1)。"""
        return self.streaming and self.stream_settings_key() != self.applied_key

    def reason_text(self, code: str) -> str:
        return self.cat.t("error." + code) if code else ""

    def stats(self, raw: bool = False) -> dict:
        """符号化役(符号化と送出)の値。取り込みと受け渡しの値は `capture_stats()` / `feed_stats()`。

        **遅れ**は、動かし始めてからの時間と FFmpeg の出力時刻の差である。起動にかかった分だけ
        初めから少しあり、符号化が配信フレーム率に追いつかないと増え続ける(behaviour_encode.md §6)。"""
        e = self.encoder.stats
        uptime, out_time = self.encoder.uptime(), e.get("out_time_s", 0.0)
        out = {"frame": e.get("frame", 0),
               "drop_frames": e.get("drop_frames", 0), "dup_frames": e.get("dup_frames", 0),
               "sent_bytes": e.get("sent_bytes", 0.0),
               "lag_s": round(uptime - out_time, 1) if uptime and out_time else None,
               "rates": self.rates.per_second_all("encoder"), **self.encoder_rates()}
        if raw:
            return out
        return self.counters.apply("encoder", (self.encoder, self.encoder.started_at), out)

    def encoder_rates(self) -> dict:
        """フレーム率・ビットレート・処理の速さ・送出量の10秒平均(ui_status.md §4)。10秒たつまでは None。

        フレーム率と処理の速さは実時間で、ビットレートは FFmpeg の出力時刻で割る(FFmpeg の `bitrate` と同じ割り方)。"""
        r = self.rates
        sent, out_time = r.delta("encoder", "sent_bytes"), r.delta("encoder", "out_time_s")
        return {"fps": r.per_second("encoder", "frame"),
                "speed": r.per_second("encoder", "out_time_s"),
                "bitrate_kbps": sent * 8 / 1000 / out_time if sent is not None and out_time else None,
                "sent_window_bytes": sent}

    def sample_rates(self) -> None:
        """10秒平均のために、積み上がる値を周期処理で取る(ui_status.md §4)。相手がいない区分は忘れる。

        画面のリセット(`counters.py`)を通さない値を使う。取り込みの土台の枚数は、画面と同じく
        「出した」「受け取られた」は1つ目の出口、「落とした」は全部の出口の合計である。"""
        now, r = time.monotonic(), self.rates
        e = self.encoder.stats
        if self.streaming and "at" in e:
            r.sample("encoder", (self.encoder, self.encoder.started_at), e["at"],
                     {k: e.get(k, 0.0) for k in RATED["encoder"] + ("sent_bytes", "out_time_s")})
        else:
            r.forget("encoder")
        cap = self.wgc_cap
        if cap is not None:
            c = self.capture_stats(raw=True)
            r.sample("capture", (cap,), now, {k: c[k] for k in RATED["capture"] if k in c})
            pc = self.pace_stats(raw=True)
            r.sample("pacing", (cap,), now, {k: pc[k] for k in RATED["pacing"] if k in pc})
        else:
            r.forget("capture")
            r.forget("pacing")
        feed = self.feed
        if feed is not None:
            f = self.feed_stats(raw=True)
            r.sample("feed", (feed,), now, {k: f[k] for k in RATED["feed"]})
        else:
            r.forget("feed")
        player = self.player
        if player is not None and player.alive():
            pv = player.stats()
            r.sample("preview", (player,), now, {k: pv[k] for k in RATED["preview"] if k in pv})
        else:
            r.forget("preview")
        audio_feed = self.audio_feed
        if audio_feed is not None:
            a = self.audio_stats(raw=True)
            r.sample("audio", (audio_feed, self.capture), now, {k: a[k] for k in RATED["audio"]})
        else:
            r.forget("audio")

    def reset_counters(self, section: str) -> dict:
        """動作状況のカウンターを0から数え直す(ui_status.md §3)。`all` なら全部。"""
        sections = tuple(COUNTS) if section == "all" else (section,)
        if not all(name in COUNTS for name in sections):
            return {"ok": False, "error": "unknown_section"}
        for name in sections:
            if name == "encoder":
                self.counters.mark(name, (self.encoder, self.encoder.started_at), self.stats(raw=True),
                                   COUNTS[name])
            elif name == "capture":
                self.counters.mark(name, (self.wgc_cap,), self.capture_stats(raw=True), COUNTS[name])
            elif name == "pacing" and self.wgc_cap is not None:
                self.counters.mark(name, (self.wgc_cap,), self.pace_stats(raw=True), COUNTS[name])
            elif name == "feed" and self.feed is not None:
                self.counters.mark(name, (self.feed,), self.feed_stats(raw=True), COUNTS[name])
            elif name == "audio" and self.audio_feed is not None:
                self.counters.mark(name, (self.audio_feed, self.capture), self.audio_stats(raw=True),
                                   COUNTS[name])
            elif name == "preview":
                with self.player_lock:
                    if self.player is not None and self.player.alive():
                        self.player.reset_stats()
        return {"ok": True}

    def publish_state(self) -> None:
        s = self.stats(raw=True)                    # 他のツールへは、画面のリセットと関係なく数えた値
        self.launcher.publish(STATUS_TOPIC, json.dumps({
            "schema_version": 1, "at": time.time(), "live": self.live, "state": self.state(),
            "source": self.cfg["source"], "destination": C.safe_destination(self.cfg),
            "width": self.cfg["video"]["width"], "height": self.cfg["video"]["height"],
            "fps": round(s["fps"] or 0.0, 2), "bitrate_kbps": round(s["bitrate_kbps"] or 0.0),
            "dropped": int(s.get("drop_frames", 0)), "uptime_s": round(self.encoder.uptime(), 1),
            "encoder": self.used.get("encoder", ""),
        }, ensure_ascii=False).encode("utf-8"))
