"""動画配信の判定部分(プロセスを起動しない)。"""

import struct
import time
from pathlib import Path

import pytest

from plugin_loader import _load


# ---- 動画配信: 設定の丸めと FFmpeg の引数(符号化役・取り込み役) ----
def _vs_caps(encoder="libx264", kind="software"):
    return {"video_encoder": encoder, "video_kind": kind, "audio_encoder": "aac",
            "hwaccels": {"cuda"}}


def _vs_feed(width=1920, height=1080):
    """渡し役が書き込むパイプ。配信元によらず、いつも配信サイズの NV12 である。"""
    return {"pipe": "FEED", "size": (width, height)}


def _vs_chain(args):
    return args[args.index("-filter_complex") + 1]


def test_video_stream_config_is_clamped_and_key_is_hidden():
    C = _load("video_stream", "config")
    cfg = C.validate({"video": {"width": 1921, "fps": 999, "codec": "mpeg2", "keyframe_frames": 9999},
                      "source": "nope", "output": {"url": "rtmp://h/live/", "key": "/secret/"},
                      "preview": {"mode": "direct", "fps": 9},
                      "capture": {"wgc_backend": "python", "hw": "gpu"},
                      "window": {"method": "window_direct"}, "web": {"topmost": False}})
    # 配信サイズもフレーム率も決まった選択肢だけ。知らない値はいちばん近いものへ寄せる
    assert (cfg["video"]["width"], cfg["video"]["height"]) == (1920, 1080)
    assert cfg["video"]["fps"] == 120
    assert C.validate({"video": {"width": 3000, "height": 1700}})["video"]["width"] == 2560
    assert C.validate({"video": {"fps": 50}})["video"]["fps"] == 60           # 既定も 60
    assert C.validate({"video": {"fps": 24}})["video"]["fps"] == 30           # 選択肢は 120 / 60 / 30 だけ
    assert C.validate({"video": {"fps": 72}})["video"]["fps"] == 60
    assert cfg["video"]["codec"] == "h264" and cfg["source"] == "standby"     # 知らない値は既定へ
    assert C.validate({"video": {"codec": "h264"}})["video"]["codec"] == "h264"   # 保存した形式は活かす
    assert "bufsize_factor" not in C.validate({"video": {"bufsize_factor": 4}})["video"]   # 設定に持たない
    assert "preview" not in cfg          # プレビューの大きさは窓で決まるので、設定に持たない(古いキーは捨てる)
    assert "wgc_backend" not in cfg["capture"]                               # 廃止したキーは残さない
    # 取り込みは1本にまとめたので、取り込み方法を選ぶキーはどれも残さない
    assert set(cfg["capture"]) == {"decode_hw", "cursor"}
    assert "method" not in cfg["window"] and "method" not in cfg["web"] and "topmost" not in cfg["web"]
    # 既定は待機中(カメラなどで意図しない映像が出るのを防ぐ)。取り込みの土台が受け持つのは画面系だけ
    assert not C.is_screen_source(cfg) and not C.is_screen_source(C.validate({"source": "camera"}))
    assert C.is_screen_source(C.validate({"source": "screen"}))
    assert cfg["video"]["keyframe_unit"] == "seconds" and cfg["video"]["keyframe_frames"] == 1200
    assert C.destination(cfg) == "rtmp://h/live/secret"
    assert "secret" not in C.safe_destination(cfg)
    # 音声は 48kHz・ステレオ・32bit フロート・AAC で固定なので、設定には持たない
    assert set(cfg["audio"]) == {"pc", "pc_device", "input", "input_device", "bitrate_kbps", "offset_ms"}
    assert "codec" not in C.validate({"audio": {"codec": "opus"}})["audio"]
    assert "fit" not in cfg["video"] and "mute_page" not in cfg["web"]
    merged = C.merge(cfg, {"audio": {"bitrate_kbps": 200}})
    assert merged["audio"]["bitrate_kbps"] == 192


