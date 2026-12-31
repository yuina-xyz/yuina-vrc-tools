"""画像共有(試作)(doc_v2/standard_plugins/image_share/README.md)。

VRChat の写真フォルダの写真(または「追加機能」でクリップボードから取り込んだ画像)を一覧し、選んだ写真を JPEG(または1枚絵の MP4)に変換して
画像共有サーバーへアップロードする。ダウンロードできる状態になったら URL をクリップボードへコピーして通知する。
共有サーバーは3台(主・副・予備)で、メンテナンスの予定と接続できるかを確かめて使い分ける。
拡大表示で回転・反転・切り抜き・画像調整をして共有できる(元の写真は変えない)。写真の中の QR コードも読める。
"""

from __future__ import annotations

import datetime as dt
import json
import math
import threading
import time
import uuid
import webbrowser
from collections import OrderedDict
from pathlib import Path

import capture
import convert
import edits as E
import photos
import qr
import servers as SV
import share_client as S
import xsoverlay
from launcher_client import Catalog, Launcher, WebServer
from library import Library, same

HERE = Path(__file__).resolve().parent
VERSION = "0.2.0"
CLIENT = f"image_share/{VERSION}"
FFMPEG_REL = Path("bin") / "ffmpeg-9.0.1-essentials_build" / "bin" / "ffmpeg.exe"
THUMB_SIZE = 320
PREVIEW_SIZES = {"p": 1280, "v": 1920, "a": 960}   # 上段のプレビュー・拡大表示・画像調整の画面
PREVIEW_CACHE = 8
BASE_CACHE = 4                           # 画像調整の前の画像(縮小済み)。調整を変えるたびに元の写真を読み直さないように
CLIP_KEEP = 20                           # 取り込んだ画像(クリップボード・画面取り込み)を、キャッシュに残す件数(古いものから消す)
CAPTURE_SETTLE_S = 0.35                  # 本体のウィンドウを最小化してから、画面を取り込むまでの待ち
DROP_WAIT_S = 5.0                        # ドロップを待つ /api/dropped が、何も無いまま返すまでの時間
DROP_TICK_S = 0.5
VIDEO_LIMIT = 5_000_000
STATUS_INTERVAL_S = 120.0                # サーバーに接続できるかを確かめる間隔
STATUS_TIMEOUT_S = 5.0
SERVER_COUNT = 3                         # 主・副・予備
DEFAULT_CONFIG = {
    "schema_version": 5,
    "source": "vrchat",                  # 基本画面で表示している場所。"vrchat" / "folder"
    "folder": "",                        # 最後に選んだフォルダ
    "photo_folder": "",
    "servers": ["", "", ""],             # 主・副・予備サーバー。空なら組み込みの接続先
    "maintenance_margin_h": 8.0,         # メンテナンス開始のこの時間前から、そのサーバーを使わない
    "upload_timeout_s": 20.0,
    "history_url_hours": 24.0,           # 履歴の URL を残す時間(サーバーの期限を過ぎたらそれより前でも消す)
    "video_seconds": 60,
    "video_fps": 1,
    "capture_short_s": 3,                # 画面取り込みのカウント。「カウント」ボタンが短い・長いを切り替える
    "capture_long_s": 10,
    "capture_hide_window": True,         # カウントの間、本体のウィンドウを最小化する(本体が画面に写らないように)
    "xsoverlay": {"enabled": True, "host": "127.0.0.1", "port": 42069, "volume": 0.5, "timeout_s": 5.0},
}


def _num(value, lo, hi, default):
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def _server_url(value) -> str:
    url = str(value or "").strip().rstrip("/")
    return url if url.startswith("https://") else ""


