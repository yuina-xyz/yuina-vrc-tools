"""ffmpeg の引数を組み立てる(doc_v2/standard_plugins/video_stream/behaviour_encode.md)。

**ffmpeg は符号化役の1つだけで、入力はどの配信元でも同じ**である。

    符号化役(配信している間だけ)
      ffmpeg -color_range tv -colorspace bt709 -f rawvideo -pix_fmt nv12 -s WxH -framerate N -i <パイプ>
             <音声の入力> -map 0:v -map 1:a <符号化> -f flv rtmp://…

配信サイズの NV12(BT.709 limited)を Python が**配信フレーム率ちょうど**で書き込むので、
filter は1つも通さない。**色の指定は必ず入力側に書く。** 出力側に書くと libswscale が挟まり、
ffmpeg の CPU が 35% から 1650% になる(measurements.md §5)。

画像(待機画面・配信ミュートの画面・静止画)を作るときの配信サイズへの合わせ方(`scale_chain`)もここに置く
(images.py・behaviour_image.md §1)。

標準ライブラリだけで動かす(テストが実装を直接読み込む)。外の状態を見ず、
渡された設定・能力・取り込み先だけから引数を決める。
"""

from __future__ import annotations

from config import CHANNELS, KEYFRAME_PRESETS, PCM_FORMAT, SAMPLE_RATE

PROGRESS_ARGS = ["-loglevel", "warning", "-nostats", "-progress", "pipe:2"]

# 画質の希望 -> 符号化器ごとの指定
X264_PRESET = {"speed": "ultrafast", "balanced": "veryfast", "quality": "medium"}
NVENC_PRESET = {"speed": "p1", "balanced": "p4", "quality": "p6"}
QSV_PRESET = {"speed": "veryfast", "balanced": "faster", "quality": "medium"}
AMF_QUALITY = {"speed": "speed", "balanced": "balanced", "quality": "quality"}
AMF_RC = {"cbr": "cbr", "vbr": "vbr_peak"}  # AMF に `vbr` という値は無く、渡すと起動に失敗する
SVTAV1_PRESET = {"speed": "11", "balanced": "8", "quality": "6"}
VP9_CPU_USED = {"speed": "8", "balanced": "6", "quality": "4"}
CRF = {"speed": "28", "balanced": "23", "quality": "20"}

FLV_CODECS = ("h264",)                 # 従来の RTMP(FLV)が受け取れる映像形式。ほかは Enhanced RTMP で送る
BUFSIZE_FACTOR = 2                      # レート制御のバッファ(ビットレートの倍)。設定には持たない

FEED_PIX = "nv12"                      # 渡し役 -> 符号化役。配信サイズの BT.709 limited。表示役へも同じもの
# 符号化役が読み溜める枚数。大きくすると、詰まったときにその枚数ぶんの遅れがそのまま乗る
VIDEO_QUEUE = 4
# **自分で渡す PCM の読み先行は小さくする。** ffmpeg の入力スレッドは読めるだけ先に読むので、
# 大きく取ると配信開始時に溜まった古い音を全部抱え込み、その分だけ音が遅れる(behaviour_audio.md §6)
PCM_QUEUE = 8


def _k(kbps) -> str:
    return "{}k".format(int(kbps))


