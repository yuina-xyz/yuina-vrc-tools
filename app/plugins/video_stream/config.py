"""設定の既定値と検証(doc_v2/standard_plugins/video_stream/config.md §1)。

標準ライブラリだけで動かす(テストが実装を直接読み込む)。
値の丸めはここだけで行い、画面から来た値も、設定ファイルから読んだ値も同じ経路を通す。
"""

from __future__ import annotations

import copy
import os
import secrets
import string

SOURCES = ("standby", "screen", "window", "camera", "file", "web")
SCREEN_SOURCES = ("screen", "window", "web")         # 画面そのものを取り込むもの(behaviour_capture.md §2)
STILL_SUFFIXES = (".png", ".jpg", ".jpeg", ".bmp", ".webp")   # GIF は動画として mpv に描かせる
KEYFRAME_UNITS = ("seconds", "frames")               # キーフレーム間隔の指し方(カスタムのとき)
# キーフレーム間隔の3つの選択肢と、その秒数。`custom` のときだけ単位と値を使う(behaviour_encode.md §4)
KEYFRAME_PRESETS = {"low_latency": 0.5, "standard": 1.0, "quality": 2.0}
KEYFRAME_MODES = (*KEYFRAME_PRESETS, "custom")
VIDEO_CODECS = ("h264", "hevc", "av1", "vp9")
AUDIO_CODEC = "aac"                                  # **音声形式は AAC で固定する**(behaviour_audio.md §1)。設定にしない
ENCODER_KINDS = ("auto", "software", "nvidia", "intel", "amd")
RATE_CONTROLS = ("cbr", "vbr", "quality")
QUALITIES = ("speed", "balanced", "quality")
# 配信元ごとに選べる音(behaviour_audio.md §2)。先頭が既定。ここに無い配信元は選べない
# (全画面・カメラはカスタム、動画・Web はアプリの音、待機中は無音に決まっている)
SOURCE_AUDIO = {"window": ("app", "custom")}
OUTPUT_KINDS = ("rtmp", "file")
DECODE_HW = ("auto", "gpu", "cpu")
# 動画ファイルの再生方法(behaviour_source.md §2.3)。後ろの3つはフォルダの一覧から次を選ぶ
FILE_MODES = ("once", "repeat", "order", "random", "shuffle")
FOLDER_MODES = ("order", "random", "shuffle")
FAVOURITES_MAX = 50                                  # お気に入りの上限(behaviour_web.md §7)
# **ブラウザの枠はこの4種類だけ。** 配信サイズと揃えて使うものなので、細かい大きさは持たない
WEB_SIZES = ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160))
# 配信用ブラウザの作り方。**既定は Edge を借りる道**(behaviour_web.md §1)
WEB_ENGINES = ("edge", "webview2")

# **音声は 48kHz・ステレオ・32bit フロートで固定する**(behaviour_audio.md §1)。設定にしない。
SAMPLE_RATE = 48000
CHANNELS = 2
PCM_FORMAT = "f32le"                                 # 内部で受け渡す PCM。ffmpeg の入力・出力の指定でもある
PCM_SAMPLE_BYTES = 4

# **配信サイズはこの5種類だけ。** 名前は画面の表示に使う(i18n の `size.<key>`)
SIZE_PRESETS = (("4k", 3840, 2160), ("wqhd", 2560, 1440), ("fullhd", 1920, 1080),
                ("hd", 1280, 720), ("sd", 854, 480))
DEFAULT_SIZE = (1920, 1080)
FPS_CHOICES = (120, 60, 30)                          # 配信のフレームレート。画面に出す順(超高速 / 高速 / 画質重視)
AUDIO_BITRATES = (128, 160, 192)                     # 標準 / 高音質 / 最高音質

