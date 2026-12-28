"""表示役の出し入れ・枠へのはめ込み・動作状況の「プレビュー」(doc_v2/standard_plugins/video_stream/behaviour_preview.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import time

import player as PL
import wgc

PREVIEW_IDLE_S = 6.0                     # 画面が来なくなったら、プレビューのためだけの取り込みを止める
EMBED_IDLE_S = 3.0                       # 枠の位置の知らせが途絶えたら、はめ込んだ表示役を隠す


class PreviewMixin:
    # ---- プレビュー: 表示役(自前の窓・player.py) ----
    def preview_wanted(self) -> bool:
        return time.monotonic() - self.preview_wanted_at < PREVIEW_IDLE_S

    def wire_preview(self) -> None:
        """取り込みの土台を表示役へつなぐ(behaviour_preview.md §1.2)。

        つないだ組み合わせを覚えておき、土台か表示役が変わったときだけつなぎ直す。
        **共有テクスチャを使えなければ、取り込みはプレビューに出ない**(CPU へ落とす道は持たない)。
        そのときは窓を隠し、枠に理由を出す(`place_player`)。"""
        with self.player_lock:
            cap, player = self.wgc_cap, self.player
            live = player if player is not None and player.alive() else None
            want = (cap, live) if cap is not None and live is not None else None
            now = self.preview_wired
            if want is not None and now is not None and now[0] is want[0] and now[1] is want[1]:
                return
            if want is None and now is None:
                return
            if now is not None and (want is None or now[0] is not want[0]):
                now[0].set_preview_sink(0)                   # 前の土台から先に切り離す
            self.preview_wired, self.preview_refused = None, False
            if want is not None:
                mode, why = cap.set_preview_sink(live.sink())
                if why:
                    self.launcher.log("info", "preview: " + why)
                self.preview_wired = want
                self.preview_refused = mode != wgc.PREVIEW_GPU

    def ensure_player(self) -> bool:
        """表示役を1つだけ持ち、**取り込み役を差し替える**(behaviour_preview.md §1)。

        どの配信元も同じ配信サイズの NV12 を渡すので、配信元を変えても窓は作り直さない。
        作り直すと、切り替えるたびに窓が消えて出来て、そのあいだ絵が途切れる。"""
        with self.player_lock:
            if self.player is None or not self.player.alive():
                player = PL.Player(mute_label=self.cat.t("preview.mute_badge"))
                player.muted = self.muted
                if not player.start():
                    self.embed_error = player.error
                    if player.reason:
                        self.launcher.log("warn", "preview: " + player.reason)
                    return False
                self.player, self.embed_error = player, ""
            image = self.preview_image()
            self.player.set_image(image.nv12 if image is not None else None, self.feed_size())
        self.wire_preview()
        return True

    def stop_player(self) -> None:
        # 本体から届いた webview の位置は消さない。位置は表示役ではなく本体の窓のことなので、
        # 表示役を出し直しても変わらず、本体は変わったときにしか送ってこない
        with self.player_lock:
            if self.player is not None:
                player, self.player = self.player, None
                self.wire_preview()                          # **土台から切り離してから壊す**
                player.stop()

    def place_player(self, report: dict) -> dict:
        """はめ込んだ表示役を、ページが知らせる枠の位置へ置く。"""
        with self.player_lock:
            player = self.player
            if player is None or not player.alive():
                return {}
            if (not report.get("visible") or not self.embedder.ready() or self.capture_blocked()
                    or self.preview_hidden_reason()):
                # 本体からの `ui_geometry` がまだ届いていない間は出さない(画面を出した直後だけ)。
                # 取り込めていない間・取り込みをプレビューへ渡せない間も隠し、枠に出す理由(ui.md §1)を見せる
                player.hide()
                return {}
            rect, clip = self.embedder.geometry(report)
            # 枠の大きさが変わっても作り直さない。`place()` が窓の大きさを変え、描く側が引き伸ばす
            player.attach(self.embedder.parent)
            player.place(rect, clip)
            return {"placed": True}

    def preview_hidden_reason(self) -> str:
        """取り込みをプレビューに出せない理由(共有テクスチャを使えない)。画像を出している間は無い。"""
        if self.wgc_cap is not None and self.preview_refused and self.preview_image() is None:
            return "preview_no_sharing"
        return ""

    def on_ui_geometry(self, msg: dict) -> None:
        """本体が知らせる webview の位置(plugin/03_control_channel/to_plugin.md §1 の ui_geometry)。

        ポップアウトで別の窓へ移ったときは窓のハンドルごと変わる。ページの知らせを待たずに
        置き直す(左ペインの幅が変わっただけのときは、ページの側では何も変わらない)。
        """
        with self.player_lock:
            if not self.embedder.set_window(msg.get("hwnd") or 0,
                                            msg.get("origin") or (0, 0), msg.get("size") or (0, 0)):
                return
            if self.embed_report.get("visible"):
                self.place_player(self.embed_report)

    def tick_player(self) -> None:
        """表示役の出し入れ。**決めるのはページが見ているかどうかだけ**である。

        取り込み役がいるかどうかでは決めない。配信元を差し替えている間は一瞬いなくなるので、
        それで窓を落とすと切り替えのたびに絵が途切れる(behaviour_preview.md §1)。
        取り込み役がいない間は、表示役が最後の1枚を出したままにする。"""
        with self.player_lock:
            if self.player is not None and not self.player.alive():
                self.player = None
            player = self.player
        if player is not None and player.check() and player.error != self.embed_error:
            self.embed_error = player.error       # 描けなかった(Direct3D 11 を使えない)
            if player.reason:
                self.launcher.log("warn", "preview: " + player.reason)
        fresh = time.monotonic() - self.embed_seen_at < EMBED_IDLE_S
        if fresh and self.embed_report.get("visible"):
            if self.ensure_player():
                self.place_player(self.embed_report)
        elif self.player is not None:
            if time.monotonic() - self.embed_seen_at > PREVIEW_IDLE_S:
                self.stop_player()
            else:
                with self.player_lock:
                    if self.player is not None:
                        self.player.hide()

    def preview_info(self, player) -> dict:
        """動作状況の「プレビュー」。**表示役が数える値をすべて出す**(behaviour_preview.md §3)。"""
        hidden = self.embed_error or self.preview_hidden_reason()
        info = {"shown": bool(player and player.alive() and player.shown),
                "error": self.reason_text(hidden) if hidden else ""}
        if player is not None and player.alive():
            info.update(player.stats())
            info["rates"] = self.rates.per_second_all("preview")
        # 土台の「共有した」「2組ともふさがり」は出さない。土台が数えた直後に表示役へ知らせ、表示役が
        # gpu_frames / drop_busy として同じ回数を数えている(wgc_pipe.cpp の share_frame)
        cap = self.wgc_cap
        if cap is not None:
            info["mode"] = "gpu" if cap.stats().preview_mode == wgc.PREVIEW_GPU else "none"
        return info