def validate(data: dict) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    cfg["folder"] = str(data.get("folder") or "").strip()
    cfg["source"] = "folder" if data.get("source") == "folder" and cfg["folder"] else "vrchat"
    cfg["photo_folder"] = str(data.get("photo_folder") or "").strip()
    # schema 1 は server が1つ、schema 2 は2つ(足りない分は空 = 組み込みの接続先)
    given = data.get("servers") if isinstance(data.get("servers"), list) else [data.get("server")]
    cfg["servers"] = [_server_url(given[i]) if i < len(given) else "" for i in range(SERVER_COUNT)]
    cfg["maintenance_margin_h"] = _num(data.get("maintenance_margin_h"), 0, 72, DEFAULT_CONFIG["maintenance_margin_h"])
    cfg["upload_timeout_s"] = _num(data.get("upload_timeout_s"), 5, 120, DEFAULT_CONFIG["upload_timeout_s"])
    cfg["history_url_hours"] = _num(data.get("history_url_hours"), 1, 168, DEFAULT_CONFIG["history_url_hours"])
    cfg["video_seconds"] = int(_num(data.get("video_seconds"), 5, 600, DEFAULT_CONFIG["video_seconds"]))
    cfg["video_fps"] = int(_num(data.get("video_fps"), 1, 30, DEFAULT_CONFIG["video_fps"]))
    cfg["capture_short_s"] = int(_num(data.get("capture_short_s"), 0, 60, DEFAULT_CONFIG["capture_short_s"]))
    cfg["capture_long_s"] = int(_num(data.get("capture_long_s"), 0, 60, DEFAULT_CONFIG["capture_long_s"]))
    cfg["capture_hide_window"] = bool(data.get("capture_hide_window", DEFAULT_CONFIG["capture_hide_window"]))
    xs_in = data.get("xsoverlay") if isinstance(data.get("xsoverlay"), dict) else {}
    xs = dict(DEFAULT_CONFIG["xsoverlay"])
    xs.update(enabled=bool(xs_in.get("enabled", xs["enabled"])), host=str(xs_in.get("host") or xs["host"]).strip(),
              port=int(_num(xs_in.get("port"), 1, 65535, xs["port"])),
              volume=_num(xs_in.get("volume"), 0.0, 1.0, xs["volume"]),
              timeout_s=_num(xs_in.get("timeout_s"), 1.0, 30.0, xs["timeout_s"]))
    cfg["xsoverlay"] = xs
    return cfg


class Job:
    def __init__(self, kind: str, path: Path, edit: dict) -> None:
        self.id = uuid.uuid4().hex[:8]
        self.kind, self.path, self.edit = kind, path, edit
        self.phase = "converting"          # converting / uploading / confirming / done / error / cancelled
        self.url = ""
        self.expires_at = 0.0              # サーバーが返したファイルの期限(不明なら 0)
        self.error = ""
        self.server = None                 # 共有に使ったサーバーの番号
        self.cancel = threading.Event()

    @property
    def finished(self) -> bool:
        return self.phase in ("done", "error", "cancelled")

    def view(self) -> dict:
        return {"id": self.id, "kind": self.kind, "name": self.path.name, "path": str(self.path), "phase": self.phase,
                "url": self.url, "error": self.error, "server": self.server}


