"""配信の出力ファイルの中で、音と絵のずれを測る(measurements.md §12.3)。

    <video_stream の venv の python> bench_av_offset.py [秒] [mpv の音の出力先]

音の出力先は mpv の `--audio-device` の値(`mpv --audio-device=help` で一覧)。
聞こえない出力先を選ぶと、測る間スピーカーから鳴らない。既定は既定の出力先。

毎秒の頭 100ms だけ白くして 1kHz を鳴らす動画を mpv で再生し、main と同じ部品
(WGC → 間隔調整 → 渡し役 / アプリ音声 → 音の口 → FFmpeg)で mp4 に書き出して、
ファイルの中で「白くなった時刻」と「鳴り始めた時刻」を比べる。+ は絵が遅れている。

途中の時刻も控えて、ずれを次の4つに分ける(出力 = 元の差 + 絵の道 − 音の道 + 起点)。
  元の差   mpv が絵を出した vsync(WGC の時刻)− 音をプロセスループバックで取り込んだ時刻
  絵の道   その絵を書いた目盛り − WGC の時刻
  音の道   その音を書いた位置(音の口の時計)− 取り込んだ時刻
  起点     音の口の時計の始まり − 渡し役の最初の目盛り
"""
import ctypes, json, os, subprocess, sys, tempfile, threading, time
from pathlib import Path
import numpy as np

PLUGIN = Path(__file__).resolve().parents[2] / "plugins" / "video_stream"
sys.path.insert(0, str(PLUGIN))
import appaudio, audio, config as C, mpvplay, pipeline, rawpipe, wgc  # noqa: E402

BIN = Path(os.environ["LOCALAPPDATA"]) / "YuinaVrcTools" / "cache" / "video_stream" / "bin"
FFMPEG = next(BIN.glob("ffmpeg-*/bin/ffmpeg.exe"))
FFPROBE = FFMPEG.with_name("ffprobe.exe")
MPV = BIN / "mpv.exe"
HERE = Path(tempfile.gettempdir()) / "bench_av_offset"
HERE.mkdir(exist_ok=True)
VIDEO = HERE / "flash60.mp4"
OUT = HERE / "out.mp4"
FPS = 60
SIZE = (1920, 1080)
secs = float(sys.argv[1]) if len(sys.argv) > 1 else 20
device = sys.argv[2] if len(sys.argv) > 2 else "auto"

if not VIDEO.exists():
    subprocess.run([str(FFMPEG), "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", r"color=c=black:s=1280x720:r=60,drawbox=c=white:t=fill:enable='lt(mod(t\,1)\,0.1)'",
                    "-f", "lavfi", "-i", r"sine=frequency=1000:sample_rate=48000,volume=volume=0:enable='gte(mod(t\,1)\,0.1)'",
                    "-t", "300", "-c:v", "libx264", "-g", "60", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                    str(VIDEO)], check=True)