DEFAULTS = {
    "schema_version": 1,
    "source": "standby",                                 # 誤爆を防ぐため、いつも待機中から始める
    "screen": {"monitor": 0},
    # audio = 配信に載せる音(SOURCE_AUDIO)・audio_device = 音の出力先(空は既定)
    "window": {"title": "", "hwnd": 0, "audio": "app", "audio_device": ""},
    "camera": {"name": "", "size": "1280x720", "fps": 30, "input_format": "auto"},
    # folder = 一覧に並べるフォルダ・mode = 再生方法(FILE_MODES)・audio_device = mpv の音の出力先
    "file": {"path": "", "folder": "", "mode": "repeat", "audio_device": ""},
    "standby": {"path": ""},                             # 空なら同梱の待機画像
    "web": {
        "engine": "edge", "home_url": "https://vrchat.com/", "width": 1920, "height": 1080,
        "gpu": True, "video_decode": True, "keep_cookies": True,
        "zoom": 1.0, "audio_device": "",
        # お気に入り。ブラウザのツールバーの「登録」と「一覧」で使う(behaviour_web.md §7)
        "favourites": [{"title": "VRChat", "url": "https://vrchat.com/"}],
    },
    "video": {
        "width": 1920, "height": 1080, "fps": 60,
        "codec": "h264", "encoder": "auto", "quality": "balanced",
        "bitrate_kbps": 6000, "rate_control": "cbr",
        "keyframe_mode": "quality",
        "keyframe_unit": "seconds", "keyframe_s": 2.0, "keyframe_frames": 60,   # カスタムのときの値
    },
    "audio": {
        # 「カスタム」の中身。全画面・ウィンドウ・カメラで共通の1つ。両方入れたら足し合わせる
        # (behaviour_audio.md §2.1)。デバイスは名前で持ち、空は既定のデバイス。はじめはどちらも入れない(無音)
        "pc": False, "pc_device": "", "input": False, "input_device": "",
        "bitrate_kbps": 160,
        "offset_ms": 0,                                  # 音のずれの手直し(+で音を遅らせる)
    },
    "output": {
        "kind": "rtmp", "url": "rtmp://127.0.0.1/live", "key": "", "file_path": "",
        "reconnect": True, "reconnect_max": 5,
    },
    "capture": {"decode_hw": "auto", "cursor": True},
    "extra_args": "",
    "log_lines": 12,
    # 配信に使うプロファイル(behaviour_profile.md)。`video` / `output` / `audio.bitrate_kbps` は
    # 選んだプロファイルの写しで、設定ファイルには書かない(`stored()`)
    "profiles": [],
    "profile": "",
}

# プロファイルだけが持つ値。設定の `video` / `output` / `audio.bitrate_kbps` はここから写す
PROFILE_KEYS = ("video", "output")
PROFILES_MAX = 50
PROFILE_NAME_MAX = 64
PLAY_URLS = 2                                        # 再生用URLの数(カスタムだけ2つ使う)
STREAM_KEY_LENGTH = 10                               # TopazChat のストリームキーの初期値の長さ
CHANNEL_ID_MAX = 64
# 配信先のプリセット。`url` を持つものは配信アドレスを固定し、`play` を持つものは再生用URLを作る
# (`{}` に TopazChat はストリームキー、YouTube はチャンネルIDが入る・behaviour_profile.md §2)
DESTINATION_PRESETS = {
    "youtube": {"url": "rtmp://a.rtmp.youtube.com/live2", "play": "https://www.youtube.com/channel/{}/live"},
    "topaz": {"url": "rtmp://topaz.chat/live", "play": "rtsp://topaz.chat/live/{}", "max_video_kbps": 2000,
              "video_kbps": 1000},                   # 選んだときに入れる動画ビットレート
    "custom": {},
}
DEFAULT_PRESET = "youtube"
# YouTube の推奨の動画ビットレート(kbps)。配信サイズの高さ -> (60fps 以上, 30fps)。YouTube ヘルプの値
YOUTUBE_BITRATES = {2160: (35000, 30000), 1440: (24000, 15000), 1080: (12000, 10000),
                    720: (6000, 4000), 480: (4000, 4000)}


