"""取り込み先を決め、取り込み役と渡し役を出し入れする(doc_v2/standard_plugins/video_stream/behaviour_capture.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import config as C
import mpvplay
import pipeline
import probe as P
import images as images_mod
import rawpipe
import wgc

RETRY_S = 10.0                           # 作れなかった取り込み役を、次に試すまで
CAPTURE_SETTLE_S = 0.8                   # 取り込みの設定の変化が落ち着くのを待つ
CAPTURE_BLOCK_S = 1.0                    # 取り込めない状態がこれだけ続いたら、待機画面へ落とす
CAMERA_STALL_S = 5.0                     # カメラからこれだけ絵が来なければ、使えないとみなす


class CaptureMixin:
    # ---- 取り込み先を決める ----
    def resolve_target(self) -> dict:
        """いまの設定が指している取り込み先。画面・ウィンドウ・Web 画面は、
        同じ土台の「対象」が違うだけである(behaviour_capture.md §2)。"""
        src = self.cfg["source"]
        if C.uses_capture(self.cfg) and self.wgc_missing:
            return {"kind": src, "error": "capture_unavailable"}
        if C.uses_mpv(self.cfg) and self.mpv_missing:
            return {"kind": src, "error": self.mpv_missing}
        if src == "screen":
            monitors = self.probe.monitors()
            m = monitors[min(self.cfg["screen"]["monitor"], len(monitors) - 1)]
            if not m["handle"]:
                return {"kind": "screen", "error": "monitor_not_found"}
            return {"kind": "screen", "monitor": m, "title": m["name"],
                    "rect": {"x": m["x"], "y": m["y"], "width": m["width"], "height": m["height"]},
                    "capture": {"target": m["handle"], "target_kind": wgc.TARGET_MONITOR}}
        if src == "window":
            title = self.cfg["window"]["title"]
            found = P.find_window(title, self.cfg["window"]["hwnd"]) if title or self.cfg["window"]["hwnd"] else {}
            if not found:
                return {"kind": "window", "error": "window_not_found", "title": title}
            hwnd, title = found["hwnd"], found["title"]
            return {"kind": "window", "title": title, "hwnd": hwnd,
                    "rect": P.client_area(hwnd) or found,
                    "capture": {"target": hwnd, "target_kind": wgc.TARGET_WINDOW}}
        if src == "web":
            if not self.browser.running():
                return {"kind": "web", "error": "browser_not_running"}
            rect = self.browser.rect()                    # ページの表示領域(画面座標・実ピクセル)
            if not rect:
                return {"kind": "web", "error": "browser_not_ready"}
            return {"kind": "web", "title": self.browser.window_title(), "rect": rect,
                    "hwnd": self.browser.hwnd,
                    "capture": {"target": self.browser.hwnd, "target_kind": wgc.TARGET_WINDOW,
                                "rect_fn": self.web_src_rect}}
        if src == "camera":
            cam = self.cfg["camera"]
            if not cam["name"]:
                # まだ選んでいなければ、一覧の先頭のカメラを選んだことにして覚える(behaviour_source.md §4)
                cameras = self.probe.devices()["video"]
                if not cameras:
                    return {"kind": "camera", "error": "camera_not_found"}
                cam["name"] = cameras[0]
                self.save_config()
            if cam["name"] not in self.probe.devices()["video"]:
                return {"kind": "camera", "error": "camera_not_found", "title": cam["name"]}
            return self.with_mpv({"kind": "camera", "title": cam["name"],
                                  "mpv": {"kind": "camera", "source": mpvplay.camera_url(cam["name"]),
                                          "args": mpvplay.camera_options(cam)}})
        if src == "standby":
            return self.standby_target()
        path = Path(self.cfg["file"]["path"]) if self.cfg["file"]["path"] else None
        if path is None or not path.is_file():
            return {"kind": "file", "error": "file_missing"}
        if C.is_still(path):
            return {"kind": "file", "title": path.name, "path": str(path), "still": True}
        f = self.cfg["file"]
        return self.with_mpv({"kind": "file", "title": path.name, "movie": str(path),
                              "mpv": {"kind": "file", "source": str(path),
                                      "args": ["--hwdec=" + mpvplay.HWDEC[self.cfg["capture"]["decode_hw"]]],
                                      "loop": f["mode"] == "repeat"}})

    def with_mpv(self, target: dict) -> dict:
        """mpv が今それを開いていれば、その窓を取り込みの対象として足す。**ここでは mpv を起動しない**
        (`target_loop` が 0.5秒ごとに呼ぶ)。起動するのは `bind_mpv` である。"""
        player = self.mpv
        if player is not None and player.alive() and self.mpv_media == target["mpv"]["source"]:
            target = dict(target, hwnd=player.hwnd,
                          capture={"target": player.hwnd, "target_kind": wgc.TARGET_WINDOW})
        return target

    def standby_target(self) -> dict:
        """配信元が「待機中」のときの行き先(behaviour_image.md §3)。取り込みは持たない。"""
        path, missing = images_mod.Bank.role_path(self.cfg, images_mod.STANDBY)
        return {"kind": "standby", "title": Path(path).name,
                "standby": {"image": path, "missing": missing}}

    def web_src_rect(self) -> tuple:
        """配信用ブラウザの窓の中から切り出す四角(クライアント領域からの相対・behaviour_web.md §10)。

        **ツールバーの高さと枠の大きさで決まる**ので、窓の位置を測り直す必要は無い。
        """
        return self.browser.page_rect_client()

    # ---- 渡し役と取り込み役 ----
    def feed_size(self) -> tuple:
        """表示役へ渡す絵の大きさ。**渡し役の大きさである。** 配信中に配信サイズを変えても渡し役は
        変わらないので、設定から取ると、渡される絵と違う大きさを表示役に教えてしまう(behaviour.md §2.1)。"""
        v = self.cfg["video"]
        return self.feed.size if self.feed is not None else (v["width"], v["height"])

    def capture_streams(self, size: tuple) -> list:
        """取り込みの土台に宣言する出力。**配信用の NV12 の1本だけ**である(behaviour_capture.md §4)。
        表示役へは同じ NV12 を、変換するたびに VRAM のまま共有テクスチャで渡す(`wire_preview`)。"""
        return [wgc.StreamSpec(size[0], size[1], wgc.FMT_NV12, name="main")]

    def ensure_feed(self):
        """渡し役。配信サイズ・フレーム率が変わったら作り直す。
        **配信中は作り直さない**(符号化役の入力の大きさが変わってしまうため・behaviour.md §1)。"""
        v = self.cfg["video"]
        key = (v["width"], v["height"], v["fps"])
        if self.feed is not None and not self.feed.closed:
            if key == self.feed_key or self.streaming:
                return self.feed
        if self.feed is not None:
            self.release_source()
        self.feed = rawpipe.Feed(size=(key[0], key[1]), pix=pipeline.FEED_PIX, fps=key[2], kind="feed")
        self.feed_key = key
        return self.feed

    def ensure_producer(self, target: dict) -> dict:
        """いまの配信元の取り込み役を渡し役へつなぐ。**符号化役は止めない**(behaviour_capture.md §7)。"""
        with self.binding:
            bound = self._bind(target)
            # 画面の「取り込み」の行。関数と取り込みの下ごしらえは出さない
            self.used["target"] = {k: v for k, v in bound.items() if k not in ("capture", "camera")}
        # アプリ音声の対象。毎回 resolve_target を呼ぶと重いので、取り込み役に合わせてここで覚える
        self.bound_hwnd = int(bound.get("hwnd", 0) or 0)
        self.set_capture_error(bound.get("error", ""))
        self.apply_mute()
        return bound

    def set_capture_error(self, error: str) -> None:
        if error != self.capture_error:
            self.capture_error, self.capture_error_at = error, time.monotonic()

    def capture_blocked(self) -> bool:
        """取り込めない状態が続いているか。**差し替えの一瞬では真にしない。**
        真の間は待機画面を配信し、プレビューの窓を隠して枠に理由を出す(behaviour_capture.md §9.2)。"""
        return bool(self.capture_error) and time.monotonic() - self.capture_error_at > CAPTURE_BLOCK_S

    def ensure_images(self, feed) -> None:
        """画面の役割ごとの1枚を、いまの配信サイズで用意しておく(behaviour_image.md §2)。
        **取り込みとは関わりなく、いつでも渡せるようにしておく。** 作るのは画像か配信サイズが
        変わったときだけで、同じ画像を指す役割は1枚を共有する。"""
        exe = str(self.probe.exe or "ffmpeg")
        self.role_images = {role: self.images.role(exe, self.cfg, role, feed.size) for role in images_mod.ROLES}
        self.images.keep(list(self.role_images.values()) + [self.still])

    def output_choice(self) -> tuple:
        """配信に出す画像と、その名前(画面の役割か "still")。("", None) なら取り込みの土台の絵を出す
        (behaviour_image.md §3)。"""
        if self.muted:
            return images_mod.MUTE, self.role_images.get(images_mod.MUTE)
        if self.cfg["source"] == "standby" or self.capture_blocked():
            return images_mod.STANDBY, self.role_images.get(images_mod.STANDBY)
        if self.still is not None:
            return "still", self.still
        return "", None

    def output_image(self):
        return self.output_choice()[1]

    def preview_image(self):
        """プレビューに出す画像。**配信ミュートの画面は出さない**(プレビューには配信元の絵を出す)。
        None なら取り込みの土台の絵(共有テクスチャで届く)。

        **取り込みの土台が残っている間は渡さない。** 残っていると取り込みの絵が共有テクスチャで届き続け、
        表示役は後から来たほうを描くので、渡した画像がすぐ上書きされる(behaviour_image.md §3)。"""
        if self.wgc_cap is not None:
            return None
        if self.cfg["source"] == "standby":
            return self.role_images.get(images_mod.STANDBY)
        return self.still

    def cooling(self, key: tuple) -> bool:
        """作れなかった取り込み役は、すぐには作り直さない(開けないカメラを毎秒叩かない)。"""
        return (self.producer_key == key and bool(self.producer_error)
                and time.monotonic() - self.producer_at < RETRY_S)

    def producer_made(self, key: tuple, error: str = "") -> None:
        self.producer_key, self.producer_at, self.producer_error = key, time.monotonic(), error

    def _bind(self, target: dict) -> dict:
        feed = self.ensure_feed()
        try:
            self.ensure_images(feed)
        except Exception as e:  # noqa: BLE001  画像を作れなくても、配信そのものは止めない
            self.launcher.log("warn", "images: {!r}".format(e))
        if not target.get("mpv"):
            self.release_mpv()
        if target.get("error"):
            return target
        if target.get("mpv"):
            return self.bind_mpv(feed, target)
        if target.get("capture"):
            return self.bind_wgc(feed, target)
        if target.get("path"):
            return self.bind_file(feed, target)
        if target.get("standby"):
            return self.bind_standby(feed, target)
        return target

    def bind_wgc(self, feed, target: dict) -> dict:
        """画面・ウィンドウ・Web 画面。出力の作りが同じなら、対象を差し替えるだけで使い回す。"""
        spec = target["capture"]
        # **大きさとフレーム率は渡し役に合わせる。** 配信中に設定を変えても渡し役は作り直さないので、
        # 設定から取ると、渡し役と違う大きさの絵を書き込むことになる(§1)
        streams = self.capture_streams(feed.size)
        key = ("wgc", tuple((x.width, x.height, x.format) for x in streams),
               feed.fps, self.cfg["capture"]["cursor"])
        if self.wgc_cap is not None and self.producer_key == key:
            self.apply_target(spec)
            return target
        if self.cooling(key):
            return dict(target, error=self.producer_error)
        self.release_producer()
        try:
            # 窓は全体を取る。切り出すのは矩形を渡す Web 画面だけ(behaviour_capture.md §5)
            cap = wgc.Capture(spec["target"], streams, target_kind=spec["target_kind"], crop_client_area=False,
                              cursor=self.cfg["capture"]["cursor"], fps=feed.fps)
            cap.start()
        except (wgc.CaptureError, OSError) as e:
            self.launcher.log("warn", "capture: {!r}".format(e))
            self.producer_made(key, "capture_failed")
            return dict(target, error="capture_failed")
        self.wgc_cap = cap
        self.target_key, self.src_rect = (spec["target"], spec["target_kind"]), ()
        # 目盛りごとに1枚を求める。どれを出すかは土台の間隔調整が決め、リングスロットを**複製せずに**渡す
        feed.set_pull(cap.read_tick, source="wgc")
        self.producer_made(key)
        self.apply_target(spec)
        self.wire_preview()
        return target

    def bind_mpv(self, feed, target: dict) -> dict:
        """カメラと動画。mpv に元の大きさの窓で描かせ、その窓を「窓・切り出しなし」として取り込む
        (behaviour_source.md)。**開くものだけが変わったら、同じ mpv で開き直す。**"""
        spec = target["mpv"]
        args = spec["args"]
        key = (spec["kind"], tuple(args))
        player = self.mpv
        if player is None or not player.alive() or self.mpv_key != key:
            if self.cooling(("mpv",) + key):
                return dict(target, error=self.producer_error)
            self.release_mpv()
            player = mpvplay.Mpv(str(self.mpv_exe), args + self.mpv_start_args(spec), limit=feed.size)
            if not player.start(spec["source"]):
                self.launcher.log("warn", "mpv: " + " ".join(i["text"] for i in player.log_tail(3)))
                self.producer_made(("mpv",) + key, "mpv_failed")
                return dict(target, error="mpv_failed")
            self.mpv, self.mpv_key, self.mpv_media, self.mpv_loop = player, key, spec["source"], None
            self.camera_seen = (-1, time.monotonic())
            if spec["kind"] == "file":
                # 起動した直後は効かないことが多い。効かなければ周期処理が試し直す(`apply_routes`)
                self.route("file", player.pid, self.cfg["file"]["audio_device"])
        else:
            player.set_limit(feed.size)                 # 配信サイズを変えたら窓だけ合わせ直す
        if self.mpv_media != spec["source"]:
            player.load(spec["source"], ",".join(a[2:] for a in self.mpv_start_args(spec)))
            self.mpv_media = spec["source"]
        if spec["kind"] == "file" and self.mpv_loop != spec["loop"]:
            player.set("loop-file", "inf" if spec["loop"] else "no")
            self.mpv_loop = spec["loop"]
        error = ""
        if player.error:
            # 開けなかった(カメラが無い・壊れたファイル)
            error = "camera_failed" if spec["kind"] == "camera" else "file_failed"
            self.launcher.log("warn", "mpv: " + " ".join(i["text"] for i in player.log_tail(3)))
        if not error:
            bound = self.bind_wgc(feed, self.with_mpv(target))
            if bound.get("error") or spec["kind"] != "camera" or not self.camera_stalled():
                return bound
            # 他のアプリ(OBS など)がカメラを使っていると、mpv は開けたまま1枚も出さない
            error = "camera_busy"
            self.launcher.log("warn", "mpv: no frames from the camera for %.0f s" % CAMERA_STALL_S)
        # 閉じて、少し置いてから試し直す(behaviour_source.md §1.3)
        self.release_mpv()
        self.producer_made(("mpv",) + key, error)
        return dict(target, error=error)

    def camera_stalled(self) -> bool:
        """カメラの絵が `CAMERA_STALL_S` 秒来ていないか。**取り込みの土台に届いた枚数で見る。**
        mpv からは開けたことしか分からず、使用中のカメラでも失敗を返さないため。"""
        cap = self.wgc_cap
        if cap is None:
            return False
        arrived, now = cap.stats().arrived, time.monotonic()
        seen, since = self.camera_seen
        if arrived != seen:
            # 最初の1枚は mpv の窓が出ただけでも来るので、2枚目からを絵とみなす
            self.camera_seen = (arrived, now if seen >= 0 and arrived > 1 else since)
            return False
        return now - since > CAMERA_STALL_S

    def mpv_start_args(self, spec: dict) -> list:
        """開くときの位置と一時停止。動画だけで、カメラには無い(behaviour_source.md §3.1)。"""
        if spec["kind"] != "file":
            return []
        return ["--start=%.3f" % self.file_seek, "--pause=" + ("yes" if self.file_paused else "no")]

    def release_mpv(self) -> None:
        """mpv を閉じる。**出力先の振り分けは、mpv が生きているうちに戻す**(behaviour_audio.md §5)。"""
        player, self.mpv = self.mpv, None
        self.mpv_key, self.mpv_media = (), ""
        if player is not None:
            # **先に鳴らなくしてから出力先を戻す。** 戻してから閉じるまでの間、既定のスピーカーから鳴るため
            player.set("mute", True)
            player.set("pause", True)
            self.route("file", 0, "")
            player.close()

    def bind_file(self, feed, target: dict) -> dict:
        """静止画。**画像の道で1回だけ**配信サイズの NV12 にし、渡し役に置く(behaviour_image.md §4)。
        動画は mpv が描く(`bind_mpv`)。"""
        key = ("still", target["path"], feed.size)
        if self.producer_key == key and self.still is not None:
            return target
        if self.cooling(key):
            return dict(target, error=self.producer_error)
        try:
            image = self.images.still(str(self.probe.exe or "ffmpeg"), target["path"], feed.size)
        except (OSError, ValueError, subprocess.SubprocessError) as e:
            self.launcher.log("warn", "still: {!r}".format(e))
            self.release_producer()
            self.producer_made(key, "file_failed")
            return dict(target, error="file_failed")
        # 画像を作り終えてから前の取り込みを外す。外した瞬間の絵は渡し役が写し取って書き続ける
        self.release_producer()
        self.still = image
        feed.source = "still"
        self.images.keep(list(self.role_images.values()) + [image])
        self.producer_made(key)
        return target

    def bind_standby(self, feed, target: dict) -> dict:
        """待機中。**取り込みを持たない。** 渡し役には待機画面の1枚を置く(`apply_mute`)。"""
        image = self.role_images.get(images_mod.STANDBY)
        if image is None:
            return dict(target, error="standby_failed")
        if self.wgc_cap is not None or self.still is not None:
            self.release_producer()
        feed.source = "standby"                          # 動作状況の「受け渡し」に出す名前
        self.reader_notes = [note for note in
                             (image.error, "standby_image_missing" if target["standby"]["missing"] else "")
                             if note]
        self.producer_made(("standby", image.path, feed.size))
        return target

    def apply_mute(self) -> dict:
        """ミュートと配信元の状態を、渡し役・音声・プレビューへ反映する(behaviour.md §3)。

        **取り込みには触らない。** 渡し役に置く画像を差し替えるだけなので、
        プレビューには今の映像が出続け、解除も次の目盛りから効く。"""
        feed = self.feed
        if feed is not None:
            image = self.output_image()
            feed.set_image(image.nv12 if image is not None else None)
        if self.capture is not None:
            self.capture.set_muted(self.audio_muted())
        with self.player_lock:
            if self.player is not None:
                self.player.set_muted(self.muted)
                shown = self.preview_image()             # 画像の配信元へ移ったら、すぐ表示役へ渡す
                self.player.set_image(shown.nv12 if shown is not None else None, self.feed_size())
        return {"ok": True, "muted": self.muted, "audio_muted": self.audio_muted()}

    def audio_muted(self) -> bool:
        """配信に出る音が無音になっているか。**配信ミュート・音ミュート・配信元が待機中**の
        どれかで無音になる(behaviour.md §3)。"""
        return bool(self.muted or self.audio_mute or self.cfg["source"] == "standby")

    def audio_mute_locked(self) -> str:
        """音ミュートを切り替えられない理由。空なら押せる(ui.md §1)。"""
        if self.muted:
            return "stream_muted"
        if self.cfg["source"] == "standby":
            return "source_standby"
        if C.audio_kind(self.cfg) in ("none", "file"):
            return "audio_silent"
        return ""

    def set_muted(self, muted: bool) -> dict:
        self.muted = bool(muted)
        self.update_media()
        return self.apply_mute()

    def set_audio_muted(self, muted: bool) -> dict:
        """音ミュート。**絵は差し替えない。**配信ミュートと配信元「待機中」は、これと関わりなく無音にする。"""
        self.audio_mute = bool(muted)
        self.update_media()
        return self.apply_mute()

    def apply_target(self, spec=None) -> None:
        """対象と切り出す矩形を今の設定に合わせる。**渡し役も符号化役も止めない**(behaviour_capture.md §7)。"""
        if spec is None:
            spec = self.resolve_target().get("capture")
        if not spec:
            return
        with self.binding:
            cap = self.wgc_cap
            if cap is None:
                return
            key = (spec["target"], spec["target_kind"])
            if key != self.target_key:
                try:
                    cap.set_target(spec["target"], spec["target_kind"])
                except wgc.CaptureError as e:
                    self.launcher.log("warn", "retarget: {!r}".format(e))
                    return
                self.target_key = key
                # **土台は対象を替えても前の四角を覚えている。** ここで「まだ押していない」へ
                # 戻さないと、Web 画面のあとに全画面を選んだときに前の切り抜きが残る
                self.src_rect = None
            rect_fn = spec.get("rect_fn")
            rect = rect_fn() if rect_fn is not None else ()
            if rect != self.src_rect:
                cap.set_src_rect(*(rect or (0, 0, 0, 0)))
                self.src_rect = rect

    def release_capture(self) -> None:
        cap, self.wgc_cap = self.wgc_cap, None
        self.target_key, self.src_rect = (), ()
        if cap is not None:
            cap.stop()                                   # 止めた後は表示役へ何も届かない
            cap.close()
        self.wire_preview()

    def release_producer(self) -> None:
        """取り込みの土台と静止画を手放す。渡し役と符号化役はそのまま。

        **借りている1枚を返させてから土台を閉じる**(`clear_pull`)。先に閉じると、
        書いている最中の領域が消えて落ちる。"""
        if self.feed is not None:
            self.feed.clear_pull()
        self.still = None
        self.release_capture()
        self.producer_key, self.producer_error = (), ""
        self.reader_notes = []

    def release_source(self) -> None:
        """渡し役ごと手放す。"""
        with self.binding:
            self.release_producer()
            self.release_mpv()
            feed, self.feed = self.feed, None
            self.feed_key = ()
        if feed is not None:
            feed.close()

    def capture_alive(self) -> bool:
        return self.feed is not None and (self.wgc_cap is not None or self.still is not None
                                          or self.cfg["source"] == "standby")

    def feed_stats(self, raw: bool = False) -> dict:
        """渡し役の様子(behaviour_encode.md §7)。大きさとフレーム率は、配信が実際に使っているもの。"""
        feed = self.feed
        if feed is None:
            return {}
        f = feed.stats()
        out = {"arrived": f["arrived"], "written": f["written"], "duplicated": f["duplicated"],
               "behind": f["behind"], "unread_frames": f["unread_frames"],
               "source": f["source"], "image": feed.writing_image(),
               "width": feed.size[0], "height": feed.size[1], "fps": feed.fps,
               "rates": self.rates.per_second_all("feed")}
        return out if raw else self.counters.apply("feed", (feed,), out)

    def pace_stats(self, raw: bool = False) -> dict:
        """配信用の間隔調整と読み戻しの様子(取り込みの土台が数える・behaviour_pacing.md §5)。
        取り込みの土台がいない間は空。"""
        cap = self.wgc_cap
        if cap is None:
            return {}
        s = cap.stats()
        p = s.pace
        out = {"sent": p.get("sent", 0), "repeats": p.get("repeats", 0),
               "skipped": p.get("skipped", 0), "forced": p.get("forced", 0),
               "moves": p.get("moves", 0), "jumps": p.get("jumps", 0), "restamped": p.get("restamped", 0),
               "smoothed": p.get("smoothed", 0), "step_ms": p.get("step_us", 0) / 1000.0,
               "delay_ms": p.get("delay_us", 0) / 1000.0,
               "lat_ms": (p.get("lat_min_us", 0) / 1000.0, p.get("lat_max_us", 0) / 1000.0),
               "read_max_ms": p.get("read_max_us", 0) / 1000.0,
               "readback_waits": s.readback_waits, "readback_failed": s.readback_failed,
               "asking": self.feed is not None and not self.feed.writing_image() and self.streaming,
               "rates": self.rates.per_second_all("pacing")}
        return out if raw else self.counters.apply("pacing", (cap,), out)

    def image_info(self) -> dict:
        """画像の様子(behaviour_image.md)。配信に置いている画像・プレビューに渡している画像・画面の役割ごとの画像。"""
        def describe(image) -> dict:
            if image is None:
                return {}
            return {"file": Path(image.path).name if image.path else "", "error": image.error,
                    "size": list(image.size)}

        name, image = self.output_choice()
        shown = self.preview_image()
        preview = "" if shown is None else ("standby" if self.cfg["source"] == "standby" else "still")
        missing = images_mod.Bank.role_path(self.cfg, images_mod.STANDBY)[1]
        return {"stream": name, "stream_image": describe(image), "preview": preview,
                "roles": {role: describe(self.role_images.get(role)) for role in images_mod.ROLES},
                "missing": missing}

    def capture_stats(self, raw: bool = False) -> dict:
        """取り込みの土台の値(behaviour_capture.md §13)。静止画は元の大きさだけ。"""
        cap, still = self.wgc_cap, self.still
        out: dict = {}
        if cap is not None:
            s = cap.stats()
            out.update({"arrived": s.arrived, "rendered": s.rendered, "capped": s.capped,
                        "max_fps": cap.max_fps, "min_update": s.min_update,
                        "src_width": s.src_width, "src_height": s.src_height,
                        "adapter": cap.adapter})
        elif still is not None:
            out["src_width"], out["src_height"] = still.size
        out["rates"] = self.rates.per_second_all("capture")
        return out if raw else self.counters.apply("capture", (cap,), out)

    def mpv_info(self) -> dict:
        """カメラ・動画を描く窓(mpv)の様子(behaviour_source.md §1)。mpv がいない間は空。
        復号と映像の大きさは `video-reconfig` のたびに mpv が覚えたもので、ここでは問い合わせない。"""
        mpv = self.mpv
        if mpv is None:
            return {}
        return {"state": mpv.state, "video": list(mpv.video_size), "window": list(mpv.size),
                "hwdec": mpv.hwdec, "hwdec_want": self.cfg["capture"]["decode_hw"]}

    # ---- 取り込み役の入れ替え ----
    def capture_settled(self, now: float) -> bool:
        """取り込みに関わる設定が変わり、落ち着いたか。窓を引きずっている間は作り直さない。"""
        key = self.current_capture_key()
        if key == self.capture_key:
            self.capture_pending = ""
            return True
        if key != self.capture_pending:
            self.capture_pending, self.capture_changed_at = key, now
            return False
        if now - self.capture_changed_at < CAPTURE_SETTLE_S:
            return False
        self.capture_key, self.capture_pending = key, ""
        return True
