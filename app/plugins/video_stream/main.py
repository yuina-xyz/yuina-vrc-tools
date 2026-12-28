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
import threading
import time
from pathlib import Path

import audio
import config as C
import counters as counters_mod
import mpvplay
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
from part_api import ApiMixin
from part_audio import AudioMixin
from part_browser import BrowserMixin
from part_capture import CaptureMixin
from part_encode import LIVE_TOPIC, EncodeMixin
from part_play import MOVIE_SUFFIXES, STILL_SUFFIXES, PlayMixin
from part_preview import PreviewMixin
from part_status import StatusMixin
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
VERSION = "0.1.1"
NAME = "Video Streaming"
CONTROL_TOPIC = "cmd.in.stream.control"
TICK_S = 1.0
TARGET_TICK_S = 0.5                      # 取り込み対象と、切り出す矩形を見直す間隔(behaviour_web.md §10)
# 一度でも絵を出した配信元がこの理由で失われたら、待機中へ移る(behaviour_capture.md §9.3)
LOST_ERRORS = ("window_not_found", "monitor_not_found",
               "camera_not_found", "camera_failed", "file_missing", "file_failed", "capture_failed")
# `camera_busy`(絵が来ない)は入れない。開けた時点では絵が出たか分からず、一度も映っていない
# カメラで待機中へ移ってしまう。理由を出したまま開き直し、他のアプリが手放せばそのまま映る


class VideoStream(CaptureMixin, EncodeMixin, AudioMixin, StatusMixin, PreviewMixin, PlayMixin, BrowserMixin, ApiMixin):
    """状態はすべてここの `__init__` で作り、操作は役割ごとに `part_*.py` へ分けてある。"""

    def __init__(self) -> None:
        self.version = VERSION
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
