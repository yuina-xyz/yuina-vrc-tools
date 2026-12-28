"""動画ファイルとフォルダの再生・ファイルの選択(doc_v2/standard_plugins/video_stream/behaviour_source.md)。

`main.py` の `VideoStream` の一部。状態(`self.*`)はすべて `VideoStream.__init__` で作る。
"""

from __future__ import annotations

import os
from pathlib import Path

import config as C
import filepick
import playlist

STILL_SUFFIXES = C.STILL_SUFFIXES
MOVIE_SUFFIXES = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".ts", ".wmv", ".flv", ".m4v")


class PlayMixin:
    # ---- 動画再生(behaviour_source.md §3) ----
    def file_player(self):
        """いま動画を開いている mpv。ほかの配信元のときは None。"""
        player = self.mpv
        if self.cfg["source"] == "file" and player is not None and player.alive() \
                and self.cfg["file"]["path"] and self.mpv_media == str(Path(self.cfg["file"]["path"])):
            return player
        return None

    def play_info(self) -> dict:
        """画面に出す再生位置。**動画は mpv に聞く。** 長さは分かったときだけ入る(調べ終わるまでは0)。"""
        path, player = self.cfg["file"]["path"], self.file_player()
        duration = self.probe.media_duration(path) if path else 0.0
        position, paused, ended = self.file_seek, self.file_paused, False
        if player is not None:
            position = player.get("time-pos") or position
            duration = player.get("duration") or duration
            paused = bool(player.get("pause"))
            ended = bool(player.get("eof-reached"))
        running = player is not None
        return {"path": path, "folder": self.cfg["file"]["folder"],
                "duration_s": round(duration, 2), "position_s": round(position, 2),
                "paused": paused, "playing": running and not paused and not ended,
                "still": C.is_still(path) if path else False}

    def play_control(self, op: str, body: dict) -> dict:
        """再生・一時停止・位置の変更。動画は mpv にその場で頼む(behaviour_source.md §3.1)。
        位置と一時停止は覚えておき、mpv を起動し直したときもそこから始める。"""
        player = self.file_player()
        if op == "pause":
            self.file_paused = True
            if player is not None:
                player.set("pause", True)
                self.file_seek = player.get("time-pos") or self.file_seek
            return {"ok": True}
        if op == "seek":
            duration = (player.get("duration") if player is not None else 0) \
                or self.probe.media_duration(self.cfg["file"]["path"])
            now = (player.get("time-pos") if player is not None else None) or self.file_seek
            to = body.get("to")
            to = float(to) if to is not None else now + float(body.get("delta") or 0.0)
            if duration > 0:
                to = min(to, max(0.0, duration - 0.5))
            self.file_seek = max(0.0, to)
            if player is not None:
                player.seek(self.file_seek)
            return {"ok": True, "position_s": self.file_seek}
        self.file_paused = False                      # play: 配信元が動画ファイルでなければ切り替える
        if self.cfg["source"] != "file":
            self.set_muted(True)                      # 設定を書き換える前に効かせる(switches_source)
            self.cfg["source"] = "file"
            self.standby_reason, self.source_live = "", ""
            self.save_config()
            self.update_media()
            self.apply_mute()
        elif player is not None:
            if player.get("eof-reached"):
                player.seek(0.0)                      # 終わりで止まっていたら先頭から
            player.set("pause", False)
        return {"ok": True}

    def tick_playlist(self) -> None:
        """フォルダの再生で、1本が終わったら次のファイルへ移る(behaviour_source.md §2.3)。
        **配信ミュートは入れない。** 同じ mpv で開き直すので、配信は切れない。"""
        f = self.cfg["file"]
        if self.cfg["source"] != "file" or f["mode"] not in C.FOLDER_MODES:
            return
        player = self.file_player()
        if player is None or not player.get("eof-reached"):
            return
        found = playlist.list_folder(f["folder"])
        after = self.picker.next_file(f["mode"], f["folder"], found["files"], f["path"])
        if not after:
            return                                    # 一覧が空: 「1回」と同じく止まる
        self.file_seek, self.file_paused = 0.0, False
        if os.path.normcase(after) == os.path.normcase(f["path"]):
            player.seek(0.0)                          # 同じファイルなら先頭へ戻して流す
            player.set("pause", False)
            return
        f["path"] = after
        self.save_config()
        self.capture_key = self.current_capture_key()  # 落ち着くのを待たずに開き直す
        self.ensure_producer(self.resolve_target())

    def folder_list(self) -> dict:
        """画面に出すフォルダの一覧(behaviour_source.md §2.2)。取りに来たときだけ読む。"""
        folder = self.cfg["file"]["folder"]
        found = playlist.list_folder(folder)
        return {"ok": True, "folder": folder, "more": found["more"], "max": playlist.LIST_MAX,
                "error": self.reason_text(found["error"]) if found["error"] else "",
                "files": [{"name": os.path.basename(p), "path": p} for p in found["files"]]}

    def browse(self, what: str) -> dict:
        """ファイル・フォルダを開くダイアログ(behaviour_source.md §2.1)。閉じるまで返さない。"""
        folders = what == "folder"
        t = self.cat.t
        media = ";".join("*" + s for s in playlist.MOVIE_SUFFIXES + STILL_SUFFIXES)
        r = filepick.pick(filepick.owner_of(self.embedder.parent), folders,
                          t("dialog.open_folder" if folders else "dialog.open_file"), self.cfg["file"]["folder"],
                          [(t("dialog.filter_media"), media), (t("dialog.filter_all"), "*.*")])
        if not r["ok"]:
            if r["error"] != "busy":
                self.launcher.log("warn", "file dialog: " + r["error"])
            return {"ok": False, "error": r["error"], "config": self.cfg}
        path = r["path"]
        if path and folders:
            # フォルダだけを変える。流しているファイルは一覧から選んだときに変わる
            if path != self.cfg["file"]["folder"]:
                self.cfg["file"]["folder"] = path
                self.save_config()
        elif path:
            self.choose_file(Path(path))
        return {"ok": True, "path": path, "config": self.cfg}

    def choose_file(self, path: Path) -> None:
        """そのファイルを配信元にする(ページへ落とした・ダイアログで選んだ)。
        配信元か対象が変われば配信ミュートを入れる(switches_source)。フォルダはそのファイルのフォルダになる。"""
        switched = self.cfg["source"] != "file"
        changed = switched or self.cfg["file"]["path"] != str(path)
        if changed:
            self.set_muted(True)                      # 設定を書き換える前に効かせる(switches_source)
        self.cfg["file"]["path"] = str(path)
        self.cfg["file"]["folder"] = str(path.parent)
        self.cfg["source"] = "file"
        self.picker.forget(str(path))
        self.file_seek, self.file_paused = 0.0, False     # 別のファイルは先頭から
        self.save_config()
        if switched:
            self.standby_reason, self.source_live = "", ""
        if changed:
            self.update_media()
            self.apply_mute()
