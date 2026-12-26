"""動画配信(試作)(doc_v2/standard_plugins/video_stream/README.md)。

画面・ウィンドウ・カメラ・動画ファイル・Edge のページの映像を FFmpeg で RTMP サーバーへ送る。
**符号化する FFmpeg は1つだけ**で、その入力はどの配信元でも同じ「配信サイズの NV12」である(behaviour.md §1)。

    取り込みの土台 ── wgc.py(WGC の1系統)が届いた絵を全部 GPU で NV12 にする。対象は画面か窓で、窓は
      │             ウィンドウ・Web 画面・カメラと動画を描く mpv の窓(mpvplay.py)
      ├──> 表示役(自前の窓)(プレビュー。変換するたびに VRAM のまま渡す)
      │ 目盛りごとに1枚(間隔調整が WGC の時刻で選ぶ)
      ↓
    渡し役(rawpipe.Feed)──配信フレーム率ちょうど──> 符号化役(ffmpeg)──> RTMP / ファイル
      ↑                                              (配信している間だけ動かす)
    画像(images.py)── 待機画面・配信ミュートの画面・静止画。置いている間はこちらを書く

**取り込みの土台は渡し役を動かしたまま差し替えられる**ので、配信中に配信元を変えても配信は切れない。
配信サイズとフレーム率だけは渡し役の作り直しになるので、配信中は反映せず、次に始めたときから効く。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import appaudio
import approute
import audio
import browser as browser_mod
import browser_frame
import browser_wv2
import webview2
import config as C
import counters as counters_mod
import filepick
import mpvplay
import pipeline
import playlist
import rates as rates_mod
import player as PL
import probe as P
import images as images_mod
import rawpipe
import status_window
import stop_timer
import thumbs as thumbs_mod
import wgc
from launcher_client import Catalog, Launcher, WebServer
from runner import Runner


def dpi_aware() -> None:
    """座標を実ピクセルで扱う。**画面・ウィンドウの位置を1つでも取る前に呼ぶ。**
    これが無いと、拡大率 250% の画面では論理 1920x1080 の窓が物理 4804x2702 で返り、
    H.264 の NVENC の上限(4096)を超えて落ちる(measurements.md §7)。"""
    if wgc.set_dpi_aware():
        return
    try:
        import ctypes
        if not ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # PER_MONITOR_AWARE_V2
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        pass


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


def crash_log(data_dir: Path) -> None:
    """落ちたときの記録を {{data_dir}}/crash.log に残す。本体はプラグインの標準エラーを残さないため、
    ネイティブの部品(WGC・表示役など)で落ちると手掛かりが何も残らない。
    faulthandler はアクセス違反でも全スレッドのスタックを書く。スレッドで起きた例外も書く。"""
    import faulthandler
    import sys
    import traceback
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        path = data_dir / "crash.log"
        if path.exists() and path.stat().st_size > 1_000_000:
            path.unlink()                              # 大きくなりすぎたら捨てる
        handle = open(path, "a", encoding="utf-8")
    except OSError:
        return
    handle.write("\n==== started {} pid {} ====\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid()))
    handle.flush()
    faulthandler.enable(file=handle, all_threads=True)

    def write(kind: str, exc_type, exc, tb, where: str = "") -> None:
        handle.write("---- {} {} {}\n".format(time.strftime("%H:%M:%S"), kind, where))
        handle.write("".join(traceback.format_exception(exc_type, exc, tb)))
        handle.flush()

    sys.excepthook = lambda t, e, tb: write("uncaught", t, e, tb)
    threading.excepthook = lambda a: write("thread", a.exc_type, a.exc_value, a.exc_traceback,
                                           getattr(a.thread, "name", ""))


HERE = Path(__file__).resolve().parent
VERSION = "0.1.0"
NAME = "Video Streaming"
STATUS_TOPIC = "state.out.stream.status"
LIVE_TOPIC = "button.out.stream.live"
CONTROL_TOPIC = "cmd.in.stream.control"
TICK_S = 1.0
PREVIEW_IDLE_S = 6.0                     # 画面が来なくなったら、プレビューのためだけの取り込みを止める
EMBED_IDLE_S = 3.0                       # 枠の位置の知らせが途絶えたら、はめ込んだ表示役を隠す
RETRY_S = 10.0                           # 作れなかった取り込み役を、次に試すまで
CAPTURE_SETTLE_S = 0.8                   # 取り込みの設定の変化が落ち着くのを待つ
CAPTURE_BLOCK_S = 1.0                    # 取り込めない状態がこれだけ続いたら、待機画面へ落とす
CAMERA_STALL_S = 5.0                     # カメラからこれだけ絵が来なければ、使えないとみなす
ROUTE_GRACE_S = 3.0                      # 出力先の振り分けがこれだけ確かめられなければ、理由を出す(behaviour_audio.md §5)
TARGET_TICK_S = 0.5                      # 取り込み対象と、切り出す矩形を見直す間隔(behaviour_web.md §10)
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
STILL_SUFFIXES = C.STILL_SUFFIXES
MOVIE_SUFFIXES = (".mp4", ".mkv", ".mov", ".avi", ".webm", ".ts", ".wmv", ".flv", ".m4v")
# 一度でも絵を出した配信元がこの理由で失われたら、待機中へ移る(behaviour_capture.md §9.3)
LOST_ERRORS = ("window_not_found", "monitor_not_found",
               "camera_not_found", "camera_failed", "file_missing", "file_failed", "capture_failed")
# `camera_busy`(絵が来ない)は入れない。開けた時点では絵が出たか分からず、一度も映っていない
# カメラで待機中へ移ってしまう。理由を出したまま開き直し、他のアプリが手放せばそのまま映る
# 配信元は変えず、待機画面を配信したまま待つ理由(behaviour_web.md §11)
STANDBY_WAIT_ERRORS = ("browser_not_running", "browser_not_ready")


class VideoStream:
    def __init__(self) -> None:
        self.launcher = Launcher(NAME, VERSION)
        self.cat = Catalog(HERE / "i18n", self.launcher.lang)
        self.data_dir = self.launcher.data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "settings.json"
        self.cfg = self.load_config()
        self.probe = P.Probe(self.launcher.cache_dir)
        self.encoder = Runner("", self.on_encoder_event)   # 符号化役。配信している間だけ動かす
        # ブラウザの様子(開くまでの内訳・CDP の失敗)は本体のログへ出す
        self.browser = self.make_browser()
        # **ブラウザは同時に2つ開かない。** 開いている間はこの鍵を持つ(behaviour_web.md §2)
        self.browser_lock = threading.Lock()
        self.browser_opening = False                # 開いている途中(画面のボタンを「起動中」にする)
        self.capture: audio.Source | None = None    # 音声の取り込み(音源ごとに差し替える)
        self.audio_feed: rawpipe.PcmFeed | None = None   # 符号化役へ音を渡すパイプ
        self.audio_key: tuple = ()                  # いまの音源の作り
        self.audio_lock = threading.RLock()         # 音源の出し入れ(周期処理と配信開始が同時に来る)
        self.routed: dict = {}                      # 出力先を確かめたプロセス {枠: (pid, デバイス)}。None は分からない
        self.route_waiting: dict = {}               # 確かめられていない振り分け {枠: {target, since, error, logged}}
        self.route_lock = threading.RLock()         # 振り分け(周期処理・ブラウザを閉じる・mpv の出し入れ)
        self.bound_hwnd = 0                         # いま取り込んでいるウィンドウ(アプリ音声の対象)
        self.feed: rawpipe.Feed | None = None       # 渡し役。配信サイズの NV12 をフレーム率ちょうどで書く
        self.feed_key: tuple = ()                   # 渡し役の作り(配信サイズ・フレーム率)
        self.still: images_mod.Image | None = None  # 静止画の配信元の1枚(images.py)
        self.images = images_mod.Bank()             # 画像の置き場。画面の役割と静止画(behaviour_image.md)
        self.role_images: dict = {}                 # 画面の役割 -> いまの配信サイズの1枚
        self.mpv: mpvplay.Mpv | None = None         # カメラと動画を描く mpv(窓を取り込みの土台へ渡す)
        self.mpv_key: tuple = ()                    # mpv の作り。変わったら起動し直す
        self.mpv_media = ""                         # いま開いているもの。変わったら同じ mpv で開き直す
        self.mpv_loop = None                        # mpv に伝えた繰り返しの入り切り
        self.camera_seen = (0, 0.0)                 # (取り込みに届いた枚数, それが増えた時刻)。カメラの見張り
        self.mpv_exe: Path | None = None
        self.wgc_cap: wgc.Capture | None = None     # 取り込みの土台。対象だけ差し替えて使い回す
        self.producer_key: tuple = ()               # いまの取り込み役の作り
        self.producer_at = 0.0                      # それを作った時刻(作り直しを急がないため)
        self.producer_error = ""
        self.target_key: tuple = ()                 # いま向けている対象
        self.src_rect = ()                          # 土台へ押した矩形(None = まだ押していない)
        self.wgc_missing = "not_checked"            # 使えないときの理由。起動時に確かめる
        # ウィンドウの一覧に並べる絵(behaviour_capture.md §10)
        self.thumbs = thumbs_mod.Thumbs(log=lambda text: self.launcher.log("info", text))
        self.mpv_missing = "not_checked"            # mpv が無いときの理由(カメラと動画を配信元にできない)
        self.capture_key = ""                       # 取り込みの内容。変わったら取り込み役を作り直す
        self.capture_pending = ""
        self.capture_changed_at = 0.0
        self.binding = threading.RLock()            # 取り込み役の出し入れ(周期処理と符号化役の組み立てが同時に来る)
        self.reader_notes: list = []                # 配信元の注記(待機画面の画像を読めなかった など)
        self.player: PL.Player | None = None
        self.embedder = PL.Embedder()
        self.player_lock = threading.RLock()
        self.embed_report: dict = {}
        self.embed_seen_at = 0.0
        self.embed_error = ""
        self.notes: list = []
        self.used: dict = {}
        self.counters = counters_mod.Counters()     # 動作状況のリセット(押したときの値を差し引く)
        self.rates = rates_mod.Rates()              # 動作状況の10秒平均(ui_status.md §4)
        # 動作状況の別窓(ui_status.md §5)。配信用ブラウザとは別のプロファイルで開く
        self.status_window = status_window.StatusWindow(self.launcher.cache_dir / "status_window")
        self.ui_url = ""                            # この画面のアドレス。別窓で同じページを開く
        self.error = ""
        self.degraded: list = []
        self.streaming = False
        self.live = False
        self.stop_timer = stop_timer.StopTimer()    # 配信を止めるまでの残り時間(behaviour.md §2.2)
        self.muted = False                          # 配信ミュート。渡し役が待機画面へ切り替わり、音も無音になる
        self.audio_mute = False                     # 音ミュート。絵はそのまま、音だけを無音にする
        self.capture_error = ""                     # 取り込み役を作れない理由。空なら取り込めている
        self.capture_error_at = 0.0                 # その理由が出た時刻(差し替えの一瞬では落とさない)
        self.applied_key = ""                       # 配信に効いている映像・音声の設定
        self.preview_wanted_at = 0.0
        self.preview_wired = None                   # 表示役へつないだ (取り込みの土台, 表示役)
        self.preview_refused = False                # 取り込みを共有テクスチャで渡せない(プレビューに出せない)
        self.media_shown: list = []
        self.source_live = ""                       # 一度でも絵を出した配信元。失われたら待機中へ移る
        self.standby_reason = ""                    # 自動で待機中へ移った理由
        self.file_seek = 0.0                        # 動画ファイルの再生位置(秒)。入れ直すときの開始位置
        self.file_paused = False                    # 動画ファイルを一時停止しているか
        self.picker = playlist.Picker()             # フォルダの再生で次のファイルを決める(シャッフルの残りを持つ)
        # **起動したときは、保存した配信元によらず待機中から始める。**
        # 前に選んだ配信元の映像がいきなり出るのを防ぐ(config.md §1)
        self.cfg["source"] = "standby"

    # ---- 設定 ----
    def load_config(self) -> dict:
        try:
            return C.load(json.loads(self.config_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return C.validate({})

    def save_config(self) -> str:
        try:
            self.config_path.write_text(json.dumps(C.stored(self.cfg), ensure_ascii=False, indent=2), encoding="utf-8")
            return ""
        except OSError as e:
            return repr(e)[:200]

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

    def on_encoder_event(self, kind: str, detail: str) -> None:
        if kind == "error" and self.streaming:
            self.error = detail
            self.streaming = False
            self.set_live(False)
        self.report_status()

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

    # ---- 周期処理 ----
    def tick_capture(self) -> None:
        """取り込み役を、いまの設定に合わせて出し入れする。**符号化役には触らない。**"""
        want = self.streaming or self.preview_wanted()
        if not self.probe.ready():
            return
        if not want:
            if not self.encoder.running():
                self.release_source()                     # 誰も見ていない・配信もしていない
                self.release_audio()
                self.set_capture_error("")
            return
        if not self.capture_alive():
            self.capture_key = self.current_capture_key()  # まだ何も無いので、落ち着くのを待たない
        elif not self.capture_settled(time.monotonic()):
            return
        bound = self.ensure_producer(self.resolve_target())
        self.ensure_audio()
        self.check_standby(bound)
        if not self.streaming:
            self.error = bound.get("error", "")            # 配信していない間の理由は取り込み役から出す

    def check_standby(self, bound: dict) -> None:
        """**一度でも絵を出した配信元が失われたら、待機中へ移る**(behaviour_capture.md §9.3)。

        まだ一度も出せていないものからは移らない。配信元を選んだ直後や、Web 画面を選んで
        まだ Edge を開いていない間に待機中へ逃げてしまい、選び直せなくなるためである。"""
        src = self.cfg["source"]
        if src == "standby":
            return
        error = bound.get("error", "")
        if not error:
            self.source_live = src
            return
        if self.source_live != src or error not in LOST_ERRORS:
            return
        self.standby_reason = error
        self.source_live = ""
        self.cfg["source"] = "standby"
        self.save_config()
        self.launcher.log("info", self.cat.t("log.standby", reason=self.cat.t("error." + error)))

    def target_loop(self) -> None:
        """取り込み対象と切り出す矩形だけを見直す。エンジンより短い間隔で回す
        (Edge の表示領域は 0.5秒ごとに取り直す・behaviour_web.md §10)。"""
        while not self.launcher.stopping.is_set():
            try:
                self.apply_target()
            except Exception as e:  # noqa: BLE001  差し替えに失敗しても配信は続ける
                self.launcher.log("error", "target: {!r}".format(e))
            self.launcher.stopping.wait(TARGET_TICK_S)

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

    def tick_loop(self) -> None:
        while not self.launcher.stopping.is_set():
            try:
                self.sample_rates()
                self.publish_state()
                self.tick_capture()
                self.tick_player()
                self.tick_playlist()
                self.update_media()
                self.apply_routes()
                self.tick_timer()
                if self.live and not self.encoder.running():
                    self.streaming = False
                    self.set_live(False)
                    self.report_status()
            except Exception as e:  # noqa: BLE001  周期処理で落ちても配信は続ける
                self.launcher.log("error", "tick: {!r}".format(e))
            self.launcher.stopping.wait(TICK_S)

    # ---- webview の API ----
    def api_state(self, _q, _b) -> dict:
        devices = self.probe.devices()
        sound = audio.devices()
        return {
            "theme": self.launcher.theme, "lang": self.cat.tag, "version": VERSION,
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

    def make_browser(self):
        """設定で選んだ作り方のブラウザを用意する(behaviour_web.md §1)。

        - `edge`: PC の Microsoft Edge の窓を借りて、自前の窓へはめ込む(`browser.py`)
        - `webview2`: WebView2 を自前の窓に載せる(`browser_wv2.py`)
        """
        module = browser_wv2 if self.cfg["web"]["engine"] == "webview2" else browser_mod
        return module.Browser(self.data_dir, self.launcher.cache_dir,
                              on_log=lambda text: self.launcher.log("info", "browser: " + text),
                              t=self.cat.t, on_ui=self.browser_op)

    def switch_browser(self) -> None:
        """作り方を変えたとき。**開いていれば閉じてから入れ替える。** 開いている途中なら済むのを待つ。"""
        with self.browser_lock:
            self.route("web", 0, "")
            self.browser.close()
            self.browser = self.make_browser()

    def open_browser(self, show: bool = True) -> bool:
        """配信用ブラウザを開く。開いていれば、`show` のときだけ前面に出す。

        **開いている途中に呼ばれたら、もう1つは開かずにそれが済むのを待つ**(behaviour_web.md §2)。
        """
        with self.browser_lock:
            return self._open_browser_locked(show)

    def open_browser_later(self) -> None:
        """画面のボタンから開く。**開き終わるまで待たずに返し**、途中は `browser.opening` で知らせる。

        開いている途中に押されたときは何もしない(連打で Edge が2つ起動しないように)。
        """
        if not self.browser_lock.acquire(blocking=False):
            return

        def run() -> None:
            try:
                self._open_browser_locked(True)
            except Exception as e:  # noqa: BLE001
                self.launcher.log("warn", "browser: open: {!r}".format(e))
            finally:
                self.browser_opening = False
                self.browser_lock.release()
        self.browser_opening = True                  # 次の `/api/live` から「起動中」になる
        threading.Thread(target=run, name="browser-open", daemon=True).start()

    def _open_browser_locked(self, show: bool) -> bool:
        if self.browser.running():
            if show:
                self.browser.send("show")
            return True
        self.browser_opening = True
        try:
            return self.browser.open(self.cfg["web"])
        finally:
            self.browser_opening = False

    def browser_op(self, op: str, **fields) -> None:
        """配信用ブラウザのツールバーから届いた操作(behaviour_web.md §6・§7)。

        **設定を触るもの(ホーム・拡大率・お気に入り)もここで引き受ける。**
        ブラウザの窓のスレッドとは別のスレッドから呼ばれる。
        """
        web = self.cfg["web"]
        if op == "navigate":
            self.api_browser(None, {"op": "navigate", "url": fields.get("url", "")})
        elif op == "home":
            self.browser.send("navigate", url=web["home_url"])
        elif op == "zoom":
            zoom = browser_frame.next_zoom(float(web["zoom"]), int(fields.get("direction", 1)))
            if zoom != web["zoom"]:
                web["zoom"] = zoom
                self.save_config()
                self.browser.web["zoom"] = zoom
                self.browser.apply_page()
        elif op == "fav_add":
            self.add_favourite(self.browser.state.get("url", ""), self.browser.state.get("title", ""))
        elif op == "close":
            self.api_browser(None, {"op": "close"})
        else:
            self.browser.send(op, **fields)

    def add_favourite(self, url: str, title: str) -> bool:
        """お気に入りへ1件足す。**同じアドレスがあれば足さない**(behaviour_web.md §7)。"""
        url = str(url or "").strip()
        if not url or url.startswith(("about:", "data:")):
            return False
        items = list(self.cfg["web"]["favourites"])
        if any(item["url"].lower() == url.lower() for item in items):
            return False
        items.append({"title": str(title or "").strip() or url, "url": url})
        self.cfg["web"]["favourites"] = C.favourites(items)
        self.save_config()
        self.browser.web["favourites"] = self.cfg["web"]["favourites"]
        if self.browser.frame is not None:
            self.browser.frame.set_favourites(self.cfg["web"]["favourites"])
        return True

    def api_browser(self, _q, body: dict) -> dict:
        op = str(body.get("op", ""))
        if op in ("open", "show"):
            # 開き終わるまで待たない。結果は `/api/live` の `browser` で分かる
            self.open_browser_later()
            return {"ok": True}
        if op == "close":
            if self.browser_opening:
                return {"ok": False, "error": "browser_opening"}   # 開いている途中は閉じない
            self.route("web", 0, "")                      # 終わる前に出力先を既定へ戻す
            self.browser.close()
            return {"ok": True}
        if op == "navigate":
            url = str(body.get("url", "")).strip()
            if not self.browser.running():
                self.open_browser_later()                # 開くときはホームから(behaviour_web.md §2)
            elif url:
                self.browser.send("navigate", url=url)
            return {"ok": True}
        if op == "fav_add":
            added = self.add_favourite(str(body.get("url", "")) or self.browser.state.get("url", ""),
                                       str(body.get("title", "")) or self.browser.state.get("title", ""))
            return {"ok": added, "favourites": self.cfg["web"]["favourites"]}
        if op in ("back", "forward", "reload", "stop", "clear_data"):
            self.browser.send(op)
            return {"ok": True}
        return {"ok": False, "error": "unknown op"}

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

    # ---- 本体からの通知 ----
    def on_control(self, _sender: str, topic: str, payload: bytes) -> None:
        if topic != CONTROL_TOPIC:
            return
        try:
            op = json.loads(payload.decode("utf-8")).get("op")
        except (ValueError, UnicodeDecodeError):
            return
        if op == "start":
            self.start()
        elif op == "stop":
            self.stop()

    def on_mute(self, msg: dict) -> None:
        """左ペインのミュート。`screen` は配信ミュート、`stream` / `mic` は音ミュートとして扱う(behaviour.md §7)。"""
        kind, muted = msg.get("kind"), bool(msg.get("muted"))
        if kind == "screen":
            self.set_muted(muted)
            return
        if kind in ("stream", "mic"):
            self.set_audio_muted(muted)
        self.media_shown = []                             # 実際の状態を送り直す
        self.update_media()

    def on_dropped(self, msg: dict) -> None:
        """動画・画像をページへ落としたら、その1つを配信元にする。"""
        for raw in msg.get("paths", []):
            path = Path(raw)
            if self.cfg["source"] == "standby" and path.suffix.lower() in STILL_SUFFIXES and path.is_file():
                self.cfg["standby"]["path"] = str(path)   # 待機中の間は、待機画面の絵にする
                self.save_config()
                return
            if path.suffix.lower() in MOVIE_SUFFIXES + STILL_SUFFIXES and path.is_file():
                self.choose_file(path)
                return

    # ---- 起動・終了 ----
    def run(self) -> None:
        L = self.launcher
        server = WebServer(HERE / "web", {
            "/api/state": self.api_state, "/api/live": self.api_live, "/api/strings": self.api_strings,
            "/api/save": self.api_save, "/api/reset": self.api_reset, "/api/action": self.api_action,
            "/api/browser": self.api_browser, "/api/profile": self.api_profile, "/api/embed": self.api_embed,
            "/api/popup": self.api_popup, "/api/thumb": self.api_thumb,
        }, launcher=L)
        server.start()
        self.ui_url = server.url
        L.hello(ui_url=server.url)
        L.on_link = self.on_control
        L.on("language_changed", lambda msg: self.cat.set_lang(msg["lang"]))
        L.on("mute", self.on_mute)
        L.on("files_dropped", self.on_dropped)
        L.on("ui_geometry", self.on_ui_geometry)
        L.run_background()
        self.probe.scan()
        self.wgc_missing = wgc.available()
        self.mpv_exe = mpvplay.mpv_path(self.launcher.cache_dir)
        self.mpv_missing = "" if self.mpv_exe else "mpv_missing"
        for reason in (self.wgc_missing, self.mpv_missing):
            if reason:
                self.launcher.log("info", reason)
        self.encoder.exe = str(self.probe.exe or "ffmpeg")
        self.report_status()
        threading.Thread(target=self.tick_loop, name="tick", daemon=True).start()
        threading.Thread(target=self.target_loop, name="target", daemon=True).start()
        L.send({"type": "ui_ready"})

        L.stopping.wait()
        self.encoder.stop(wait_s=4.0, end_inputs=self.end_encoder_inputs)   # 止まったことが分かる値を先に流す
        L.publish(LIVE_TOPIC, b"\x00")
        self.live = self.streaming = False
        self.publish_state()
        self.stop_player()
        self.release_audio_feed()
        self.release_audio()
        self.release_source()
        self.clear_routes()                               # 相手が生きているうちに既定へ戻す
        self.browser.close()
        self.status_window.close()
        server.stop()
        L.bye()


if __name__ == "__main__":
    crash_log(Path(os.environ.get("LAUNCHER_DATA_DIR", str(HERE / "_data"))))
    dpi_aware()
    VideoStream().run()