def record():
    wgc.set_dpi_aware()
    player = mpvplay.Mpv(str(MPV), ["--hwdec=auto-safe", "--loop-file=inf", "--volume=100",
                                    "--audio-device=" + device], limit=SIZE)
    assert player.start(str(VIDEO)), player.error
    feed = rawpipe.Feed(size=SIZE, pix=pipeline.FEED_PIX, fps=FPS, kind="feed")
    cap = wgc.Capture(player.hwnd, [wgc.StreamSpec(SIZE[0], SIZE[1], wgc.FMT_NV12)], target_kind=wgc.TARGET_WINDOW,
                      crop_client_area=False, cursor=False, fps=FPS)
    cap.start()
    feed.set_pull(cap.read_tick, source="wgc")
    src = audio.App(lambda: appaudio.pid_of_window(player.hwnd), "mpv", muted=False)
    time.sleep(2.0)
    cfg = C.validate({"audio": {"source": "app"}})
    cfg["video"].update(width=SIZE[0], height=SIZE[1], fps=FPS)
    src.flush()
    pcm = rawpipe.PcmFeed(audio.block_bytes(), block_s=audio.BLOCK_MS / 1000.0)
    apipe = pcm.serve(audio.Tap(lambda: src).read)
    vpipe = feed.serve()
    args = [str(FFMPEG), "-hide_banner", "-loglevel", "warning", "-nostats",
            *pipeline.video_input(cfg, {"pipe": vpipe, "size": SIZE}), *pipeline.audio_input(cfg, apipe),
            "-map", "0:v", "-map", "1:a", "-c:v", "h264_nvenc", "-preset", "p4", "-b:v", "8M",
            "-c:a", "aac", "-b:a", "160k", "-t", str(secs), "-y", str(OUT)]
    d0 = src.dropped
    stop = threading.Event()
    def watch():
        t0 = time.monotonic()
        while not stop.wait(1.0):
            print("  %4.1fs 捨てた %d 無音で埋めた %d" % (time.monotonic() - t0, src.dropped - d0, pcm.filled), flush=True)
    threading.Thread(target=watch, daemon=True).start()
    enc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    stop.set()
    p = cap.stats().pace
    print("pace: delay %.1fms lat %.1f..%.1fms sent %d rep %d skip %d / pcm written %d filled %d / src %s %s" % (
        p.get("delay_us", 0) / 1000, p.get("lat_min_us", 0) / 1000, p.get("lat_max_us", 0) / 1000,
        p.get("sent", 0), p.get("repeats", 0), p.get("skipped", 0), pcm.written, pcm.filled, src.error, src.dropped))
    feed.end_writers(); pcm.close(); feed.close(); cap.close(); player.close(); src.close()
    print("ffmpeg", enc.returncode, enc.stderr[-300:])