def test_video_stream_profile_is_copied_into_the_stream_settings():
    """配信は選んだプロファイルの映像・音声ビットレート・配信先を使う。設定ファイルには写しを書かず、
    プロファイルの外に残った古い値は読み捨てる(behaviour_profile.md §1)。"""
    C = _load("video_stream", "config")
    empty = C.load({"video": {"fps": 30}, "output": {"url": "rtmp://old/live", "key": "k"},
                    "audio": {"bitrate_kbps": 192}})
    assert empty["profiles"] == [] and empty["profile"] == ""
    assert empty["video"]["fps"] == 60 and empty["output"]["url"] == C.DEFAULTS["output"]["url"]
    assert empty["audio"]["bitrate_kbps"] == 160                       # 古い値は引き継がない

    # 新規作成は既定値で末尾に足す。最初の1つだけは選ぶ
    made = C.draft_profile("A")
    assert made["id"] == "" and made["preset"] == "youtube" and empty["profiles"] == []
    assert made["video"]["bitrate_kbps"] == 12000 and made["video"]["codec"] == "h264"   # YouTube の推奨値(1080p・60fps)
    cfg, first = C.save_profile(empty, made)
    assert first and cfg["profile"] == first and cfg["video"]["bitrate_kbps"] == 12000

    edit = C.update_profile                       # 画面の編集と同じ(差分を重ねてすぐ保存する)

    # 重ねて整えるだけの edit_profile() は設定を変えない
    C.edit_profile(C.selected_profile(cfg), {"video": {"fps": 30}})
    assert cfg["video"]["fps"] == 60
    cfg = edit(cfg, first, {"video": {"fps": 30, "bitrate_kbps": 9000}, "audio_bitrate_kbps": 128,
                            "output": {"key": "yt", "url": "rtmp://ignored"}})
    assert cfg["video"]["fps"] == 30 and cfg["audio"]["bitrate_kbps"] == 128
    assert C.destination(cfg) == "rtmp://a.rtmp.youtube.com/live2/yt"   # YouTube は配信アドレスが固定
    stored = C.stored(cfg)
    assert "video" not in stored and "output" not in stored and "bitrate_kbps" not in stored["audio"]
    assert C.load(stored)["video"]["fps"] == 30                           # 読み直しても同じ

    # TopazChat: キーは英数字10文字で作り、再生用URLはキーから作る。動画ビットレートは 1000 kbps から、2000 kbps まで
    cfg = edit(cfg, first, {"preset": "topaz"})
    topaz = C.selected_profile(cfg)
    key = topaz["output"]["key"]
    assert len(key) == 10 and key.isalnum() and key != "yt"
    assert topaz["play_urls"] == ["rtsp://topaz.chat/live/" + key, ""]
    assert cfg["video"]["bitrate_kbps"] == 1000 and C.destination(cfg) == "rtmp://topaz.chat/live/" + key
    cfg = edit(cfg, first, {"video": {"bitrate_kbps": 5000}})
    assert cfg["video"]["bitrate_kbps"] == 2000
    cfg = edit(cfg, first, {"output": {"key": "mine"}, "play_urls": ["x", "y"]})
    assert C.selected_profile(cfg)["play_urls"] == ["rtsp://topaz.chat/live/mine", ""]

    # カスタム: 再生用URLを2つ持ち、出し先にファイルも選べる。前の配信先のキーは空にする
    cfg = edit(cfg, first, {"preset": "custom", "play_urls": ["a", "b"],
                            "output": {"kind": "file", "file_path": "o.mp4"}})
    assert C.selected_profile(cfg)["play_urls"] == ["a", "b"] and C.destination(cfg) == "o.mp4"
    assert C.selected_profile(cfg)["output"]["key"] == ""
    cfg = edit(cfg, first, {"output": {"kind": "rtmp", "url": "rtmp://mine/live", "key": "c"}})

    # YouTube へ戻すと、前の入力(配信アドレス・キー・再生用URL・ファイル)を空にし、推奨ビットレートにする
    cfg = edit(cfg, first, {"preset": "youtube"})
    yt = C.selected_profile(cfg)
    assert yt["output"]["key"] == "" and yt["output"]["file_path"] == "" and yt["play_urls"] == ["", ""]
    assert yt["output"]["url"] == "rtmp://a.rtmp.youtube.com/live2" and yt["channel_id"] == ""
    assert cfg["video"]["bitrate_kbps"] == 10000                      # 1080p・30fps
    # 再生用URLはチャンネルIDから作る(書き換えは効かない)。チャンネルのURLを貼られても ID だけを取る
    cfg = edit(cfg, first, {"channel_id": "https://www.youtube.com/channel/UCabc_-12/featured",
                            "play_urls": ["x", "y"]})
    yt = C.selected_profile(cfg)
    assert yt["channel_id"] == "UCabc_-12"
    assert yt["play_urls"] == ["https://www.youtube.com/channel/UCabc_-12/live", ""]
    # 配信サイズ・フレームレートを変えると推奨値にし直す。ビットレートは手で変えられる
    cfg = edit(cfg, first, {"video": {"width": 3840, "height": 2160, "fps": 120}})
    assert cfg["video"]["bitrate_kbps"] == 35000
    cfg = edit(cfg, first, {"video": {"bitrate_kbps": 20000}})
    assert cfg["video"]["bitrate_kbps"] == 20000
    # TopazChat へ変えるとチャンネルIDと再生用URLを空にし、キーを作り直す
    cfg = edit(cfg, first, {"preset": "topaz"})
    topaz = C.selected_profile(cfg)
    assert topaz["channel_id"] == "" and topaz["play_urls"][0] == "rtsp://topaz.chat/live/" + topaz["output"]["key"]
    cfg = edit(cfg, first, {"preset": "custom"})
    assert C.selected_profile(cfg)["output"]["url"] == "" and C.selected_profile(cfg)["play_urls"] == ["", ""]

    # 複製は元のすぐ後ろに入り、選び直さない。2つ目からの新規は末尾に入り、選び直さない
    cfg, third = C.save_profile(cfg, C.draft_profile("C"))
    cfg, second = C.duplicate_profile(cfg, first, "B")
    assert [p["name"] for p in cfg["profiles"]] == ["A", "B", "C"] and cfg["profile"] == first
    assert C.selected_profile(cfg)["output"]["url"] == ""                 # 複製しても元は変わらない
    # 並びは1つずつ動かす。端では動かない。選んでいるものは変えない
    cfg = C.move_profile(cfg, third, -1)
    assert [p["name"] for p in cfg["profiles"]] == ["A", "C", "B"]
    assert C.move_profile(cfg, first, -1)["profiles"] == cfg["profiles"]
    assert C.move_profile(cfg, second, 1)["profiles"] == cfg["profiles"]
    cfg = C.move_profile(cfg, first, 1)
    assert [p["name"] for p in cfg["profiles"]] == ["C", "A", "B"] and cfg["profile"] == first
    # 消すと残りの先頭を選び、無くなれば既定値に戻る
    cfg = C.select_profile(cfg, second)
    cfg = C.delete_profile(cfg, second)
    assert cfg["profile"] == third
    cfg = C.delete_profile(C.delete_profile(cfg, third), first)
    assert cfg["profile"] == "" and cfg["video"] == C.DEFAULTS["video"]


def test_video_stream_selected_target_changes_only_with_the_chosen_thing():
    """同じ配信元の中で対象を選び直したら配信ミュートを入れる。比べるのは、いまの配信元で
    選んでいるものだけである(behaviour.md §3)。"""
    C = _load("video_stream", "config")
    cfg = C.validate({"source": "camera", "camera": {"name": "A"}})
    assert C.selected_target(cfg) == "A"
    assert C.selected_target(C.merge(cfg, {"camera": {"name": "B"}})) == "B"
    assert C.selected_target(C.merge(cfg, {"camera": {"fps": 15}})) == "A"       # 取り込みの設定は数えない
    assert C.selected_target(C.merge(cfg, {"screen": {"monitor": 1}})) == "A"    # ほかの配信元の欄も数えない
    window = C.validate({"source": "window", "window": {"title": "X", "hwnd": 5}})
    assert C.selected_target(window) != C.selected_target(C.merge(window, {"window": {"hwnd": 6}}))
    assert C.selected_target(C.validate({"source": "standby"})) is None
    assert C.selected_target(C.validate({"source": "web"})) is None


def test_video_stream_counter_reset_subtracts_until_the_counter_is_rebuilt():
    """動作状況のリセットは押したときの値を差し引く。数える相手が作り直されたら、覚えた値を捨てる
    (ui_status.md §3)。今の値(未読など)は戻さない。"""
    K = _load("video_stream", "counters")
    counters, feed = K.Counters(), object()
    counters.mark("feed", (feed,), {"written": 100, "dropped": [3, 1], "unread": 2}, ("written", "dropped"))
    got = counters.apply("feed", (feed,), {"written": 130, "dropped": [5, 1], "unread": 4})
    assert got == {"written": 30, "dropped": [2, 0], "unread": 4}
    # 同じ相手が内側で数え直した(覚えた値より小さい)ときは、そのまま出す
    assert counters.apply("feed", (feed,), {"written": 7})["written"] == 7
    # 開始した時刻も相手に含められる(符号化役は入り直すたびに0から数える)
    counters.mark("encoder", ("runner", 10.0), {"frame": 50}, ("frame",))
    assert counters.apply("encoder", ("runner", 10.0), {"frame": 60})["frame"] == 10
    assert counters.apply("encoder", ("runner", 20.0), {"frame": 60})["frame"] == 60
    assert counters.apply("encoder", ("runner", 10.0), {"frame": 80})["frame"] == 80   # 捨てたので戻らない
    assert counters.apply("audio", (feed,), {"written": 9}) == {"written": 9}         # 押していない区分