class ImageShare:
    def __init__(self) -> None:
        self.launcher = Launcher("Image Share", VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.launcher.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.launcher.data_dir / "config.json"
        self.config = self._load_config()
        self.library = Library(self.launcher.data_dir / "library.json")
        self.thumbs = self.launcher.cache_dir / "thumbs"
        self.work = self.launcher.cache_dir / "work"
        self.previews: OrderedDict[str, bytes] = OrderedDict()
        self.bases: OrderedDict[str, object] = OrderedDict()
        self.lock = threading.Lock()
        self.job: Job | None = None
        self.statuses: list[dict] = [self._unchecked() for _ in range(SERVER_COUNT)]
        self.recheck = threading.Event()
        self.key_expired = False
        self.health = ""
        self.unfavorited: list[str] = []      # この起動中にお気に入りから外した写真(選んだまま付け直せるように)
        self.clipped: list[str] = []          # この起動中に取り込んだ画像(クリップボード・画面取り込み。§5.11)
        self.capture: dict | None = None      # 画面取り込みのカウントの進み具合(画面が残りの秒数を見に来る)
        self.capture_cancel = threading.Event()
        self.drop: dict | None = None         # webview へ落とされたファイル・フォルダ(§5.11)。画面が取りに来たら消す
        self.drop_ready = threading.Event()

    # ---- 設定 ----
    def _load_config(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return validate(data if isinstance(data, dict) else {})

    def _save_config(self) -> None:
        self.path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")

    def vrchat_root(self) -> Path:
        return photos.resolve_root(self.config["photo_folder"])

    def root(self) -> Path:
        """基本画面で表示している場所。"""
        if self.config["source"] == "folder":
            return Path(self.config["folder"])
        return self.vrchat_root()

    def server_name(self, index: int) -> str:
        return self.cat.t(f"server.name.{index}")

    def server_url(self, index: int) -> str:
        return self.config["servers"][index] or S.DEFAULT_SERVERS[index]

    def photo(self, value) -> Path | None:
        """画面から届いたパスを検証する。表示している場所の写真か、お気に入り・履歴にある写真だけを開ける。"""
        text = str(value or "")
        if not text:
            return None
        path = Path(text)
        if not path.is_absolute() or not photos.is_photo(path):
            return None
        if photos.in_place(self.root(), path, self.config["source"] == "vrchat") or self.library.knows_photo(text) \
                or any(same(text, p) for p in self.unfavorited) or any(same(text, p) for p in self.clipped):
            return path
        return None

    # ---- ドラッグ&ドロップ(§5.11) ----
    def on_files_dropped(self, msg: dict) -> None:
        """本体が webview へのドロップを受け取って送ってくる(plugin/03_control_channel/to_plugin.md §1)。
        画像ファイルを先に探し、無ければフォルダを使う。使えるものが無ければ何もしない。"""
        paths = [Path(str(x)) for x in msg.get("paths") or [] if str(x).strip()]
        drop = None
        for path in paths:
            if photos.is_photo(path):
                drop = {"kind": "photo", "path": str(path), "folder": str(path.parent), "name": path.name}
                break
        if drop is None:
            for path in paths:
                try:
                    if path.is_dir():
                        drop = {"kind": "folder", "path": str(path), "name": path.name or str(path)}
                        break
                except OSError:
                    pass
        if drop is None:
            drop = {"kind": "none", "name": paths[0].name if paths else ""}
        with self.lock:
            self.drop = drop
        self.drop_ready.set()
        self.launcher.log("info", self.cat.t("log.dropped", kind=drop["kind"], name=drop["name"]))

    # ---- クリップボードの画像(§5.11) ----
    def clip_dir(self) -> Path:
        return self.launcher.cache_dir / "clipboard"

    def _prune_clipboard(self) -> None:
        """取り込んだ画像は新しい CLIP_KEEP 件だけ残す(キャッシュをためこまないため)。"""
        try:
            files = sorted(self.clip_dir().glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return
        for old in files[CLIP_KEEP:]:
            try:
                old.unlink()
            except OSError:
                pass

    # ---- 共有サーバーの状態(§5.6) ----
    @staticmethod
    def _unchecked() -> dict:
        return {"reachable": None, "error": "", "key": "", "maintenance": [], "checked_at": None}

    def server_loop(self) -> None:
        while not self.launcher.stopping.is_set():
            self.check_servers()
            deadline = time.monotonic() + STATUS_INTERVAL_S
            while time.monotonic() < deadline and not self.recheck.is_set():
                if self.launcher.stopping.wait(1.0):
                    return
            self.recheck.clear()

    def check_servers(self) -> None:
        results = []
        for i in range(SERVER_COUNT):
            r = S.fetch_status(self.server_url(i), CLIENT, STATUS_TIMEOUT_S)
            r["maintenance"] = SV.parse_maintenance(r["maintenance"])
            r["checked_at"] = time.time()
            results.append(r)
        with self.lock:
            for i, r in enumerate(results):
                was = self.statuses[i].get("reachable")
                self.statuses[i] = r
                if was is not False and r["reachable"] is False:
                    self.launcher.log("warn", self.cat.t("log.server_unreachable", server=self.server_name(i), url=self.server_url(i), error=r["error"]))
                elif was is False and r["reachable"]:
                    self.launcher.log("info", self.cat.t("log.server_back", server=self.server_name(i), url=self.server_url(i)))
            if any(r["key"] == "expired" for r in results):
                self.key_expired = True
        self._report_health()

    def _report_health(self) -> None:
        """左ペインの色。キーの期限切れ、または3台とも使えない(接続できない・メンテナンス中)ときだけ黄色にする。
        1〜2台が使えないだけなら警告しない(設定の「サーバーの状態」とログで分かる)。変わったときだけ送る。"""
        with self.lock:
            bad = SV.unusable(self.statuses, time.time())
        if self.key_expired:
            text = self.cat.t("error.key_expired")
        elif len(bad) == SERVER_COUNT:
            text = self.cat.t("status.no_server")
        else:
            text = ""
        if text == self.health:
            return
        self.health = text
        if text:
            self.launcher.status("warn", text)
        else:
            self.launcher.status("ok")

    def server_view(self) -> list[dict]:
        now = time.time()
        margin = self.config["maintenance_margin_h"]
        with self.lock:
            order = SV.candidates(self.statuses, now, margin)
            rows = []
            for i, s in enumerate(self.statuses):
                rows.append({"index": i, "url": self.server_url(i), "reachable": s["reachable"], "error": s["error"],
                             "key": s["key"], "checked_at": s["checked_at"],
                             "maintenance": [m for m in s["maintenance"] if m["end"] > now],
                             "in_maintenance": SV.in_maintenance(s, now) is not None,
                             "avoided": SV.avoided_by(s, now, margin) is not None,
                             "active": bool(order) and order[0] == i and s["reachable"] is not False})
        return rows

    # ---- 共有(ジョブのスレッド) ----
    def _run_job(self, job: Job) -> None:
        try:
            if job.kind == "video":
                ffmpeg = self.launcher.cache_dir / FFMPEG_REL
                if not ffmpeg.is_file():
                    raise S.ShareError("ffmpeg_missing")
                data = convert.make_video(ffmpeg, job.path, job.edit, self.work / job.id, self.config["video_seconds"],
                                          self.config["video_fps"], VIDEO_LIMIT, job.cancel.is_set)
            else:
                data = convert.to_jpeg(job.path, job.edit)[0]
            if job.cancel.is_set():
                raise InterruptedError
            job.phase = "uploading"
            url = self._share(job, data)
            if not copy_to_clipboard(url):
                raise S.ShareError("clipboard")
            job.url, job.phase = url, "done"
            self._remember(job)
            self.launcher.log("info", self.cat.t("log.shared", name=job.path.name, url=url, server=self.server_name(job.server)))
            self._notify(self.cat.t("notify.copied"), url)
        except InterruptedError:
            job.phase = "cancelled"
        except S.ShareError as e:
            job.error = self.cat.t("error." + e.code) + (f" ({e.detail})" if e.detail else "")
            job.phase = "error"
            self.launcher.log("warn", self.cat.t("log.failed", name=job.path.name, error=job.error))
            if e.code == "key_expired":
                self.key_expired = True
                self._report_health()
        except Exception as e:  # noqa: BLE001  壊れた画像・FFmpeg の失敗など
            job.error = self.cat.t("error.convert") + f" ({e})"
            job.phase = "error"
            self.launcher.log("warn", self.cat.t("log.failed", name=job.path.name, error=job.error))

    def _share(self, job: Job, data: bytes) -> str:
        """優先順にサーバーを試す。サーバーに届かなかったときだけ次のサーバーで試し直す(§5.6)。"""
        with self.lock:
            order = SV.candidates(self.statuses, time.time(), self.config["maintenance_margin_h"])
        if not order:
            raise S.ShareError("no_server")
        last = None
        for i in order:
            if job.cancel.is_set():
                raise InterruptedError
            job.phase = "uploading"
            try:
                server = self.server_url(i)
                url = self._within_timeout(job, lambda server=server: self._upload_and_confirm(job, server, data))
                job.server = i
                return url
            except S.ShareError as e:
                if e.code not in SV.RETRY_CODES:
                    raise
                last = e
                self.launcher.log("warn", self.cat.t("log.server_retry", server=self.server_name(i), error=self.cat.t("error." + e.code)))
                with self.lock:
                    self.statuses[i] = {**self.statuses[i], "reachable": False, "error": e.detail or e.code,
                                        "checked_at": time.time()}
                self._report_health()
                self.recheck.set()                      # 次の確認を待たずに状態を確かめ直す
        raise last

    def _upload_and_confirm(self, job: Job, server: str, data: bytes) -> str:
        result = S.upload(server, job.kind, data, CLIENT, self.config["upload_timeout_s"])
        job.expires_at = _timestamp(result.get("expires_at"))
        job.phase = "confirming"
        S.confirm(result["url"], self.config["upload_timeout_s"])
        return result["url"]

    def _within_timeout(self, job: Job, fn):
        """1台分のアップロードと確認を合わせて upload_timeout_s で打ち切る。キャンセルされたら結果を待たずに戻る。"""
        box: dict = {}
        worker = threading.Thread(target=lambda: box.update(result=_call(fn)), daemon=True)
        worker.start()
        deadline = time.monotonic() + self.config["upload_timeout_s"]
        while worker.is_alive():
            if job.cancel.is_set():
                raise InterruptedError
            if time.monotonic() >= deadline:
                raise S.ShareError("timeout")
            worker.join(0.1)
        value, error = box["result"]
        if error is not None:
            raise error
        return value

    def _remember(self, job: Job) -> None:
        """履歴(§5.8)と、最近共有したフォルダ(§5.1.1)に残す。"""
        self.library.add_photo_history(str(job.path), job.edit["rot"], job.kind, job.url,
                                       flip_h=job.edit["fh"], flip_v=job.edit["fv"], expires_at=job.expires_at)
        if not photos.in_place(self.vrchat_root(), job.path):         # VRChatの写真は「よく使う場所」に常にある
            self.library.add_folder_history(str(job.path.parent))
        self.library.save()

    def _notify(self, title: str, text: str) -> None:
        xs = self.config["xsoverlay"]
        if xs["enabled"]:
            err = xsoverlay.notify(xs["host"], xs["port"], title, text, "Yuina VRC tools", xs["timeout_s"], xs["volume"])
            if err:
                self.launcher.log("warn", f"XSOverlay: {err}")

    # ---- webview API ----
    def api_state(self, _q, _b) -> dict:
        job = self.job
        return {"theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
                "config": self.config, "default_servers": list(S.DEFAULT_SERVERS), "defaults": DEFAULT_CONFIG,
                "vrchat_root": str(self.vrchat_root()), "servers": self.server_view(), "warn": self.health,
                "ffmpeg": (self.launcher.cache_dir / FFMPEG_REL).is_file(),
                "job": job.view() if job else None}

    def api_strings(self, _q, _b) -> dict:
        return {"lang": self.cat.tag, "strings": self.cat.strings()}

    def _row(self, path: Path, **extra) -> dict:
        try:
            taken, exists = photos.taken(path, path.stat()), path.is_file()
        except OSError:
            taken, exists = None, False
        return {"path": str(path), "name": path.name, "folder": str(path.parent), "taken": taken, "exists": exists,
                "favorite": self.library.is_photo_favorite(str(path)), **extra}

    def api_photos(self, q, _b) -> dict:
        """VRChat の写真フォルダは月ごとに見る。選んだフォルダは月のフォルダも普通のフォルダとして扱い、そのフォルダの写真を見る。
        latest は VRChat の写真で表示できる最新の月(「VRChatの写真」ボタンと、撮影した写真の追従に使う)。"""
        root = self.root()
        current = photos.this_month()
        source = self.config["source"]
        months = photos.month_folders(root) if source == "vrchat" else []
        month = q.get("month") or ""
        latest, rows = photos.pick_month(root, months, current) if months else ("", None)
        if not months:
            month = ""
        elif month not in months:
            month = latest                                             # 開いたとき・「VRChatの写真」を押したとき
        else:
            rows = None if month != latest else rows
        if rows is None:
            rows = photos.list_photos(root, month)
        listing = photos.browse(root) if source == "folder" else {"dirs": [], "parent": ""}
        folder = root / month if month else root
        return {"source": source, "root": str(root), "exists": root.is_dir(), "current": current, "month": month,
                "latest": latest, "months": months, "dirs": listing["dirs"], "parent": listing.get("parent", ""),
                "folder_favorite": source == "folder" and self.library.is_folder_favorite(str(root)),
                "photos": [{"path": str(folder / r["name"]), "name": r["name"], "taken": r["taken"],
                            "favorite": self.library.is_photo_favorite(str(folder / r["name"]))} for r in rows]}

    def api_source(self, _q, body: dict) -> dict:
        if body.get("source") == "folder":
            folder = Path(str(body.get("folder") or ""))
            if not folder.is_dir():
                return {"ok": False, "error": self.cat.t("error.folder") + f" ({folder})"}
            self.config.update(source="folder", folder=str(folder))
        else:
            self.config["source"] = "vrchat"
        self._save_config()
        return {"ok": True}

    def api_places(self, _q, _b) -> dict:
        """フォルダ選択(§5.1.1): よく使う場所・お気に入りのフォルダ・最近共有したフォルダ。"""
        def rows(paths):
            return [{"path": p, "exists": Path(p).is_dir()} for p in paths]
        return {"places": photos.quick_places(self.vrchat_root()),
                "favorites": rows(list(self.library.folder_favorites)), "recent": rows(self.library.recent_folders())}

    def api_folder_favorite(self, _q, body: dict) -> dict:
        path = str(body.get("path") or "")
        if not path:
            return {"ok": False}
        self.library.set_folder_favorite(path, bool(body.get("on")))
        self.library.save()
        return {"ok": True}

    def api_folder_history(self, _q, body: dict) -> dict:
        """最近共有したフォルダを消す。all なら全部。"""
        self.library.remove_folder_history(None if body.get("all") else str(body.get("path") or ""))
        self.library.save()
        return {"ok": True}

    def api_photo_favorite(self, _q, body: dict) -> dict:
        on = bool(body.get("on"))
        path = self.photo(body.get("path")) if on else Path(str(body.get("path") or ""))   # 外すのは消えた写真でもよい
        if path is None or not str(path):
            return {"ok": False, "error": self.cat.t("error.not_found")}
        self.library.set_photo_favorite(str(path), on)
        self.library.save()
        if not on:
            self.unfavorited.append(str(path))
        return {"ok": True}

    def api_favorites(self, _q, _b) -> dict:
        return {"photos": [self._row(Path(r["path"]), at=r["at"]) for r in list(self.library.photo_favorites)]}

    def _expire_urls(self) -> None:
        """URL を残す時間(設定)かサーバーの期限を過ぎた履歴の URL を消す(§5.8)。"""
        if self.library.expire_urls(self.config["history_url_hours"] * 3600):
            self.library.save()

    def api_history(self, _q, _b) -> dict:
        self._expire_urls()
        return {"photos": [self._row(Path(r["path"]), at=r["at"], rotation=r["rotation"], flip_h=r["flip_h"],
                                     flip_v=r["flip_v"], kind=r["kind"], url=r["url"])
                           for r in list(self.library.photo_history)]}

    def api_photo_history(self, _q, body: dict) -> dict:
        """共有した写真の履歴を消す(§5.8)。all なら全部。restore は1件消したときに返した行を元の位置へ戻す。"""
        if isinstance(body.get("restore"), dict):
            ok = self.library.restore_photo_history(body["restore"], int(_num(body.get("index"), 0, 10**6, 0)))
            self.library.save()
            return {"ok": ok}
        path = str(body.get("path") or "")
        if not body.get("all") and not path:
            return {"ok": False}
        removed = self.library.remove_photo_history(None if body.get("all") else path)
        self.library.save()
        return {"ok": True, "removed": {"index": removed[0], "row": removed[1]} if removed else None}

    def api_thumb(self, q, _b):
        path = self.photo(q.get("path"))
        rotation = int(_num(q.get("rot"), 0, 270, 0)) // 90 * 90
        fh, fv = q.get("fh") == "1", q.get("fv") == "1"
        if path is None:
            return None, "text/plain"
        try:
            cached = self.thumbs / (photos.cache_key(path, f"{THUMB_SIZE}r{rotation}h{int(fh)}v{int(fv)}") + ".jpg")
        except OSError:
            return None, "text/plain"
        try:
            return cached.read_bytes(), "image/jpeg"
        except OSError:
            pass
        try:
            data = convert.thumbnail(path, THUMB_SIZE, rotation, fh, fv)
        except Exception:  # noqa: BLE001  書き込み途中・壊れたファイル
            return None, "text/plain"
        self.thumbs.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(data)
        return data, "image/jpeg"

    def api_preview(self, q, _b):
        """編集(回転・反転・切り抜き・画像調整)を反映したプレビュー。size は p(上段)/ v(拡大表示)/ a(画像調整)。"""
        path = self.photo(q.get("path"))
        edit = E.normalize(q.get("edit"))
        size = PREVIEW_SIZES.get(q.get("size"), PREVIEW_SIZES["p"])
        if path is None:
            return None, "text/plain"
        try:
            base_key = photos.cache_key(path, f"{size}|{E.geometry_key(edit)}")
        except OSError:
            return None, "text/plain"
        key = base_key + "|" + E.key(edit)
        with self.lock:
            data = self.previews.get(key)
            base = self.bases.get(base_key)
        if data is not None:
            return data, "image/jpeg"
        try:
            if base is None:
                base = convert.fit(convert.edited_base(path, edit), size)
                with self.lock:
                    self.bases[base_key] = base
                    while len(self.bases) > BASE_CACHE:
                        self.bases.popitem(last=False)
            data = convert.encode_preview(convert.adjust(base, edit["adj"]))
        except Exception:  # noqa: BLE001
            return None, "text/plain"
        with self.lock:
            self.previews[key] = data
            while len(self.previews) > PREVIEW_CACHE:
                self.previews.popitem(last=False)
        return data, "image/jpeg"

    def api_send(self, _q, body: dict) -> dict:
        kind = "video" if body.get("kind") == "video" else "image"
        path = self.photo(body.get("path"))
        if path is None:
            return {"ok": False, "error": self.cat.t("error.not_found")}
        edit = E.normalize(body.get("edit"))
        with self.lock:
            if self.job is not None and not self.job.finished:
                return {"ok": False, "error": self.cat.t("error.busy")}
            self.job = Job(kind, path, edit)
            job = self.job
        threading.Thread(target=self._run_job, args=(job,), name="share", daemon=True).start()
        return {"ok": True, "job": job.view()}

    def api_cancel(self, _q, _b) -> dict:
        job = self.job
        if job is not None and not job.finished:
            job.cancel.set()
            job.phase = "cancelled"                      # 画面の操作はすぐに戻す(送信中の通信は結果を捨てる)
        return {"ok": True}

    def api_copy(self, _q, body: dict) -> dict:
        """履歴の写真を共有したときの URL をもう一度コピーする。期限を過ぎていれば expired。"""
        self._expire_urls()
        row = self.library.history_entry(str(body.get("path") or ""))
        if not row or not row["url"]:
            return {"ok": False, "expired": True}
        return {"ok": copy_to_clipboard(row["url"]), "url": row["url"]}

    def api_qr(self, _q, body: dict) -> dict:
        """写真の中の QR コードを読む(behaviour_edit.md §2)。編集を入れる前の元の写真を読む。"""
        path = self.photo(body.get("path"))
        if path is None:
            return {"ok": False, "error": self.cat.t("error.not_found")}
        try:
            codes = qr.scan(convert.open_rgb(path, 0))
        except qr.Unavailable as e:
            self.launcher.log("error", self.cat.t("log.qr_unavailable", error=str(e)))
            return {"ok": False, "error": self.cat.t("error.qr_unavailable")}
        except Exception as e:  # noqa: BLE001  書き込み途中・壊れたファイル
            return {"ok": False, "error": self.cat.t("error.qr_read") + f" ({e})"}
        self.launcher.log("info", self.cat.t("log.qr_found", name=path.name, count=len(codes)))
        return {"ok": True, "codes": codes}

    def api_open_url(self, _q, body: dict) -> dict:
        """QR コードの URL を既定のブラウザで開く。http / https だけ。"""
        url = str(body.get("url") or "").strip()
        if not qr.is_url(url):
            return {"ok": False}
        try:
            return {"ok": bool(webbrowser.open(url))}
        except Exception:  # noqa: BLE001
            return {"ok": False}

    def api_copy_text(self, _q, body: dict) -> dict:
        """QR コードの中身をクリップボードへコピーする。"""
        text = str(body.get("text") or "")[:qr.MAX_TEXT]
        return {"ok": bool(text) and copy_to_clipboard(text)}

    def _keep(self, image, prefix: str):
        """取り込んだ画像をキャッシュへ PNG で保存する。戻り値は (Path, "") か (None, 理由)。"""
        folder = self.clip_dir()
        stamp = dt.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        path = folder / f"{prefix}_{stamp}_{uuid.uuid4().hex[:4]}.png"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            image.save(path, "PNG")
        except Exception as e:  # noqa: BLE001  書き込めない・壊れた画像
            return None, self.cat.t("error.clipboard_save") + f" ({e})"
        self._prune_clipboard()
        return path, ""

    def _pick(self, path: Path, log_key: str) -> dict:
        """取り込んだ画像を選ばせる。この起動中は普通の写真として開ける(§5.11)。"""
        self.clipped = [str(path)] + [p for p in self.clipped if not same(p, str(path))][:99]
        self.launcher.log("info", self.cat.t(log_key, name=path.name))
        return {"ok": True, "photo": self._row(path)}

    def api_clipboard(self, _q, _b) -> dict:
        """クリップボードの画像を取り込む(§5.11)。画像はキャッシュへ PNG で保存し、以降は普通の写真として扱う。
        エクスプローラーで画像ファイルをコピーしているときは、そのファイルをそのまま使う(写しを作らない)。"""
        kind, value = grab_clipboard()
        if kind is None:
            return {"ok": False, "error": self.cat.t("error.no_clipboard_image")}
        path, error = (value, "") if kind == "path" else self._keep(value, "clipboard")
        if path is None:
            return {"ok": False, "error": error}
        return self._pick(path, "log.clipboard")

    # ---- 画面取り込み(§5.11) ----
    def api_capture(self, _q, body: dict) -> dict:
        """画面を取り込む(§5.11)。カウントが終わるまで応答を返さない。
        カウントをプラグインが数えるのは、本体のウィンドウを最小化している間、画面のタイマーが遅くなるため。
        画面は残りの秒数を /api/capture_state で見に来る。"""
        mode = "window" if body.get("mode") == "window" else "screen"
        seconds = int(_num(body.get("seconds"), 0, 60, self.config["capture_short_s"]))
        self.capture_cancel.clear()                    # 数え始める前に消す(直後に届いたキャンセルを捨てない)
        with self.lock:
            if self.capture is not None:
                return {"ok": False, "error": self.cat.t("error.capture_busy")}
            self.capture = {"mode": mode, "seconds": seconds, "ends_at": time.monotonic() + seconds}
        hwnd = capture.launcher_window() if self.config["capture_hide_window"] else 0
        hidden = capture.hide(hwnd)
        try:
            stopped = self.capture_cancel.wait(seconds) or self.launcher.stopping.is_set()
            if not stopped and hidden:
                stopped = self.capture_cancel.wait(CAPTURE_SETTLE_S)   # 最小化が終わってから取り込む
            if stopped:
                return {"ok": True, "cancelled": True}
            image, error = capture.grab(mode)
        finally:
            if hidden:
                capture.restore(hwnd)
            with self.lock:
                self.capture = None
        if image is None:
            return {"ok": False, "error": self.cat.t(error)}
        path, error = self._keep(image, mode)
        if path is None:
            return {"ok": False, "error": error}
        return self._pick(path, "log.capture_" + mode)

    def api_capture_state(self, _q, _b) -> dict:
        """カウントの残りの秒数。数えているのはプラグインなので、画面が止まっていても進む。"""
        with self.lock:
            run = dict(self.capture) if self.capture else None
        if run is None:
            return {"ok": True, "capture": None}
        left = max(0, int(math.ceil(run["ends_at"] - time.monotonic())))
        return {"ok": True, "capture": {"mode": run["mode"], "seconds": run["seconds"], "remaining": left}}

    def api_capture_cancel(self, _q, _b) -> dict:
        self.capture_cancel.set()
        return {"ok": True}

    def api_dropped(self, _q, _b) -> dict:
        """落とされたファイル・フォルダを画面へ渡す(§5.11)。すぐに返せないときは少し待ってから空で返し、
        画面はまた聞きに来る(落としてから画面が動くまでを短くするため)。"""
        deadline = time.monotonic() + DROP_WAIT_S
        while True:
            self.drop_ready.clear()                      # 読む前に消す(読んだ直後に届いた分を取りこぼさない)
            with self.lock:
                drop, self.drop = self.drop, None
            if drop is not None:
                return {"ok": True, "drop": drop}
            if time.monotonic() >= deadline or self.launcher.stopping.is_set():
                return {"ok": True, "drop": None}
            self.drop_ready.wait(DROP_TICK_S)

    def api_check_servers(self, _q, _b) -> dict:
        self.recheck.set()
        return {"ok": True}

    def api_config(self, _q, body: dict) -> dict:
        cfg = body.get("config")
        if not isinstance(cfg, dict):
            return {"ok": False}
        cfg = {**cfg, "source": self.config["source"], "folder": self.config["folder"]}   # 表示している場所は設定画面で変えない
        changed = validate(cfg)["servers"] != self.config["servers"]
        self.config = validate(cfg)
        self._save_config()
        if changed:
            with self.lock:
                self.statuses = [self._unchecked() for _ in range(SERVER_COUNT)]
            self.key_expired = False
            self.recheck.set()
        return {"ok": True, "config": self.config}

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {
            "/api/state": self.api_state, "/api/strings": self.api_strings, "/api/photos": self.api_photos,
            "/api/thumb": self.api_thumb, "/api/preview": self.api_preview, "/api/send": self.api_send,
            "/api/cancel": self.api_cancel, "/api/copy": self.api_copy, "/api/config": self.api_config,
            "/api/source": self.api_source, "/api/places": self.api_places,
            "/api/folder_favorite": self.api_folder_favorite, "/api/folder_history": self.api_folder_history,
            "/api/photo_favorite": self.api_photo_favorite, "/api/favorites": self.api_favorites,
            "/api/history": self.api_history, "/api/photo_history": self.api_photo_history,
            "/api/clipboard": self.api_clipboard, "/api/dropped": self.api_dropped,
            "/api/capture": self.api_capture, "/api/capture_state": self.api_capture_state,
            "/api/capture_cancel": self.api_capture_cancel,
            "/api/check_servers": self.api_check_servers,
            "/api/qr": self.api_qr, "/api/open_url": self.api_open_url, "/api/copy_text": self.api_copy_text}, launcher=self.launcher)
        server.start()
        L.hello(ui_url=server.url)
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on("files_dropped", self.on_files_dropped)
        L.run_background()
        threading.Thread(target=self.server_loop, name="servers", daemon=True).start()
        L.send({"type": "ui_ready"})
        L.stopping.wait()
        self.drop_ready.set()                           # 待っている /api/dropped をすぐ返す
        self.capture_cancel.set()                       # カウント中の /api/capture もすぐ返す
        if self.job is not None:
            self.job.cancel.set()
        server.stop()
        L.bye()


def _call(fn):
    try:
        return fn(), None
    except Exception as e:  # noqa: BLE001
        return None, e


def _timestamp(value) -> float:
    """サーバーの ISO 8601 の時刻(expires_at)。読めなければ 0。"""
    try:
        return dt.datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return 0.0


def grab_clipboard():
    """クリップボードの画像(§5.11)。戻り値は次のどれか。

    ("image", PIL.Image)  画像そのもの(スクリーンショット・ブラウザからのコピーなど)
    ("path", Path)        画像ファイルをコピーしているとき(エクスプローラーなど)。先頭の1つだけを使う
    (None, None)          画像が無い
    """
    try:
        from PIL import ImageGrab
    except ImportError:
        return None, None
    try:
        data = ImageGrab.grabclipboard()
    except Exception:  # noqa: BLE001  他アプリが開いている・読めない形式
        return None, None
    if isinstance(data, list):
        for name in data:
            path = Path(str(name))
            if photos.is_photo(path):
                return "path", path
        return None, None
    return ("image", data) if data is not None else (None, None)


def copy_to_clipboard(text: str) -> bool:
    """他アプリと競合して一時的に開けないことがあるので、短い間隔で数回だけ再試行する。"""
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


if __name__ == "__main__":
    ImageShare().run()