def analyse(path):
    info = json.loads(subprocess.run([str(FFPROBE), "-v", "error", "-show_streams", "-of", "json", str(path)],
                                     capture_output=True, text=True).stdout)
    start = {s["codec_type"]: float(s.get("start_time", 0)) for s in info["streams"]}
    w, h = 64, 36
    raw = subprocess.run([str(FFMPEG), "-v", "error", "-i", str(path), "-map", "0:v", "-vf", "scale=%d:%d" % (w, h),
                          "-f", "rawvideo", "-pix_fmt", "gray", "-fps_mode", "passthrough", "-"],
                         capture_output=True).stdout
    luma = np.frombuffer(raw, np.uint8).reshape(-1, w * h).mean(axis=1)
    pts = json.loads(subprocess.run([str(FFPROBE), "-v", "error", "-select_streams", "v", "-show_entries",
                                     "frame=pts_time", "-of", "json", str(path)], capture_output=True, text=True).stdout)
    vt = np.array([float(f["pts_time"]) for f in pts["frames"]])[:len(luma)]
    bright = luma > 128
    v_on = [vt[i] for i in range(1, len(bright)) if bright[i] and not bright[i - 1]]
    pcm = np.frombuffer(subprocess.run([str(FFMPEG), "-v", "error", "-i", str(path), "-map", "0:a", "-ac", "1",
                                        "-ar", "48000", "-f", "f32le", "-"], capture_output=True).stdout, np.float32)
    env = np.abs(pcm)
    blk = 48                                                    # 1ms
    env = env[:len(env) // blk * blk].reshape(-1, blk).max(axis=1)
    loud = env > max(0.05, env.max() * 0.3)
    a_on = [start.get("audio", 0) + i / 1000.0 for i in range(1, len(loud)) if loud[i] and not loud[i - 1:i].any()
            and not loud[max(0, i - 300):i].any()]
    d = []
    for v in v_on:
        near = [a for a in a_on if abs(a - v) < 0.5]
        if near:
            a = min(near, key=lambda x: abs(x - v))
            d.append((v - a) * 1000)
    print("start", start, "flashes", len(v_on), "beeps", len(a_on), "pairs", len(d))
    if d:
        d = np.array(d)
        print("絵 − 音 (ms): 中央 %.1f  最小 %.1f  最大 %.1f  %s" % (np.median(d), d.min(), d.max(),
              " ".join("%.0f" % x for x in d)))

# ---- 途中の時刻を控える(本物の部品に差し込む) ----
qpf = ctypes.c_int64(); ctypes.windll.kernel32.QueryPerformanceFrequency(ctypes.byref(qpf)); QPF = qpf.value
T = {"grid": [], "pcm_start": None, "a_cap": [], "a_out": [], "v": [], "pcm_n": 0}

orig_np = rawpipe.Feed._next_picture
def next_picture(self, held, late, blank):
    T["grid"].append(time.monotonic() - late)
    return orig_np(self, held, late, blank)
rawpipe.Feed._next_picture = next_picture

orig_due = rawpipe.PcmFeed.due
def due(self, start, now):
    if T["pcm_start"] is None:
        T["pcm_start"] = start
    return orig_due(self, start, now)
rawpipe.PcmFeed.due = due

def onset(x, state):
    """クリック無しで鳴り始めた標本の位置(無ければ None)。state は直前の静けさの長さ(標本)。"""
    m = np.abs(x.reshape(-1, 2)[:, 0])
    loud = np.nonzero(m > 0.05)[0]
    if len(loud) == 0:
        state[0] += len(m); return None
    i = loud[0]
    hit = i if state[0] + i > 14400 else None
    last = loud[-1]; state[0] = len(m) - 1 - last
    return hit

cap_state = [0]
orig_ob = audio.App._on_block
def on_block(self, raw, frames):
    now = time.monotonic()
    x = np.frombuffer(raw, np.float32)
    i = onset(x, cap_state)
    if i is not None:
        T["a_cap"].append(now - (len(x) // 2 - i) / 48000.0)
    return orig_ob(self, raw, frames)
audio.App._on_block = on_block

out_state = [0]
orig_read = audio.Tap.read
def tap_read(self):
    data = orig_read(self)
    if data:
        i = onset(np.frombuffer(data, np.float32), out_state)
        if i is not None:
            T["a_out"].append(T["pcm_n"] * 0.04 + i / 48000.0)
    else:
        out_state[0] += 1920
    return data
audio.Tap.read = tap_read

# 口が書いたブロック数を知る(Tap.read は書く直前に呼ばれる)
orig_pw = rawpipe.PcmFeed._write
def pcm_write(self, handle, read_fn):
    def rf():
        T["pcm_n"] = self.written
        return read_fn()
    return orig_pw(self, handle, rf)
rawpipe.PcmFeed._write = pcm_write

# 絵: 選ばれた絵の明るさ
orig_rt = wgc.Capture.read_tick
vstate = {"bright": False}
def read_tick(self, late_s):
    kind, f = orig_rt(self, late_s)
    if kind == "new" and f is not None:
        y = f.stride * (f.height // 2) + f.width // 2
        b = np.frombuffer(ctypes.string_at(f.ptr + y, 32), np.uint8).mean() > 128
        if b and not vstate["bright"]:
            T["v"].append((len(T["grid"]) - 1, f.ts / QPF))
        vstate["bright"] = b
    return kind, f
wgc.Capture.read_tick = read_tick


if __name__ == "__main__":
    record()
    g0, p0 = T["grid"][0], T["pcm_start"]
    print("起点: 音の口 − 映像の最初の目盛り = %.1fms" % ((p0 - g0) * 1000))
    rows = []
    for idx, vts in T["v"]:
        vg = T["grid"][idx]
        if vg - g0 < 1.0:
            continue                                   # 始めの1秒は、取り込んでおいた音が混ざる
        ac = min(T["a_cap"], key=lambda a: abs(a - vts))
        ao = min(T["a_out"], key=lambda a: abs(a - (vg - g0)))
        rows.append(((vts - ac) * 1000, (vg - vts) * 1000, (p0 + ao - ac) * 1000, ((vg - g0) - ao) * 1000))
    r = np.array(rows)
    print("        元の差(絵−音)  絵の道   音の道   出力(絵−音)")
    for x in r:
        print("  %8.1f %8.1f %8.1f %8.1f" % tuple(x))
    print("中央 %8.1f %8.1f %8.1f %8.1f" % tuple(np.median(r, axis=0)))
    analyse(OUT)