def test_video_stream_stop_timer_starts_at_an_hour_and_extends_up_to_three_hours_left():
    """停止タイマーは残り1時間から数え、延長は30分ずつ。残りが3時間を超える延長は断る。
    時間が減れば、また延ばせる(behaviour.md §2.2)。"""
    T = _load("video_stream", "stop_timer")
    timer = T.StopTimer()
    assert timer.extend(0.0) == "not_streaming" and not timer.expired(0.0)
    timer.start(100.0)
    assert timer.info(100.0)["remaining_s"] == 3600
    assert [timer.extend(100.0) for _ in range(5)] == ["", "", "", "", "timer_max"]
    assert timer.remaining(100.0) == 3 * 3600
    assert timer.extend(100.0 + 1800) == ""                     # 30分たてば、また延ばせる
    assert timer.info(100.0 + 0.5)["remaining_s"] == 3 * 3600 + 1800        # 残りは切り上げた秒
    assert not timer.expired(100.0 + 3 * 3600 + 1799) and timer.expired(100.0 + 3 * 3600 + 1800)
    timer.clear()
    assert not timer.running() and timer.info(0.0)["remaining_s"] == 0


def test_video_stream_rates_average_over_ten_second_windows():
    """動作状況の平均は10秒ずつ区切る。10秒たつまでは None で、出したら次の区切りまで変えない。
    相手が作り直されたら捨て、内側で数え直したら区切りだけを始め直す(ui_status.md §4)。"""
    R = _load("video_stream", "rates")
    rates, feed = R.Rates(), object()
    rates.sample("feed", (feed,), 100.0, {"written": 0})
    rates.sample("feed", (feed,), 109.0, {"written": 270})
    assert rates.per_second("feed", "written") is None                     # 10秒たっていない
    rates.sample("feed", (feed,), 110.5, {"written": 315})
    assert round(rates.per_second("feed", "written"), 2) == 30.0           # 315 枚 / 10.5 秒
    assert rates.delta("feed", "written") == 315
    assert rates.per_second_all("feed") == {"written": 30.0}
    rates.sample("feed", (feed,), 115.0, {"written": 500})
    assert round(rates.per_second("feed", "written"), 2) == 30.0           # 次の区切りまで変えない
    rates.sample("feed", (feed,), 116.0, {"written": 3})                   # 内側で数え直した
    assert round(rates.per_second("feed", "written"), 2) == 30.0
    rates.sample("feed", (feed,), 126.0, {"written": 303})
    assert rates.per_second("feed", "written") == 30.0
    rates.sample("feed", (object(),), 127.0, {"written": 0})               # 作り直された
    assert rates.per_second("feed", "written") is None
    rates.forget("feed")
    assert rates.delta("feed", "written") is None


def test_video_stream_window_thumbnail_is_an_opaque_bottom_up_bmp():
    """ウィンドウの一覧の絵は 24bit の BMP(behaviour_capture.md §10.1)。行は下から、アルファは捨てる。"""
    np = pytest.importorskip("numpy")
    T = _load("video_stream", "thumbs")
    bgra = np.zeros((2, 3, 4), np.uint8)
    bgra[0, 0] = (1, 2, 3, 0)                     # 上の行の左端。アルファ 0 でも見える色のまま
    data = T.bmp(bgra)
    offset, = struct.unpack("<I", data[10:14])
    width, height, _planes, bits = struct.unpack("<iiHH", data[18:30])
    assert (width, height, bits) == (3, 2, 24)
    row = 12                                      # 3画素 x 3バイト = 9 を4バイト境界へ
    assert len(data) == offset + row * 2
    assert data[offset + row:offset + row + 3] == bytes((1, 2, 3))   # 上の行はファイルでは2行目
    assert data[offset:offset + 3] == bytes(3)


def test_video_stream_runner_commits_progress_per_block():
    """FFmpeg の `-progress` は `progress=` の行で1組が終わる。組み途中の値は出さず、
    まとめて入れて届いた時刻を `at` に置く(10秒平均はこの時刻で割る)。"""
    runner = _load("video_stream", "runner").Runner("")
    runner._on_progress("frame", "300")
    runner._on_progress("total_size", "1048576")
    runner._on_progress("out_time_us", "10000000")
    assert runner.stats == {}
    runner._on_progress("progress", "continue")
    assert runner.stats["frame"] == 300 and runner.stats["sent_bytes"] == 1048576
    assert runner.stats["out_time_s"] == 10.0 and runner.stats["at"] > 0


def test_video_stream_standby_is_a_source_and_keeps_its_own_screen():
    """待機中は配信元の1つである。待機画面は**画像1枚だけ**で、絵は RGB のまま受け取るので、
    配信サイズへ合わせる filter からは limited へ寄せる指定を外す(images.py・behaviour_image.md §1)。"""
    C, P = _load("video_stream", "config"), _load("video_stream", "pipeline")
    cfg = C.validate({"source": "standby", "standby": {"path": " a.png ", "text": "  休憩中  ", "nope": 1}})
    assert cfg["source"] == "standby" and not C.is_screen_source(cfg)
    assert cfg["standby"] == {"path": "a.png"}                # 文字の設定は持たない
    assert C.validate({})["standby"] == {"path": ""}
    chain = P.scale_chain(1920, 1080)
    # 縮め方は面積平均で固定。色は RGB のまま受け取るので limited へ寄せない(behaviour_image.md §1)
    assert "out_range=tv" not in chain and "flags=area" in chain and "pad=1920:1080" in chain


class _VsSlot:
    """取り込みの土台から借りた1枚の代わり。"""

    def __init__(self, n, released):
        self.n, self.released = n, released

    def buffer(self):
        return b"frame-%d" % self.n

    def release(self):
        self.released.append(self.n)