def _one_of(value, allowed: tuple, default: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else default


def _num(value, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return default


def _int(value, lo: int, hi: int, default: int) -> int:
    return int(_num(value, lo, hi, default))


def _bool(value, default: bool) -> bool:
    return bool(value) if isinstance(value, bool) else default


def _text(value, default: str = "", limit: int = 2048) -> str:
    return str(value).strip()[:limit] if isinstance(value, str) else default


def _nearest(value, choices: tuple, default):
    """決まった値のどれかへ寄せる。**いちばん近いものを選ぶ。** 数として読めなければ既定値。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return min(choices, key=lambda choice: abs(choice - number))


def nearest_size(width, height) -> tuple:
    """配信サイズは `SIZE_PRESETS` の5種類だけ。知らない大きさは画素数がいちばん近いものへ寄せる。"""
    try:
        want = float(width) * float(height)
    except (TypeError, ValueError):
        return DEFAULT_SIZE
    return min(((w, h) for _key, w, h in SIZE_PRESETS), key=lambda s: abs(s[0] * s[1] - want))


def keyframe_mode(value, video: dict) -> str:
    """キーフレーム間隔の選択肢。**持っていない古い設定は、秒で3つのどれかちょうどならそれに、
    ほかはカスタムにする**(前の間隔を変えないため)。"""
    if value in KEYFRAME_MODES:
        return value
    if video["keyframe_unit"] == "seconds":
        for mode, seconds in KEYFRAME_PRESETS.items():
            if abs(video["keyframe_s"] - seconds) < 1e-6:
                return mode
    return "custom"


def size_text(width: int, height: int) -> str:
    return "{}x{}".format(int(width), int(height))


def parse_size(text, default: tuple = (1280, 720)) -> tuple:
    try:
        w, h = str(text).lower().split("x", 1)
        return max(16, min(7680, int(w))), max(16, min(4320, int(h)))
    except (AttributeError, TypeError, ValueError):
        return default


def nearest_web_size(width, height) -> tuple:
    """ブラウザの枠は `WEB_SIZES` の4種類だけ。知らない大きさは画素数がいちばん近いものへ寄せる。"""
    try:
        want = float(width) * float(height)
    except (TypeError, ValueError):
        return DEFAULT_SIZE
    return min(WEB_SIZES, key=lambda size: abs(size[0] * size[1] - want))


def favourites(items) -> list:
    """お気に入りの並びを整える(behaviour_web.md §7)。

    **同じアドレスは1件しか持たない。** 題名が空のときはアドレスをそのまま題名にする。
    """
    out, seen = [], set()
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict):
            continue
        url = _text(item.get("url"), limit=2048)
        if not url or url.lower() in seen:
            continue
        seen.add(url.lower())
        out.append({"title": _text(item.get("title"), limit=200) or url, "url": url})
        if len(out) >= FAVOURITES_MAX:
            break
    return out


def validate(data) -> dict:
    """既定値に、受け取った値のうち妥当なものだけを重ねる。未知のキーは捨てる。"""
    cfg = copy.deepcopy(DEFAULTS)
    if not isinstance(data, dict):
        return cfg

    def get(name):
        return data[name] if isinstance(data.get(name), dict) else {}

    cfg["source"] = _one_of(data.get("source"), SOURCES, DEFAULTS["source"])

    d = get("screen")
    cfg["screen"]["monitor"] = _int(d.get("monitor"), 0, 15, 0)

    d = get("window")
    cfg["window"]["title"] = _text(d.get("title"), limit=256)
    cfg["window"]["hwnd"] = _int(d.get("hwnd"), 0, 2 ** 63 - 1, 0)
    cfg["window"]["audio"] = _source_audio("window", d.get("audio"))
    cfg["window"]["audio_device"] = _text(d.get("audio_device"), limit=256)

    d = get("camera")
    cfg["camera"]["name"] = _text(d.get("name"), limit=256)
    cfg["camera"]["size"] = size_text(*parse_size(d.get("size"), (1280, 720)))
    cfg["camera"]["fps"] = _int(d.get("fps"), 1, 240, 30)
    cfg["camera"]["input_format"] = _one_of(d.get("input_format"), ("auto", "mjpeg", "yuyv422", "nv12"), "auto")

    d = get("file")
    cfg["file"]["path"] = _text(d.get("path"), limit=1024)
    # フォルダが空なら、ファイルのフォルダにする(behaviour_source.md §2.1)
    cfg["file"]["folder"] = _text(d.get("folder"), limit=1024) or file_folder(cfg["file"]["path"])
    # `loop` だけを持つ古い設定は、繰り返さないなら「1回」にする
    cfg["file"]["mode"] = _one_of(d.get("mode"), FILE_MODES, "once" if d.get("loop") is False else "repeat")
    cfg["file"]["audio_device"] = _text(d.get("audio_device"), limit=256)

    d = get("standby")
    cfg["standby"]["path"] = _text(d.get("path"), limit=1024)

    d = get("web")
    w = cfg["web"]
    w["engine"] = _one_of(d.get("engine"), WEB_ENGINES, DEFAULTS["web"]["engine"])
    w["home_url"] = _text(d.get("home_url"), DEFAULTS["web"]["home_url"])
    w["width"], w["height"] = nearest_web_size(d.get("width"), d.get("height"))
    w["gpu"] = _bool(d.get("gpu"), True)
    w["video_decode"] = _bool(d.get("video_decode"), True)
    w["keep_cookies"] = _bool(d.get("keep_cookies"), True)
    w["zoom"] = _num(d.get("zoom"), 0.25, 5.0, 1.0)
    w["audio_device"] = _text(d.get("audio_device"), limit=256)
    w["favourites"] = favourites(d.get("favourites"))

    cfg["video"] = _video(get("video"))

    d = get("audio")
    a = cfg["audio"]
    a["pc"] = _bool(d.get("pc"), False)
    a["pc_device"] = _text(d.get("pc_device"), limit=256)
    a["input"] = _bool(d.get("input"), False)
    a["input_device"] = _text(d.get("input_device"), limit=256)
    a["bitrate_kbps"] = _audio_bitrate(d.get("bitrate_kbps"))
    a["offset_ms"] = _int(d.get("offset_ms"), -500, 500, 0)

    cfg["output"] = _output(get("output"))

    d = get("capture")
    cfg["capture"]["decode_hw"] = _one_of(d.get("decode_hw"), DECODE_HW, "auto")
    cfg["capture"]["cursor"] = _bool(d.get("cursor"), True)

    cfg["extra_args"] = _text(data.get("extra_args"), limit=1024)
    cfg["log_lines"] = _int(data.get("log_lines"), 1, 200, 12)

    cfg["profiles"] = _profiles(data.get("profiles"))
    ids = [p["id"] for p in cfg["profiles"]]
    chosen = _text(data.get("profile"), limit=64)
    cfg["profile"] = chosen if chosen in ids else (ids[0] if ids else "")
    return _apply_profile(cfg)


def _video(d: dict) -> dict:
    v = copy.deepcopy(DEFAULTS["video"])
    v["width"], v["height"] = nearest_size(d.get("width", DEFAULT_SIZE[0]),
                                           d.get("height", DEFAULT_SIZE[1]))
    v["fps"] = _nearest(d.get("fps"), FPS_CHOICES, DEFAULTS["video"]["fps"])
    v["codec"] = _one_of(d.get("codec"), VIDEO_CODECS, DEFAULTS["video"]["codec"])
    v["encoder"] = _one_of(d.get("encoder"), ENCODER_KINDS, "auto")
    v["quality"] = _one_of(d.get("quality"), QUALITIES, "balanced")
    v["bitrate_kbps"] = _int(d.get("bitrate_kbps"), 100, 80000, 6000)
    v["rate_control"] = _one_of(d.get("rate_control"), RATE_CONTROLS, "cbr")
    v["keyframe_unit"] = _one_of(d.get("keyframe_unit"), KEYFRAME_UNITS, "seconds")
    v["keyframe_s"] = _num(d.get("keyframe_s"), 0.5, 10.0, 2.0)
    v["keyframe_frames"] = _int(d.get("keyframe_frames"), 1, 1200, 60)
    v["keyframe_mode"] = keyframe_mode(d.get("keyframe_mode"), v)
    return v


def _source_audio(source: str, value) -> str:
    choices = SOURCE_AUDIO[source]
    return _one_of(value, choices, choices[0])


def _audio_bitrate(value) -> int:
    return _nearest(value, AUDIO_BITRATES, DEFAULTS["audio"]["bitrate_kbps"])


def _output(d: dict) -> dict:
    return {"kind": _one_of(d.get("kind"), OUTPUT_KINDS, "rtmp"),
            "url": _text(d.get("url"), DEFAULTS["output"]["url"]),
            "key": _text(d.get("key"), limit=512),
            "file_path": _text(d.get("file_path"), limit=1024),
            "reconnect": _bool(d.get("reconnect"), True),
            "reconnect_max": _int(d.get("reconnect_max"), 0, 100, 5)}


# ---- プロファイル(behaviour_profile.md) ----
def random_key() -> str:
    """TopazChat のストリームキーの初期値。英数字 10文字。"""
    chars = string.ascii_letters + string.digits
    return "".join(secrets.choice(chars) for _ in range(STREAM_KEY_LENGTH))


def youtube_bitrate(video: dict) -> int:
    """配信サイズとフレームレートに合う YouTube の推奨の動画ビットレート。120fps は 60fps の値を使う。"""
    high, low = YOUTUBE_BITRATES.get(video["height"], YOUTUBE_BITRATES[1080])
    return high if video["fps"] >= 60 else low


def _channel_id(value) -> str:
    """YouTube のチャンネルID。チャンネルのURLを貼られたときは `/channel/` の後ろだけを取る。"""
    text = _text(value, limit=2048)
    if "/channel/" in text:
        text = text.split("/channel/", 1)[1]
    text = text.split("/", 1)[0].split("?", 1)[0]
    return "".join(c for c in text if c.isascii() and (c.isalnum() or c in "-_"))[:CHANNEL_ID_MAX]


def new_profile_id(used) -> str:
    while True:
        pid = "p" + secrets.token_hex(4)
        if pid not in used:
            return pid


def profile(data, pid: str = "", name: str = "") -> dict:
    """プロファイル1つを整える。**プリセットが決めている値は、受け取った値によらずプリセットに合わせる。**

    - YouTube / TopazChat は出し先を RTMP にし、配信アドレスを固定する。
    - TopazChat はストリームキーが空なら作り、再生用URLをキーから作る。動画ビットレートは上限で抑える。
    - YouTube は再生用URLをチャンネルIDから作る。チャンネルIDが空なら再生用URLも空にする。
    - 再生用URLはいつも2つ持ち、カスタム以外では2つ目を空にする。チャンネルIDは YouTube のときだけ持つ。
    """
    d = data if isinstance(data, dict) else {}
    preset = _one_of(d.get("preset"), tuple(DESTINATION_PRESETS), DEFAULT_PRESET)
    rule = DESTINATION_PRESETS[preset]
    out = _output(d["output"] if isinstance(d.get("output"), dict) else {})
    urls = d.get("play_urls") if isinstance(d.get("play_urls"), list) else []
    urls = ([_text(u, limit=2048) for u in urls[:PLAY_URLS]] + [""] * PLAY_URLS)[:PLAY_URLS]
    video = _video(d["video"] if isinstance(d.get("video"), dict) else {})
    channel = _channel_id(d.get("channel_id")) if preset == "youtube" else ""
    if "url" in rule:
        out["kind"], out["url"] = "rtmp", rule["url"]
    if preset == "topaz":
        out["key"] = out["key"] or random_key()
        urls[0] = rule["play"].format(out["key"])
    if preset == "youtube":
        urls[0] = rule["play"].format(channel) if channel else ""
    if preset != "custom":
        urls[1] = ""
    if "max_video_kbps" in rule:
        video["bitrate_kbps"] = min(video["bitrate_kbps"], rule["max_video_kbps"])
    return {"id": _text(d.get("id"), limit=64) or pid,
            "name": _text(d.get("name"), limit=PROFILE_NAME_MAX) or name,
            "preset": preset, "output": out, "channel_id": channel, "play_urls": urls, "video": video,
            "audio_bitrate_kbps": _audio_bitrate(d.get("audio_bitrate_kbps"))}


def _profiles(items) -> list:
    out, used = [], set()
    for index, item in enumerate(items if isinstance(items, list) else []):
        if not isinstance(item, dict):
            continue
        p = profile(item, name="Profile {}".format(index + 1))
        if not p["id"] or p["id"] in used:
            p["id"] = new_profile_id(used)
        used.add(p["id"])
        out.append(p)
        if len(out) >= PROFILES_MAX:
            break
    return out


def selected_profile(cfg: dict):
    return next((p for p in cfg["profiles"] if p["id"] == cfg["profile"]), None)


def _apply_profile(cfg: dict) -> dict:
    """選んだプロファイルの値を `video` / `output` / `audio.bitrate_kbps` へ写す。
    配信・プレビューはどれもこの3つだけを読む。プロファイルが無いときは受け取った値のまま。"""
    chosen = selected_profile(cfg)
    if chosen is not None:
        cfg["video"] = copy.deepcopy(chosen["video"])
        cfg["output"] = copy.deepcopy(chosen["output"])
        cfg["audio"]["bitrate_kbps"] = chosen["audio_bitrate_kbps"]
    return cfg


def stored(cfg: dict) -> dict:
    """設定ファイルに書く形。プロファイルの写し(`video` / `output` / `audio.bitrate_kbps`)は書かない。"""
    out = copy.deepcopy(cfg)
    for key in PROFILE_KEYS:
        out.pop(key, None)
    if isinstance(out.get("audio"), dict):
        out["audio"].pop("bitrate_kbps", None)
    return out


def load(data) -> dict:
    """設定ファイルから読む。**プロファイルの外に残った `video` / `output` / `audio.bitrate_kbps` は捨てる**
    (プロファイルを使う前の設定ファイルもこれで読み、値は引き継がない)。"""
    return validate(stored(data) if isinstance(data, dict) else {})


def _rebuild(cfg: dict) -> dict:
    """プロファイルを変えたあとの設定。写しを捨ててから整えるので、プロファイルが無くなれば既定値に戻る。"""
    return validate(stored(cfg))


def draft_profile(name: str = "") -> dict:
    """新規作成するプロファイル(ID は空。`save_profile()` で足す)。プリセットは YouTube、動画ビットレートはその推奨値。"""
    made = profile({}, "", _text(name, limit=PROFILE_NAME_MAX) or "Profile")
    made["video"]["bitrate_kbps"] = youtube_bitrate(made["video"])
    return made


def edit_profile(item, patch) -> dict:
    """プロファイルに、画面から届いた差分を重ねて整える(保存は `save_profile()`)。
    重ねるのは2階層までで、並びは丸ごと置き換える。

    **プリセットを変えたときは、配信先の入力(配信アドレス・ストリームキー・書き出すファイル・
    チャンネルID・再生用URL)を空にしてから差分を重ねる。** 前の配信先の値を残さないためで、
    固定の配信アドレスと TopazChat の新しいキー・再生用URLは `profile()` が入れ直す。

    **動画ビットレートは、YouTube へ変えたとき・YouTube のまま配信サイズかフレームレートを変えたときは
    YouTube の推奨値に、TopazChat へ変えたときは TopazChat の初期値にする**(同じ差分でビットレートも
    届いたときは、プリセットを変えたときを除いてそちらを使う)。"""
    item = profile(item)
    if not isinstance(patch, dict):
        return item
    before_preset, before_video = item["preset"], dict(item["video"])
    preset_changed = "preset" in patch and patch["preset"] != before_preset
    if preset_changed:                              # 先に空にするので、同じ差分で届いた入力は残る
        item["output"].update(url="", key="", file_path="")
        item["channel_id"], item["play_urls"] = "", [""] * PLAY_URLS
    for key, value in patch.items():
        if key == "id":
            continue
        if isinstance(value, dict) and isinstance(item.get(key), dict):
            item[key].update(value)
        else:
            item[key] = value
    item = profile(item)
    after = item["video"]
    if item["preset"] == "youtube":
        resized = any(after[k] != before_video[k] for k in ("width", "height", "fps"))
        typed = isinstance(patch.get("video"), dict) and "bitrate_kbps" in patch["video"]
        if preset_changed or (resized and not typed):
            after["bitrate_kbps"] = youtube_bitrate(after)
    elif preset_changed and "video_kbps" in DESTINATION_PRESETS[item["preset"]]:
        after["bitrate_kbps"] = DESTINATION_PRESETS[item["preset"]]["video_kbps"]
    return item


def save_profile(cfg: dict, data, after: str = "") -> tuple:
    """プロファイルを保存する。(設定, ID)。上限に達していれば ID は空。

    - ID が今あるものなら、その場で置き換える。
    - ID が空・知らないものなら新しい ID で足す。`after` の ID があればそのすぐ後ろ(複製)、無ければ末尾。
      **選ぶのは、それが最初の1つのときだけである**(選び直すと配信が止まるため)。"""
    made = profile(data)
    items = copy.deepcopy(cfg["profiles"])
    index = next((i for i, p in enumerate(items) if p["id"] == made["id"]), -1)
    if index >= 0:
        items[index] = made
        return _rebuild(dict(cfg, profiles=items)), made["id"]
    if len(items) >= PROFILES_MAX:
        return cfg, ""
    made["id"] = new_profile_id({p["id"] for p in items})
    made["name"] = made["name"] or "Profile {}".format(len(items) + 1)
    at = next((i + 1 for i, p in enumerate(items) if p["id"] == after), len(items))
    items.insert(at, made)
    chosen = cfg["profile"] if cfg["profiles"] else made["id"]
    return _rebuild(dict(cfg, profiles=items, profile=chosen)), made["id"]


def update_profile(cfg: dict, pid: str, patch) -> dict:
    """画面から届いた差分を1つのプロファイルに重ねて保存する(`edit_profile()` で整える)。"""
    item = next((p for p in cfg["profiles"] if p["id"] == pid), None)
    if item is None:
        return cfg
    return save_profile(cfg, edit_profile(item, patch))[0]


def duplicate_profile(cfg: dict, pid: str, name: str = "") -> tuple:
    """すぐ後ろに複製を足す。ストリームキーも写す。選んでいるものは変えない。(設定, 複製の ID)。"""
    item = next((p for p in cfg["profiles"] if p["id"] == pid), None)
    if item is None:
        return cfg, ""
    copied = dict(copy.deepcopy(item), id="", name=_text(name, limit=PROFILE_NAME_MAX) or item["name"])
    return save_profile(cfg, copied, after=pid)


def move_profile(cfg: dict, pid: str, delta: int) -> dict:
    """並びの中で1つ上(-1)か下(+1)へ動かす。端では動かさない。選んでいるものは変えない。"""
    items = copy.deepcopy(cfg["profiles"])
    index = next((i for i, p in enumerate(items) if p["id"] == pid), -1)
    to = index + (1 if delta > 0 else -1)
    if index < 0 or not 0 <= to < len(items):
        return cfg
    items[index], items[to] = items[to], items[index]
    return _rebuild(dict(cfg, profiles=items))


def delete_profile(cfg: dict, pid: str) -> dict:
    """消したのが選んでいたものなら、残りの先頭を選ぶ(`validate()`)。"""
    return _rebuild(dict(cfg, profiles=[p for p in cfg["profiles"] if p["id"] != pid]))


def select_profile(cfg: dict, pid: str) -> dict:
    return _rebuild(dict(cfg, profile=pid))


def merge(cfg: dict, patch) -> dict:
    """画面から届いた差分を重ねて検証し直す(1階層のネストまで)。"""
    if not isinstance(patch, dict):
        return validate(cfg)
    merged = copy.deepcopy(cfg)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(value)
        else:
            merged[key] = value
    return validate(merged)


def source_audio(cfg: dict) -> str:
    """いまの配信元で選んでいる音(`none` / `app` / `custom`・behaviour_audio.md §2)。
    選べない配信元では決まったもの(全画面・カメラはカスタム、動画・Web はアプリの音、待機中は無音)を返す。"""
    src = cfg["source"]
    if src in SOURCE_AUDIO:
        return cfg[src]["audio"]
    if src in ("screen", "camera"):
        return "custom"
    return "app" if src in ("file", "web") else "none"


def custom_parts(cfg: dict) -> list:
    """「カスタム」で取り込むもの [(種類, デバイス名), …]。種類は `loopback`(PC の音)/ `input`(入力の音)。"""
    a = cfg["audio"]
    return ([("loopback", a["pc_device"])] if a["pc"] else []) + ([("input", a["input_device"])] if a["input"] else [])


def audio_kind(cfg: dict) -> str:
    """いまの設定で実際に取り込むもの(behaviour_audio.md §2 がこの表の定義元)。

    | 返す値 | 取り込むもの |
    |---|---|
    | `none` | 無音 |
    | `custom` | PC の音・入力の音(`custom_parts()`)。何も入れていなければ `none` |
    | `app_window` / `app_web` / `app_file` | ウィンドウのアプリ・配信用ブラウザ・mpv の音 |
    | `file` | 静止画。音が無い |
    """
    src, want = cfg["source"], source_audio(cfg)
    if src == "file":
        return "file" if is_still(cfg["file"]["path"]) else "app_file"
    if want == "app":
        return "app_web" if src == "web" else "app_window"
    if want == "custom" and custom_parts(cfg):
        return "custom"
    return "none"


def selected_target(cfg: dict):
    """いまの配信元の中で選んでいる対象。変わったら配信ミュートを入れる(behaviour.md §3)。
    待機中と Web 画面には選ぶ対象が無い。"""
    src = cfg["source"]
    if src == "screen":
        return cfg["screen"]["monitor"]
    if src == "window":
        return (cfg["window"]["hwnd"], cfg["window"]["title"])
    if src == "camera":
        return cfg["camera"]["name"]
    if src == "file":
        return cfg["file"]["path"]
    return None


def is_still(path: str) -> bool:
    return str(path).lower().endswith(STILL_SUFFIXES)


def file_folder(path: str) -> str:
    """ファイルのフォルダ。空なら空。"""
    return os.path.dirname(str(path)) if path else ""


def uses_mpv(cfg: dict) -> bool:
    """mpv に描かせて取り込む配信元か。カメラと、静止画でない動画ファイル(behaviour_source.md)。"""
    src = cfg["source"]
    return src == "camera" or (src == "file" and bool(cfg["file"]["path"]) and not is_still(cfg["file"]["path"]))


def uses_capture(cfg: dict) -> bool:
    """取り込みの土台(WGC)を使うか。静止画と待機中のほかは全部(behaviour_capture.md §2)。"""
    return is_screen_source(cfg) or uses_mpv(cfg)


def is_screen_source(cfg: dict) -> bool:
    """画面・ウィンドウ・Web 画面か(取り込みの土台が受け持ち、縮小と色変換をシェーダで行う)。"""
    return cfg["source"] in SCREEN_SOURCES


def destination(cfg: dict) -> str:
    """配信先。RTMP はアドレスとキーを `/` で繋ぐ(配信サービスの案内と同じ組み立て)。"""
    out = cfg["output"]
    if out["kind"] == "file":
        return out["file_path"]
    url, key = out["url"].rstrip("/"), out["key"].strip("/")
    return url + "/" + key if key else url


def safe_destination(cfg: dict) -> str:
    """画面・ログに出す配信先。ストリームキーは伏せる。"""
    out = cfg["output"]
    if out["kind"] == "file":
        return out["file_path"]
    url, key = out["url"].rstrip("/"), out["key"].strip("/")
    return url + "/" + "*" * min(8, len(key)) if key else url
