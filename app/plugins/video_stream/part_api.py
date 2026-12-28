"""画面(webview)から呼ばれる API(doc_v2/standard_plugins/video_stream/ui.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import time

import appaudio
import approute
import audio
import webview2
import config as C
import probe as P


def copy_to_clipboard(text: str) -> bool:
    """文字をクリップボードへ写す(ui.md §1.4)。**本体の webview はページからクリップボードに書かせない**ので、
    ページではなくここで写す。他のアプリと競合して一時的に開けないことがあるので、短い間隔で数回だけ試し直す。"""
    try:
        import win32clipboard
    except ImportError:
        return False
    for _ in range(5):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32clipboard.CF_UNICODETEXT)
            finally:
                win32clipboard.CloseClipboard()
            return True
        except Exception:  # noqa: BLE001
            time.sleep(0.05)
    return False


class ApiMixin:
    # ---- webview の API ----
    def api_state(self, _q, _b) -> dict:
        devices = self.probe.devices()
        sound = audio.devices()
        return {
            "theme": self.launcher.theme, "lang": self.cat.tag, "version": self.version,
            "config": self.cfg,
            "caps": {
                "ffmpeg": self.probe.version, "ffmpeg_error": self.probe.error,
                # WebView2 を選べるか(選べないときは理由を画面に出す)
                "webview2": webview2.available(), "webview2_version": webview2.version(),
                "capture": {"ok": not self.wgc_missing, "reason": self.wgc_missing,
                            "adapter": (self.wgc_cap.adapter if self.wgc_cap else "")},
                "encoders": self.probe.available_encoders(),
                "hwaccels": sorted(self.probe.hwaccels),
                "soundcard": not sound.get("error"),
                "wgc": not self.wgc_missing, "camera": not self.mpv_missing,
                "mpv": "" if self.mpv_missing else str(self.mpv_exe),
                "app_audio": appaudio.supported(),        # 空なら使える。理由は画面に出す
                "route": approute.available(),
            },
            "devices": {
                "cameras": devices["video"],
                "loopback": sound["loopback"], "input": sound["input"],
                "outputs": audio.outputs(),
                "monitors": self.probe.monitors(),
            },
            "presets": {"sizes": [{"key": key, "size": C.size_text(w, h)}
                                  for key, w, h in C.SIZE_PRESETS],
                        "web_sizes": [C.size_text(w, h) for w, h in C.WEB_SIZES],
                        "fps": list(C.FPS_CHOICES),
                        "audio_bitrates": list(C.AUDIO_BITRATES),
                        # 配信先のプリセット。固定の配信アドレスと、動画ビットレートの上限
                        "destinations": C.DESTINATION_PRESETS},
        }

    def api_live(self, query, _b) -> dict:
        if query.get("preview") == "1":                   # 画面がプレビューを見ている間だけ取り込みを動かす
            self.preview_wanted_at = time.monotonic()
        # mpv のログと起動の引数も、符号化役のものと並べて出す
        reader = self.mpv
        logs = sorted([dict(item, src="encoder") for item in self.encoder.log_tail(self.cfg["log_lines"])]
                      + [dict(item, src="reader")
                         for item in (reader.log_tail(self.cfg["log_lines"]) if reader else [])],
                      key=lambda item: item["at"])[-self.cfg["log_lines"]:]
        player = self.player
        return {
            "theme": self.launcher.theme, "lang": self.cat.tag,
            "state": self.state(), "encoder_state": self.encoder.state,
            "live": self.live, "streaming": self.streaming,
            "timer": self.stop_timer.info(time.monotonic()),
            "error": self.error, "reason": self.reason_text(self.error),
            "attempt": self.encoder.attempt,
            "uptime_s": round(self.encoder.uptime(), 1), "stats": self.stats(),
            "notes": self.live_notes(),
            "command": "\n".join(c for c in (reader.command if reader else "",
                                             self.encoder.command if self.streaming else "") if c),
            "log": logs,
            "destination": C.safe_destination(self.cfg),
            "used": {k: v for k, v in self.used.items() if k != "target"},
            "target": self.used.get("target", {}),
            "preview": self.preview_info(player),
            "play": self.play_info(),
            "mpv": self.mpv_info(),
            "capture": self.capture_stats(),
            "pacing": self.pace_stats(),
            "image": self.image_info(),
            "feed": self.feed_stats(),
            # 実測と並べる設定の値。配信中は、その配信が実際に使っている大きさとフレーム率
            "want": self.wanted_values(),
            # 配信元は自動で待機中へ移ることがある。ページは1秒ごとのこれで気づく
            "source": self.cfg["source"],
            "standby": {"reason": self.reason_text(self.standby_reason)},
            "muted": self.muted,
            # 取り込めない理由。プレビューの枠にそのまま出す(ui.md §1)
            "capture_reason": self.reason_text(self.capture_error) if self.capture_blocked() else "",
            # レベルゲージは、直近1秒を10等分したピークをそのまま渡す。
            # ページはこれを100msずつ再生して幅だけを動かす(ui.md §1.2)
            "audio": {"error": self.capture.error if self.capture else "",
                      "device": self.capture.device_name if self.capture else "",
                      "kind": C.audio_kind(self.cfg),
                      "levels": self.capture.levels() if self.capture else [],
                      # レベルゲージを出せるか。無音の音源と、取り込めていない音源では出さない
                      "metered": bool(self.capture is not None and self.capture.kind != "none"
                                      and self.capture.flowing()),
                      "flow": self.audio_stats(),
                      "muted": self.audio_muted(), "mute_locked": self.audio_mute_locked(),
                      # 出力先を変えられていないときの理由。確かめられないまま試し直している間だけ出す
                      "route_error": self.route_error()},
            "browser": {**self.browser.info(), "opening": self.browser_opening},
        }

    def wanted_values(self) -> dict:
        v, a, feed = self.cfg["video"], self.cfg["audio"], self.feed
        width, height = feed.size if feed is not None else (v["width"], v["height"])
        return {"width": width, "height": height, "fps": feed.fps if feed is not None else v["fps"],
                "bitrate_kbps": v["bitrate_kbps"],
                "audio_bitrate_kbps": a["bitrate_kbps"]}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def api_save(self, _q, body: dict) -> dict:
        before, after = self.cfg, C.merge(self.cfg, body.get("config"))
        switching = self.switches_source(before, after)
        if switching:
            self.set_muted(True)                            # 新しい設定を見せる前に効かせる(switches_source)
        self.cfg = after
        f = self.cfg["file"]
        if before["file"]["path"] != f["path"] and f["path"]:
            f["folder"] = C.file_folder(f["path"])      # ファイルを指したら、そのファイルのフォルダ(behaviour_source.md §2.1)
            self.picker.forget(f["path"])               # 一覧から手で選んだものは、シャッフルのこの周から外す
        if before["file"]["mode"] != f["mode"] or before["file"]["folder"] != f["folder"]:
            self.picker.reset()
        error = self.save_config()
        if before["web"]["engine"] != self.cfg["web"]["engine"]:
            self.switch_browser()
        elif self.browser.running() and before["web"] != self.cfg["web"]:
            self.browser.apply(self.cfg["web"])
        if before["source"] != self.cfg["source"]:
            self.standby_reason, self.source_live = "", ""
        if switching or before["source"] != self.cfg["source"]:
            self.update_media()
            self.apply_mute()                               # 待機中に入るのはその場で効かせる
        if before["source"] != "standby" and self.cfg["source"] == "standby" and self.feed is not None:
            # 待機中は取り込みを作らないので、落ち着くのを待たずに外す。配信とプレビューが同時に切り替わる
            self.ensure_producer(self.resolve_target())
        if before["file"]["path"] != self.cfg["file"]["path"]:
            self.file_seek, self.file_paused = 0.0, False   # 別のファイルは先頭から
        return {"ok": not error, "error": error, "config": self.cfg}

    @staticmethod
    def switches_source(before: dict, after: dict) -> bool:
        """配信ミュートを入れる切り替えか(behaviour.md §3)。待機中以外の配信元へ切り替えたときと、
        同じ配信元の中で対象を選び直したとき。

        **ミュートは設定を書き換える前に入れる。** 取り込み対象は `target_loop` が設定から取り直すので、
        設定を先に書き換えると、ミュートが効くまでの間に新しい映像が配信に出る。"""
        if before["source"] != after["source"]:
            return after["source"] != "standby"
        return C.selected_target(before) != C.selected_target(after)

    def api_reset(self, _q, _b) -> dict:
        """「既定値に戻す」は設定のタブの値だけを戻す。**プロファイルは残す**(ui_settings.md §1)。"""
        self.cfg = C.validate({"profiles": self.cfg["profiles"], "profile": self.cfg["profile"]})
        return {"ok": not self.save_config(), "config": self.cfg}

    def api_profile(self, _q, body: dict) -> dict:
        """プロファイルの作成・複製・編集・移動・削除・選択(behaviour_profile.md §1)。どれもすぐ保存する。

        **配信中は、選び直すことと、配信に使っているプロファイルの編集・削除を断る**(`streaming`)。
        ほかのプロファイルの作成・複製・編集・移動・削除はできる。"""
        op, pid = str(body.get("op", "")), str(body.get("id", ""))
        made = ""
        if self.streaming and (op == "select" and pid != self.cfg["profile"]
                               or op in ("update", "delete") and pid == self.cfg["profile"]):
            return {"ok": False, "error": "streaming", "id": "", "config": self.cfg}
        if op == "create":
            self.cfg, made = C.save_profile(self.cfg, C.draft_profile(str(body.get("name", ""))))
        elif op == "duplicate":
            self.cfg, made = C.duplicate_profile(self.cfg, pid, str(body.get("name", "")))
        elif op == "update":
            self.cfg = C.update_profile(self.cfg, pid, body.get("patch"))
        elif op == "move":
            self.cfg = C.move_profile(self.cfg, pid, int(body.get("delta") or 0))
        elif op == "delete":
            self.cfg = C.delete_profile(self.cfg, pid)
        elif op == "select":
            self.cfg = C.select_profile(self.cfg, pid)
        else:
            return {"ok": False, "error": "unknown_op", "config": self.cfg}
        if self.error == "profile_missing" and self.cfg["profiles"]:
            self.error = ""
            self.report_status()
        error = self.save_config()
        return {"ok": not error and (op not in ("create", "duplicate") or bool(made)),
                "error": error, "id": made, "config": self.cfg}

    def api_action(self, _q, body: dict) -> dict:
        op = str(body.get("op", ""))
        if op == "start":
            return self.start()
        if op == "stop":
            return self.stop()
        if op == "extend":
            return self.extend_timer()
        if op == "reset_counters":
            return self.reset_counters(str(body.get("section", "all")))
        if op == "mute":
            return self.set_muted(body.get("on", not self.muted))
        if op == "mute_audio":
            return self.set_audio_muted(body.get("on", not self.audio_mute))
        if op == "devices":
            found = self.probe.devices(refresh=True)
            return {"ok": True, "cameras": found["video"],
                    "monitors": self.probe.monitors()}
        if op == "windows":
            return self.pick_windows()
        if op in ("play", "pause", "seek"):
            return self.play_control(op, body)
        if op == "browse":
            return self.browse(str(body.get("what", "file")))
        if op == "folder":
            return self.folder_list()
        if op == "copy":
            return {"ok": copy_to_clipboard(str(body.get("text", "")))}
        return {"ok": False, "error": "unknown op"}

    def pick_windows(self) -> dict:
        """ウィンドウの一覧を、窓ごとに1枚取り直した絵と一緒に返す(behaviour_capture.md §10)。
        取り込みが使えない PC では、どの窓も配信できないので空で返し、理由を添える。"""
        if self.wgc_missing:
            return {"ok": True, "windows": [], "gen": self.thumbs.gen,
                    "reason": self.reason_text("capture_unavailable")}
        found = self.thumbs.refresh(P.list_windows(pick=True))
        return {"ok": True, "gen": self.thumbs.gen,
                "windows": [{"hwnd": w["hwnd"], "title": w["title"], "minimized": w["minimized"],
                             "thumb": w["thumb"]} for w in found]}

    def api_thumb(self, query: dict, _b) -> tuple:
        try:
            image = self.thumbs.image(int(query.get("hwnd", 0)), int(query.get("gen", -1)))
        except ValueError:
            image = None
        return image, "image/bmp"

    def api_embed(self, _q, body: dict) -> dict:
        """ページが知らせる枠の位置。見えている間は定期的に・スクロールや大きさの変化のたびに届く。"""
        self.embed_report = dict(body)
        self.embed_seen_at = time.monotonic()
        self.preview_wanted_at = time.monotonic()
        if body.get("visible") and self.capture_alive():
            if not self.ensure_player():
                return {"ok": False, "error": self.reason_text(self.embed_error)}
        return dict(self.place_player(body), ok=True)

    def api_popup(self, _q, _b) -> dict:
        """動作状況を別窓で開く。開いていれば手前に出す(ui_status.md §5)。"""
        error = self.status_window.open(self.ui_url + "?popup=status")
        return {"ok": not error, "error": error}