def test_video_stream_feed_writes_an_image_without_touching_the_capture():
    """待機画面・配信ミュートの画面・静止画は、渡し役に**画像を置くだけ**である。置いている間は
    取り込みの土台に求めない。取り込みには触らないので、プレビューには今の映像が出続ける
    (behaviour_image.md §3)。"""
    R = _load("video_stream", "rawpipe")
    feed = R.Feed(size=(64, 32), pix="nv12", fps=30)
    asked = []
    feed.set_pull(lambda late: asked.append(late) or ("repeat", None), source="wgc")
    image = bytes(64 * 32 * 3 // 2)
    assert feed.set_image(image) is True
    assert feed.set_image(b"short") is False            # 大きさの合わないものは受け取らない
    assert feed.writing_image()
    held = R._Held(feed)
    data, _ = feed._next_picture(held, 0.0, b"blank")
    assert data is image and asked == []                # 画像を置いている間は土台に求めない
    assert feed.stats()["source"] == "wgc"              # 動かしたままなので、動作状況にはそちらを出す
    feed.set_image(None)
    assert not feed.writing_image()
    data, fresh = feed._next_picture(held, 0.004, b"blank")
    assert asked == [0.004]                             # 外したら次の目盛りから土台に求める
    assert data is image and not fresh                  # 取り込みの絵が来るまでは画像のまま(黒を挟まない)


def test_video_stream_feed_asks_the_capture_once_per_tick():
    """渡し役は目盛りごとに土台へ1枚を求め、本来の時刻からの遅れを添える。**どれを出すかは土台の
    間隔調整が決める**(behaviour_encode.md §2)。新しい絵が無ければ直前の1枚をもう一度書き、
    新しい絵を受け取ったら前の1枚はすぐ返す。"""
    R = _load("video_stream", "rawpipe")
    feed = R.Feed(size=(64, 32), pix="nv12", fps=60)
    released = []
    answers = [("new", _VsSlot(1, released)), ("repeat", None), ("new", _VsSlot(2, released))]
    seen = []

    def pull(late):
        seen.append(late)
        return answers.pop(0)

    feed.set_pull(pull, source="wgc")
    held = R._Held(feed)
    assert feed._next_picture(held, 0.001, b"blank") == (b"frame-1", True)
    assert feed._next_picture(held, 0.002, b"blank") == (b"frame-1", False)   # 繰り返し = 複製
    assert feed._next_picture(held, 0.0, b"blank") == (b"frame-2", True)
    assert released == [1] and seen == [0.001, 0.002, 0.0]
    assert feed.stats()["arrived"] == 2 and feed._held == 1


def test_video_stream_feed_keeps_the_last_frame_when_the_capture_goes():
    """取り込みの土台を外したら、借りていた1枚は**写し取ってから返し**、次の絵が来るまでそれを書く。
    黒い画面を挟まない(behaviour_encode.md §2)。"""
    R = _load("video_stream", "rawpipe")
    feed = R.Feed(size=(64, 32), pix="nv12", fps=60)
    released = []
    feed.set_pull(lambda late: ("new", _VsSlot(7, released)), source="wgc")
    held = R._Held(feed)
    feed._next_picture(held, 0.0, b"blank")
    feed._pull = None                                   # clear_pull が外した直後の書き手
    assert feed._next_picture(held, 0.0, b"blank") == (b"frame-7", False)
    assert released == [7] and feed._held == 0


def test_video_stream_feed_keeps_its_grid_when_it_falls_behind():
    """遅れても目盛りは置き直さない。置き直すと、書く時刻の並びが崩れる。
    取り返せないほど遅れたときだけ数え直す(behaviour_encode.md §2)。"""

    R = _load("video_stream", "rawpipe")
    feed = R.Feed(size=(64, 32), pix="nv12", fps=60)
    late = time.monotonic() - (1.0 / 60) * 12
    assert feed._advance(late) == late                  # 12枚ぶん遅れても目盛りのまま
    assert feed.stats()["behind"] == 0
    feed._advance(time.monotonic() - 5.0)               # 取り返せないほど遅れた
    assert feed.stats()["behind"] == 1


def test_video_stream_audio_clock_is_the_audio_feed():
    """音の時刻は書いた標本の数である。**時計は音の口(`PcmFeed`)だけが持つ。** 口は配信を始めてからの
    40ms ごとの目盛りで必ず1ブロックを書き、音源に無ければ無音を書く。遅れたら無音で取り返す
    (behaviour_audio.md §6)。音源と `Tap` は待たず、自分で無音を足さない。足すと音の時刻がずれ、
    符号化役が音を待って映像を読まなくなる(measurements.md §14)。"""

    A, R = _load("video_stream", "audio"), _load("video_stream", "rawpipe")
    feed = R.PcmFeed(A.block_bytes(), block_s=0.04)
    assert feed.due(100.0, 100.0) == 1                 # 始めた時点で1ブロック
    assert feed.due(100.0, 100.039) == 1
    assert feed.due(100.0, 100.04) == 2
    assert feed.due(100.0, 110.0) == 251               # 10秒で 250 + 1(遅れていれば続けて書いて取り返す)

    tap = A.Tap(lambda: None)
    started = time.monotonic()
    assert tap.read() == b"" and time.monotonic() - started < 0.05   # 音源が無くても待たない

    silence = A.Silence()
    try:
        time.sleep(0.15)                               # 取り込みが来ない間も、待ち行列に無音を足さない
        assert silence.read() == b""
        block = bytes(A.block_bytes())
        silence.emit(block)
        assert A.Tap(lambda: silence).read() == block  # 取り込んだ音はそのまま渡す
    finally:
        silence.close()


def test_video_stream_capture_rate_ceiling_is_one_and_a_half_times_the_faster_of_stream_and_preview():
    """取り込みの上限(MinUpdateInterval)は `max(配信fps, 60) x 1.5`。**最低ではなく最大である**
    (behaviour_capture.md §3)。30fps の配信でもプレビューは 60 で見える。"""
    W = _load("video_stream", "wgc")
    assert W.max_capture_fps(60) == 90 and W.max_capture_fps(30) == 90 and W.max_capture_fps(120) == 180


def test_video_stream_images_one_way_for_every_role_and_the_still():
    """待機画面・配信ミュートの画面・静止画は**同じ道**で配信サイズの NV12 にする。役割の画像は
    読めなくても一色の画面で必ず返し、静止画は読めなければ例外にする。同じ画像と大きさは1回だけ作る
    (behaviour_image.md §2)。"""
    C, I = _load("video_stream", "config"), _load("video_stream", "images")
    made = []

    def fake(exe, path, w, h):
        made.append(path)
        if "broken" in path:
            raise ValueError("cannot decode")
        return bytes((10, 20, 30, 255)) * (w * h)

    I.image_bgra = fake
    bank = I.Bank()
    cfg = C.validate({})
    # いまはどの役割も待機画面の1枚(同梱の画像)を指し、1回だけ作る
    images = {role: bank.role("ffmpeg", cfg, role, (64, 32)) for role in I.ROLES}
    assert len({id(i) for i in images.values()}) == 1 and made == [I.builtin_path()]
    assert len(images[I.STANDBY].nv12) == 64 * 32 * 3 // 2 and images[I.STANDBY].error == ""
    # 指した画像が壊れていたら同梱の画像、それも駄目なら一色。理由は残す
    broken = I.load_or_fall_back("ffmpeg", "broken.png", (64, 32))
    assert broken.path == I.builtin_path() and broken.error == "standby_image_failed"
    I.builtin_path = lambda: "broken-builtin.png"
    flat = I.load_or_fall_back("ffmpeg", "broken.png", (64, 32))
    assert flat.path == "" and flat.error == "standby_image_failed" and len(flat.nv12) == 64 * 32 * 3 // 2
    # 静止画は読めなければ例外(呼び手が「ファイルを開けません」を出す)
    with pytest.raises(ValueError):
        bank.still("ffmpeg", "broken.png", (64, 32))
    still = bank.still("ffmpeg", "a.png", (64, 32))
    assert bank.still("ffmpeg", "a.png", (64, 32)) is still           # 同じものは作り直さない
    bank.keep([still])
    assert bank.still("ffmpeg", "a.png", (64, 32)) is still and len(bank._images) == 1


def test_video_stream_encoder_takes_one_raw_input_without_a_filter():
    """符号化役は、渡し役が書く配信サイズの NV12 を1本受け取るだけである。filter は1つも通さず、
    色の指定は**入力側**に書く(出力側に書くと libswscale が挟まり CPU が 47倍になる)。"""
    C, P = _load("video_stream", "config"), _load("video_stream", "pipeline")
    cfg = C.validate({"output": {"url": "rtmp://h/live", "key": "k"}})
    plan = P.build_encoder(cfg, _vs_caps("h264_nvenc", "nvidia"), _vs_feed(), C.destination(cfg),
                           audio_pipe="APCM")
    args = plan["args"]
    assert "-filter_complex" not in args and "-vf" not in args
    first_input = args.index("-i")
    assert args[first_input + 1] == "FEED"
    assert args[args.index("-video_size") + 1] == "1920x1080"
    for tag in ("-color_range", "tv", "-colorspace", "bt709"):
        assert tag in args[:first_input]                                      # 色の指定は入力の前だけ
    assert "-color_range" not in args[first_input:]
    assert args[args.index("-pix_fmt") + 1] == "nv12" and "-pix_fmt" not in args[first_input:]
    assert ["-map", "0:v", "-map", "1:a"] == args[args.index("-map"):][:4]
    assert args[args.index("-c:v") + 1] == "h264_nvenc"
    assert args[-2:] == ["flv", "rtmp://h/live/k"]                            # 送り先はこの1つだけ
    assert "udp://" not in " ".join(args) and "dump_extra" not in " ".join(args)
    # **音も名前付きパイプで受け取る。** 標準入力はカーネルのバッファ(64KB)を小さくできず、
    # 音だけが溜まって映像より遅れる(behaviour_audio.md §6)
    assert args[args.index("APCM") - 1] == "-i" and "pipe:0" not in args
    # 音は 48kHz・ステレオ・32bit フロートで固定。入力にも出力にもその形で書く
    assert args[args.index("f32le") - 1] == "-f" and args.index("f32le") < args.index("APCM")
    assert args[args.index("-ar") + 1] == "48000" and args[args.index("-ac") + 1] == "2"
    assert not plan["error"]
    shown = P.command_text("ffmpeg", args, C.destination(cfg), C.safe_destination(cfg))
    assert "rtmp://h/live/k" not in shown


def test_video_stream_audio_follows_the_source():
    """配信に載せる音は配信元ごとに決まる(behaviour_audio.md §2)。全画面・カメラはカスタムだけで、
    はじめは何も入れない(無音)。ウィンドウはアプリの音 / カスタムで既定はアプリの音。
    動画・Web はアプリの音、待機中は無音に決まっている。カスタムの中身は共通の1つ。"""
    C = _load("video_stream", "config")
    cfg = C.validate({})
    assert "audio" not in cfg["screen"] and "audio" not in cfg["camera"] and cfg["window"]["audio"] == "app"
    for src in ("standby", "screen", "camera"):
        assert C.audio_kind(dict(cfg, source=src)) == "none"
    assert C.source_audio(dict(cfg, source="screen")) == C.source_audio(dict(cfg, source="camera")) == "custom"
    assert C.audio_kind(dict(cfg, source="window")) == "app_window"
    assert C.audio_kind(dict(cfg, source="web")) == "app_web"
    assert C.audio_kind(C.validate({"source": "file", "file": {"path": "a.mp4"}})) == "app_file"
    assert C.audio_kind(C.validate({"source": "file", "file": {"path": "a.png"}})) == "file"
    # ウィンドウに無音は無い。古い設定の無音は既定のアプリの音へ戻す。全画面・カメラの古い選択は読み捨てる
    assert C.validate({"window": {"audio": "none"}})["window"]["audio"] == "app"
    assert "audio" not in C.validate({"screen": {"audio": "none"}, "camera": {"audio": "custom"}})["screen"]
    # カスタム: はじめはどちらも入れない。入れたものだけ取り込み、両方なら2つ
    pc = C.validate({"source": "camera", "audio": {"pc": True}})
    assert C.audio_kind(pc) == "custom" and C.custom_parts(pc) == [("loopback", "")]
    both = C.validate({"source": "window", "window": {"audio": "custom"},
                       "audio": {"pc": True, "input": True, "input_device": "Mixer In"}})
    assert C.custom_parts(both) == [("loopback", ""), ("input", "Mixer In")]
    empty = C.validate({"source": "window", "window": {"audio": "custom"}})
    assert C.audio_kind(empty) == "none" and C.source_audio(empty) == "custom"
    # 古い設定の音源は読み捨てる
    assert "source" not in C.validate({"audio": {"source": "dshow", "device": "x"}})["audio"]


def test_video_stream_audio_mix_adds_both_and_does_not_wait_forever():
    """PC の音と入力の音は1ブロックずつ揃えて足す。片方が来なければ、溜まりすぎる前に来ているほうだけで出す。"""
    np = pytest.importorskip("numpy")
    A = _load("video_stream", "audio")

    class Part:
        error, device_name = "", ""

        def close(self):
            pass

    mix = A.Mix([])
    mix._parts, mix._pending = [Part(), Part()], [bytearray(), bytearray()]
    frames = A.block_frames() * 2
    block = lambda v: np.full(frames, v, "<f4").tobytes()
    mix._take(0, block(0.25))
    assert mix.read() == b""                                   # もう片方を待つ
    mix._take(1, block(0.5))
    assert np.allclose(np.frombuffer(mix.read(), "<f4"), 0.75)
    for _ in range(A.MIX_WAIT_BLOCKS):                          # 片方だけが溜まり続ける
        mix._take(0, block(0.25))
    assert np.allclose(np.frombuffer(mix.read(), "<f4"), 0.25)
    mix._parts[1].error = "device_failed"                       # 取り込めなくなったほうは待たない
    mix._take(0, block(0.25))
    assert mix.error == "device_failed" and mix.read() != b""
    mix.close()


def test_video_stream_audio_offset_delays_the_other_input():
    """音のずれの手直しは、**遅らせたい側の入力**に `-itsoffset` を付ける。音へ負の値を渡すと
    先頭の時刻が負になり、配信先が受け取れない(behaviour_audio.md §7)。"""
    C, P = _load("video_stream", "config"), _load("video_stream", "pipeline")
    late = C.validate({"audio": {"offset_ms": 120}})
    args = P.build_encoder(late, _vs_caps("libx264"), _vs_feed(), "x", audio_pipe="APCM")["args"]
    assert args[args.index("-itsoffset") + 1] == "0.120"
    assert args.index("-itsoffset") > args.index("FEED")            # 遅らせるのは音のほう
    early = C.validate({"audio": {"offset_ms": -120}})
    args = P.build_encoder(early, _vs_caps("libx264"), _vs_feed(), "x", audio_pipe="APCM")["args"]
    assert args[args.index("-itsoffset") + 1] == "0.120"
    assert args.index("-itsoffset") < args.index("FEED")            # 早めたいときは映像を遅らせる
    none = C.validate({})
    assert "-itsoffset" not in P.build_encoder(none, _vs_caps("libx264"), _vs_feed(), "x",
                                               audio_pipe="APCM")["args"]


def test_video_stream_encoder_queue_stays_small_and_errors_are_reported():
    """入力の待ち行列を大きくすると、詰まったときにその枚数ぶんの遅れがそのまま乗る。"""
    C, P = _load("video_stream", "config"), _load("video_stream", "pipeline")
    cfg = C.validate({"video": {"fps": 60, "codec": "hevc"}, "output": {"url": "rtmp://h/live"}})
    args = P.build_encoder(cfg, _vs_caps("libx265"), _vs_feed(1280, 720), C.destination(cfg))["args"]
    assert args[args.index("-framerate") + 1] == "60"
    assert int(args[args.index("-thread_queue_size") + 1]) <= 8
    # 自分で渡す音も同じ。ffmpeg の読み先行が大きいと、溜まったぶんだけ音が遅れる
    sound = C.validate({"output": {"url": "rtmp://h/live"}})
    a_args = P.build_encoder(sound, _vs_caps("libx264"), _vs_feed(), C.destination(sound),
                             audio_pipe="APCM")["args"]
    assert all(int(a_args[i + 1]) <= 8 for i, v in enumerate(a_args) if v == "-thread_queue_size")
    assert "rtmp_video_codec" in P.build_encoder(cfg, _vs_caps("libx265"), _vs_feed(),
                                                 C.destination(cfg))["notes"]
    assert P.build_encoder(cfg, _vs_caps(""), _vs_feed(), "x")["error"] == "encoder_missing"
    assert P.build_encoder(cfg, _vs_caps(), _vs_feed(), "")["error"] == "destination_missing"
    assert P.build_encoder(cfg, _vs_caps(), {"size": (16, 16)}, "x")["error"] == "capture_failed"


def test_video_stream_keyframe_interval_presets_and_custom():
    """キーフレーム間隔は 低遅延 0.5秒 / 標準 1秒 / 高画質 2秒 とカスタム(behaviour_encode.md §4)。"""
    C, P = _load("video_stream", "config"), _load("video_stream", "pipeline")
    assert C.validate({})["video"]["keyframe_mode"] == "quality"
    gops = {m: P.keyframe_gop(C.validate({"video": {"fps": 60, "keyframe_mode": m}}))
            for m in ("low_latency", "standard", "quality")}
    assert gops == {"low_latency": 30, "standard": 60, "quality": 120}
    # 3つのどれかのときは、カスタムの値が残っていても使わない
    preset = C.validate({"video": {"fps": 30, "keyframe_mode": "standard",
                                   "keyframe_unit": "frames", "keyframe_frames": 45}})
    assert P.keyframe_gop(preset) == 30
    # 選択肢を持たない古い設定: 秒で3つのどれかちょうどならそれ、ほかはカスタム(間隔を変えない)
    assert C.validate({"video": {"keyframe_unit": "seconds", "keyframe_s": 1.0}})["video"]["keyframe_mode"] == "standard"
    assert C.validate({"video": {"keyframe_unit": "seconds", "keyframe_s": 3.0}})["video"]["keyframe_mode"] == "custom"
    seconds = C.validate({"video": {"fps": 30, "keyframe_mode": "custom", "keyframe_unit": "seconds", "keyframe_s": 2.5}})
    frames = C.validate({"video": {"fps": 30, "keyframe_unit": "frames", "keyframe_frames": 45}})
    assert frames["video"]["keyframe_mode"] == "custom"
    assert P.keyframe_gop(seconds) == 75 and P.keyframe_gop(frames) == 45
    args = P.build_encoder(frames, _vs_caps(), _vs_feed(), "out.mp4")["args"]
    assert args[args.index("-g") + 1] == "45" and args[args.index("-keyint_min") + 1] == "45"


def test_video_stream_amf_forces_idr_every_gop_and_maps_vbr():
    """H.264 の AMF は lowlatency だと `-g` を無視するので、GOP ごとに IDR を強制する。
    AMF に `vbr` という値は無いので `vbr_peak` へ置き換える(behaviour_encode.md §4)。"""
    C, P = _load("video_stream", "config"), _load("video_stream", "pipeline")
    cfg = C.validate({"video": {"fps": 30, "keyframe_unit": "frames", "keyframe_frames": 45}})
    args = P.build_encoder(cfg, _vs_caps("h264_amf", "amd"), _vs_feed(), "x")["args"]
    assert args[args.index("-usage") + 1] == "lowlatency" and args[args.index("-g") + 1] == "45"
    assert args[args.index("-forced_idr") + 1] == "1"
    assert args[args.index("-force_key_frames") + 1] == "expr:gte(n,n_forced*45)"
    assert args[args.index("-rc") + 1] == "cbr"
    vbr = C.merge(cfg, {"video": {"rate_control": "vbr"}})
    args = P.build_encoder(vbr, _vs_caps("h264_amf", "amd"), _vs_feed(), "x")["args"]
    assert args[args.index("-rc") + 1] == "vbr_peak"
    # 他の符号化器には IDR の強制を足さない
    assert "-force_key_frames" not in P.build_encoder(cfg, _vs_caps(), _vs_feed(), "x")["args"]


def test_video_stream_file_mode_and_folder():
    """再生方法は5つで既定はリピート。`loop` だけの古い設定は読み替える。フォルダが空ならファイルのフォルダ
    (behaviour_source.md §2.1・§2.3)。"""
    C = _load("video_stream", "config")
    assert C.validate({})["file"]["mode"] == "repeat"
    assert C.validate({"file": {"loop": False}})["file"]["mode"] == "once"
    assert C.validate({"file": {"loop": True}})["file"]["mode"] == "repeat"
    assert C.validate({"file": {"mode": "SHUFFLE", "loop": False}})["file"]["mode"] == "shuffle"
    assert C.validate({"file": {"mode": "bogus"}})["file"]["mode"] == "repeat"
    cfg = C.validate({"file": {"path": r"C:\videos\a.mp4"}})
    assert cfg["file"]["folder"] == r"C:\videos"
    assert C.validate({"file": {"path": r"C:\videos\a.mp4", "folder": r"D:\other"}})["file"]["folder"] == r"D:\other"


def test_video_stream_folder_list(tmp_path):
    """フォルダの直下の動画だけを、数字を数として名前順に並べる。静止画とサブフォルダは並べない(§2.2)。"""
    L = _load("video_stream", "playlist")
    for name in ("10.mp4", "2.MKV", "b.gif", "a.png", "note.txt"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "c.mp4").write_bytes(b"x")
    found = L.list_folder(str(tmp_path))
    assert [Path(p).name for p in found["files"]] == ["2.MKV", "10.mp4", "b.gif"]
    assert not found["more"] and not found["error"]
    assert L.list_folder(str(tmp_path / "nope"))["error"] == "folder_missing"
    assert L.list_folder("") == {"files": [], "more": False, "error": ""}


def test_video_stream_next_file():
    """順に・ランダム・シャッフルの次の決め方(behaviour_source.md §2.3)。"""
    import random
    L = _load("video_stream", "playlist")
    files = [r"C:\v\1.mp4", r"C:\v\2.mp4", r"C:\v\3.mp4"]
    p = L.Picker(random.Random(1))
    assert p.next_file("order", r"C:\v", files, files[0]) == files[1]
    assert p.next_file("order", r"C:\v", files, files[2]) == files[0]        # 最後の次は先頭
    assert p.next_file("order", r"C:\v", files, r"D:\x.mp4") == files[0]     # 一覧に無ければ先頭
    assert p.next_file("once", r"C:\v", files, files[0]) == ""
    assert p.next_file("order", r"C:\v", [], files[0]) == ""
    assert p.next_file("random", r"C:\v", files, files[0]) in files
    # シャッフル: 1周の中で重ならず、並べ直した境目でも同じものを続けない
    current, played = files[0], []
    for _ in range(30):
        current = p.next_file("shuffle", r"C:\v", files, current)
        played.append(current)
    for i in range(0, 30, 3):
        assert sorted(played[i:i + 3]) == sorted(files)
    assert all(a != b for a, b in zip(played, played[1:], strict=False))
    # 手で選んだものは、この周の残りから外す
    p.reset()
    first = p.next_file("shuffle", r"C:\v", files, "")
    rest = [f for f in files if f != first]
    p.forget(rest[0])
    assert p.next_file("shuffle", r"C:\v", files, rest[0]) == rest[1]
    assert p.next_file("shuffle", r"C:\v", [files[0]], files[0]) == files[0]  # 1つだけなら同じもの


def test_video_stream_still_picture_is_one_image():
    """静止画は待機画面と同じ道で**1回だけ**配信サイズの NV12 にし、渡し役に置く
    (behaviour_image.md §4)。GIF は動画として mpv に描かせる。流す長さ・実時間読みの設定は持たない。"""
    C, I, R = _load("video_stream", "config"), _load("video_stream", "images"), _load("video_stream", "rawpipe")
    assert C.is_still("a.PNG") and not C.is_still("a.gif") and not C.is_still("a.mp4")
    cfg = C.validate({"source": "file", "file": {"path": "a.gif", "realtime": False, "still_seconds": 5}})
    assert C.uses_mpv(cfg) and set(cfg["file"]) == {"path", "folder", "mode", "audio_device"}
    assert not C.uses_mpv(C.validate({"source": "file", "file": {"path": "a.png"}}))

    I.image_bgra = lambda exe, path, w, h: bytes((10, 20, 30, 255)) * (w * h)
    still = I.Bank().still("ffmpeg", "a.png", (64, 32))
    feed = R.Feed(size=(64, 32), pix="nv12", fps=30)
    assert feed.set_image(still.nv12) and len(still.nv12) == feed.frame_bytes


def test_video_stream_mpv_window_is_the_video_size_up_to_one_screen():
    """mpv の窓は動画の表示サイズちょうどにし、縮めるのは取り込みのシェーダに任せる。配信サイズか画面1枚より
    大きいときだけ、縦横比を保って収める(behaviour_source.md §1.1)。"""
    M = _load("video_stream", "mpvplay")
    assert M.window_size(640, 360, (3840, 2160)) == (640, 360)
    assert M.window_size(3840, 2160, (3840, 2160)) == (3840, 2160)
    assert M.window_size(7680, 4320, (3840, 2160)) == (3840, 2160)
    assert M.window_size(1080, 1920, (1920, 1080)) == (606, 1080)         # 縦長は高さで収める。幅は偶数
    assert M.window_size(641, 361) == (640, 360)                          # 上限が分からなければそのまま(偶数へ)
    # 配信サイズを超える動画は、配信サイズと画面の小さいほうへ収める(大きく描いてもシェーダが捨てるだけ)
    assert M.window_size(3840, 2160, (1920, 1080), (7680, 4320)) == (1920, 1080)
    assert M.window_size(1280, 720, (1920, 1080), (7680, 4320)) == (1280, 720)     # 小さいものは拡げない
    assert M.window_size(2160, 3840, (1920, 1080), (7680, 4320)) == (606, 1080)


def test_video_stream_mute_mark_sits_below_the_centre():
    """ミュートの印は**1枚の絵**で、文字は下寄りに置く(behaviour_preview.md §1.5)。

    待機画面の絵には中央に文字が入っているので、中央へ置くと重なって両方とも読めなくなる。"""
    np = pytest.importorskip("numpy")
    PL = _load("video_stream", "player")
    w, h = 160, 90
    mark = np.frombuffer(PL.mute_overlay(w, h, "MUTE"), dtype=np.uint8).reshape(h, w, 4)

    dim = round(PL.MUTE_DIM * 255)
    assert mark[2, 2, 3] == dim and tuple(mark[2, 2, :3]) == (0, 0, 0)     # 文字の無い所は暗幕だけ
    assert mark[..., 3].min() == dim                                       # 全面にかかる(穴は開かない)

    # 文字のある行は、暗幕より濃くなる(文字は不透明に寄る)
    rows = np.where(mark[..., 3].max(axis=1) > dim + 40)[0]
    assert len(rows) > 0
    assert 0.55 < rows.mean() / h < 0.9                                    # 下寄り。中央には無い
    assert mark[h // 2, :, 3].max() <= dim + 40

    # 色は**アルファを先に掛けた**値である(表示役の状態表示レイヤーがそう読む)。
    # 暗幕だけの所は色0・アルファ dim なので、掛ける前に戻すと黒のまま
    assert mark[..., :3].max() <= PL.MUTE_TEXT


def test_video_stream_player_sends_an_image_once():
    """画像(待機画面・静止画)は**変わったときに1回だけ**表示役へ渡す。窓は作り直さない
    (behaviour_preview.md §1.1)。DLL が上限で受け取らなかったとき・デバイスを作り直したときは渡し直す。"""
    PL = _load("video_stream", "player")
    sent, answers = [], []

    class FakeLib:
        resets = 0
        gpu = 0

        def vsp_get_stats(self, ctx, ref):
            ref._obj.device_resets = self.resets
            ref._obj.gpu_frames = self.gpu

        def vsp_submit_nv12(self, ctx, addr, w, h, stride):
            sent.append((w, h))
            return answers.pop(0) if answers else PL.OK

    fake = FakeLib()
    PL.lib = lambda: fake
    player = PL.Player()
    player._ctx = object()                      # 窓は作らない(start() を呼ばない)
    image = bytes(64 * 32 * 3 // 2)
    player.set_image(image, (64, 32))
    player.set_image(image, (64, 32))
    assert sent == [(64, 32)]                   # 同じ画像は渡し直さない
    other = bytes(64 * 32 * 3 // 2)
    answers.append(PL.DROPPED)
    player.set_image(other, (64, 32))           # 1秒 60枚の上限で受け取られなかった
    player.set_image(other, (64, 32))           # 次に呼ばれたときに渡し直す
    player.set_image(other, (64, 32))
    assert len(sent) == 3
    fake.resets = 1                             # デバイスを作り直した(描いていた絵は消えている)
    player.set_image(other, (64, 32))
    assert len(sent) == 4
    fake.gpu = 3                                # 渡したあとに取り込みの絵が届いた(後から来たほうが描かれる)
    player.set_image(other, (64, 32))
    player.set_image(other, (64, 32))
    assert len(sent) == 5                       # 1回だけ渡し直す
    player.set_image(b"short", (64, 32))        # 大きさの合わない1枚は渡さない(はみ出して落ちる)
    player.set_image(None, (64, 32))            # 取り込みの土台からは共有テクスチャで届く
    assert len(sent) == 5


def test_video_stream_preview_dll_takes_nv12_and_a_fixed_status_layer():
    """表示役の DLL は配信サイズの NV12 を受け取り、1920x1080 の状態表示を重ねる
    (behaviour_preview.md §1.1・§1.4)。DLL か GPU を使えない環境では飛ばす。"""
    np = pytest.importorskip("numpy")
    PL = _load("video_stream", "player")
    try:
        lib = PL.lib()
    except OSError:
        pytest.skip("vs_preview.dll が無い")
    err = __import__("ctypes").create_string_buffer(256)
    ctx = lib.vsp_create(err, len(err))
    if not ctx:
        pytest.skip("窓を作れない: " + err.value.decode("utf-8", "replace"))
    try:
        w, h = 320, 180
        frame = np.full(w * h * 3 // 2, 128, dtype=np.uint8)
        frame[: w * h] = 16                                                    # limited range の黒
        lib.vsp_attach(ctx, 0)                                                 # 親が無ければ何もしない
        # 最初の1枚でデバイスを作る(時間がかかる)。1秒 60枚の制限は、遅れたあとも1間隔ぶん空ける
        assert lib.vsp_submit_nv12(ctx, frame.ctypes.data, w, h, w) == PL.OK
        __import__("time").sleep(0.05)
        assert lib.vsp_submit_nv12(ctx, frame.ctypes.data, w, h, w) == PL.OK
        # すぐ次を渡すと捨てる(behaviour_preview.md §1.1)
        assert lib.vsp_submit_nv12(ctx, frame.ctypes.data, w, h, w) == PL.DROPPED
        assert lib.vsp_submit_nv12(ctx, frame.ctypes.data, 321, h, 321) == PL.ERROR   # 奇数の幅は受けない
        mark = np.frombuffer(PL.mute_overlay(PL.OVERLAY_W, PL.OVERLAY_H, "MUTE"), dtype=np.uint8)
        lib.vsp_set_overlay(ctx, mark.ctypes.data, PL.OVERLAY_W * 4)
        stats = PL._Stats()
        lib.vsp_get_stats(ctx, __import__("ctypes").byref(stats))
        if lib.vsp_error(ctx, None, 0) == PL.ERR_GPU_FAILED:
            pytest.skip("Direct3D 11 のデバイスを作れない")
        assert stats.cpu_frames == 2 and stats.drop_limit == 1
        assert stats.overlay_on == 1 and stats.gpu_frames == 0
        assert lib.vsp_gpu_sink(ctx)                                           # 画面系へ渡す知らせ口
        lib.vsp_clear_overlay(ctx)
        lib.vsp_get_stats(ctx, __import__("ctypes").byref(stats))
        assert stats.overlay_on == 0
    finally:
        lib.vsp_destroy(ctx)


def test_video_stream_embedder_places_frame_from_core_geometry():
    """本体が知らせる webview の左上に、ページが知らせる枠の位置を足す(behaviour_preview.md §2)。"""
    PL = _load("video_stream", "player")
    e = PL.Embedder()
    assert not e.ready()

    assert e.set_window(4321, (100, 50), (800, 600)) is True
    assert e.set_window(4321, (100, 50), (800, 600)) is False                   # 変わらなければ送り直さない
    assert e.ready()

    # ページの座標は CSS ピクセル。dpr(表示スケールのズームを含む)を掛けて実ピクセルにする
    report = {"dpr": 2.0, "rect": {"left": 10, "top": 20, "width": 320, "height": 180},
              "clip": {"left": 0, "top": 0, "right": 400, "bottom": 500}}
    rect, clip = e.geometry(report)
    assert rect == (120, 90, 760, 450)
    assert clip == (100, 50, 900, 650)                                          # webview の外へは出さない

    # ポップアウトで別の窓へ移ると、本体が新しいハンドルを送ってくる
    assert e.set_window(9876, (0, 40), (800, 600)) is True
    assert e.parent == 9876