def colour_input_args() -> list:
    """生の NV12 に付ける色の宣言。**入力側にだけ書く**(measurements.md §5)。"""
    return ["-color_range", "tv", "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]


def scale_chain(width: int, height: int) -> str:
    """画像を配信サイズへ合わせる filter(`images.py`)。**内側に収めて、余った所を
    黒で埋める**(behaviour_image.md §1)。縮め方はシェーダと同じ**面積平均**で固定する。
    色は RGB のまま受け取り、NV12 へは Python が変える(limited へ寄せてから RGB で読むと暗くなる)。"""
    return ("scale={w}:{h}:force_original_aspect_ratio=decrease:flags=area,"
            "pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black".format(w=width, h=height))


def offset_args(cfg: dict, stream: str) -> list:
    """音のずれの手直し(behaviour_audio.md §7)。

    **遅らせたい側の入力に `-itsoffset` を付ける。** 音を早めたいときに音へ負の値を渡すと、
    先頭の時刻が負になって配信先が受け取れないので、代わりに映像を遅らせる。"""
    ms = int(cfg["audio"].get("offset_ms", 0))
    if (ms > 0 and stream == "audio") or (ms < 0 and stream == "video"):
        return ["-itsoffset", "{:.3f}".format(abs(ms) / 1000.0)]
    return []


def video_input(cfg: dict, feed: dict) -> list:
    """符号化役の映像の入力。配信元によらず、配信サイズの生の NV12 を1本受け取るだけ。"""
    w, h = feed.get("size") or (cfg["video"]["width"], cfg["video"]["height"])
    return [*offset_args(cfg, "video"), *colour_input_args(),
            "-f", "rawvideo", "-pix_fmt", FEED_PIX, "-video_size", "{}x{}".format(int(w), int(h)),
            "-framerate", str(cfg["video"]["fps"]), "-thread_queue_size", str(VIDEO_QUEUE),
            "-i", feed.get("pipe", "")]


def audio_input(cfg: dict, pipe: str = "") -> list:
    """符号化役の音声の入力。

    **どの音でも(無音でも)名前付きパイプの 32bit フロート(48kHz・ステレオ)である。** 配信元は
    配信中でも切り替えられ、配信元ごとに音が違うので、ffmpeg の入力の形は変えられない(behaviour_audio.md §1)。
    パイプが無いとき(映像のパイプを出せず配信が始まらないとき)だけ `anullsrc` を置く。
    **標準入力は使わない。** カーネルのバッファを小さくできず、音だけが溜まる(同 §6)。"""
    if pipe:
        return [*offset_args(cfg, "audio"), "-f", PCM_FORMAT, "-ar", str(SAMPLE_RATE),
                "-ac", str(CHANNELS), "-thread_queue_size", str(PCM_QUEUE), "-i", pipe]
    return ["-f", "lavfi", "-i",
            "anullsrc=channel_layout=stereo:sample_rate={}".format(SAMPLE_RATE)]


def keyframe_gop(cfg: dict) -> int:
    """キーフレームの間隔(GOP)。3つの選択肢とカスタムの秒はフレーム率を掛け、
    カスタムのフレーム数はその値。"""
    v = cfg["video"]
    mode = v.get("keyframe_mode", "custom")
    if mode in KEYFRAME_PRESETS:
        return max(1, int(round(v["fps"] * KEYFRAME_PRESETS[mode])))
    if v["keyframe_unit"] == "frames":
        return max(1, int(v["keyframe_frames"]))
    return max(1, int(round(v["fps"] * v["keyframe_s"])))


def video_encode(cfg: dict, caps: dict) -> tuple:
    """(符号化の引数, 注記)。画素形式は指定しない。NV12 を受け取れる符号化器はそのまま使い、
    受け取れないものだけ ffmpeg が変換を挟む。"""
    v = cfg["video"]
    name, kind = caps.get("video_encoder", ""), caps.get("video_kind", "")
    gop = keyframe_gop(cfg)
    rate, buf = v["bitrate_kbps"], v["bitrate_kbps"] * BUFSIZE_FACTOR
    args = ["-c:v", name]
    notes = []

    if kind == "nvidia":
        args += ["-preset", NVENC_PRESET[v["quality"]], "-tune", "ll", "-g", str(gop)]
        if v["rate_control"] == "quality":
            args += ["-rc", "vbr", "-cq", CRF[v["quality"]], "-b:v", "0", "-maxrate", _k(rate), "-bufsize", _k(buf)]
        else:
            args += ["-rc", v["rate_control"], "-b:v", _k(rate), "-maxrate", _k(rate), "-bufsize", _k(buf)]
    elif kind == "intel":
        args += ["-preset", QSV_PRESET[v["quality"]], "-g", str(gop), "-low_delay_brc", "1"]
        if v["rate_control"] == "quality":
            args += ["-global_quality", CRF[v["quality"]], "-maxrate", _k(rate)]
        else:
            args += ["-b:v", _k(rate), "-maxrate", _k(rate), "-bufsize", _k(buf)]
    elif kind == "amd":
        # **H.264 の AMF は lowlatency だと `-g` を無視し、キーフレームが先頭の1枚だけになる。**
        # 途中からつないだ受信側は映像を復号できない(音だけ届く)ので、GOP ごとに IDR を強制する
        # (measurements.md §11)
        args += ["-usage", "lowlatency", "-quality", AMF_QUALITY[v["quality"]], "-g", str(gop),
                 "-forced_idr", "1", "-force_key_frames", "expr:gte(n,n_forced*{})".format(gop)]
        if v["rate_control"] == "quality":
            args += ["-rc", "cqp", "-qp_i", CRF[v["quality"]], "-qp_p", CRF[v["quality"]]]
        else:
            args += ["-rc", AMF_RC[v["rate_control"]], "-b:v", _k(rate), "-maxrate", _k(rate), "-bufsize", _k(buf)]
    elif name == "libsvtav1":
        args += ["-preset", SVTAV1_PRESET[v["quality"]], "-g", str(gop)]
        args += (["-crf", CRF[v["quality"]]] if v["rate_control"] == "quality"
                 else ["-b:v", _k(rate), "-maxrate", _k(rate), "-bufsize", _k(buf)])
    elif name == "libvpx-vp9":
        args += ["-deadline", "realtime", "-cpu-used", VP9_CPU_USED[v["quality"]], "-g", str(gop)]
        args += (["-crf", CRF[v["quality"]], "-b:v", "0"] if v["rate_control"] == "quality"
                 else ["-b:v", _k(rate), "-maxrate", _k(rate), "-bufsize", _k(buf)])
    else:                                               # libx264 / libx265
        args += ["-preset", X264_PRESET[v["quality"]], "-g", str(gop), "-keyint_min", str(gop),
                 "-sc_threshold", "0"]
        if v["rate_control"] == "quality":
            args += ["-crf", CRF[v["quality"]], "-maxrate", _k(rate), "-bufsize", _k(buf)]
        else:
            args += ["-b:v", _k(rate), "-maxrate", _k(rate), "-bufsize", _k(buf)]
            if v["rate_control"] == "cbr":
                args += ["-minrate", _k(rate)]
                if name == "libx264":
                    args += ["-x264-params", "nal-hrd=cbr"]
    if not name:
        notes.append("encoder_missing")
    return args, notes


def audio_encode(cfg: dict, caps: dict) -> list:
    a = cfg["audio"]
    name = caps.get("audio_encoder", "aac")
    return ["-c:a", name, "-b:a", _k(a["bitrate_kbps"]), "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS)]


def output_args(cfg: dict, destination: str) -> tuple:
    """(出力の引数, 注記)。RTMP は FLV で包む。"""
    notes = []
    if cfg["output"]["kind"] == "file":
        return ["-y", destination], notes
    if cfg["video"]["codec"] not in FLV_CODECS:
        notes.append("rtmp_video_codec")
    return ["-f", "flv", destination], notes


def build_encoder(cfg: dict, caps: dict, feed: dict, destination: str, audio_pipe: str = "") -> dict:
    """符号化役の引数。配信サイズの NV12 と音声を受け取り、符号化して配信先へ送る。
    **配信している間だけ動かす。** filter は1つも通さない。"""
    in_args = video_input(cfg, feed)
    a_args = audio_input(cfg, audio_pipe)
    enc, notes = video_encode(cfg, caps)
    out, out_notes = output_args(cfg, destination)
    notes = notes + out_notes
    error = ""
    if not caps.get("video_encoder"):
        error = "encoder_missing"
    elif not destination:
        error = "destination_missing"
    elif not feed.get("pipe"):
        error = "capture_failed"

    args = ["-hide_banner", *PROGRESS_ARGS, *in_args, *a_args,
            "-map", "0:v", "-map", "1:a", *enc, *audio_encode(cfg, caps)]
    if cfg["extra_args"]:
        args += cfg["extra_args"].split()
    args += out
    return {"args": args, "notes": notes, "error": error,
            "reconnect": cfg["output"]["reconnect"], "reconnect_max": cfg["output"]["reconnect_max"]}


def command_text(exe: str, args: list, secret: str = "", mask: str = "") -> str:
    """画面に出す1行。ストリームキーを含む配信先は伏せたものに置き換える。"""
    shown = [mask if secret and part == secret else part for part in args]
    quoted = [('"' + p + '"' if " " in p or ";" in p else p) for p in [str(exe), *shown]]
    return " ".join(quoted)
