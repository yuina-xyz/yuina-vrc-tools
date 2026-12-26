"""音声の取り込み(doc_v2/standard_plugins/video_stream/behaviour_audio.md)。

**どの音源でも、48kHz・ステレオ・32bit フロート(`f32le`)の PCM を40msずつ実時間の速さで返す。**
符号化役の ffmpeg は名前付きパイプからそれを受け取るだけなので、音源を差し替えても
ffmpeg を入れ直さずに済む。取り込みはどれも float なので、途中で整数へ丸めない。

| 音源 | 取り込み役 |
|---|---|
| カスタム(PC の音か入力の音の1つ) | `Device`(WASAPI・`soundcard`) |
| カスタム(PC の音と入力の音の両方) | `Mix`(`Device` 2つを足し合わせる) |
| ウィンドウ・Web 画面のアプリの音 | `App`(プロセスループバック・`appaudio.py`) |
| 動画ファイルの音声 | `App`(mpv が鳴らす音をプロセスループバックで・behaviour_audio.md §4) |
| 無音 | `Silence`(理由つき) |

**音の時刻を刻むのは符号化役へ渡す口(`rawpipe.PcmFeed`)である。** 口は配信を始めてからの時計で40msごとに
1ブロックを求め、音源に無ければ無音を書く。音源は取り込んだ音を短い待ち行列に置くだけで、自分では無音を足さない。

**取り込みは専用スレッドの中だけで行う。** WASAPI は COM を使うので、開いたスレッドと
読むスレッドが違うと `CO_E_NOTINITIALIZED` で失敗する。

レベル(画面のレベルゲージ・ui.md §1.2)は、**ミュートに差し替える前の音**から測る。
ミュート中も音が来ていることが分かるようにするためである。
"""

from __future__ import annotations

import queue
import threading
import time

from config import CHANNELS, PCM_SAMPLE_BYTES, SAMPLE_RATE

BLOCK_MS = 40                                  # 1回に取り込む長さ。短いと遅延が減り、負荷が上がる
# **待ち行列の深さが、そのまま音の遅れになる。** 溢れたら古いものから捨てるが、
# 溜まったまま釣り合ってしまうと、いつも「行列の長さ」だけ古い音を渡し続けることになる。
# 120ms なら、詰まったあとでもその程度で戻る(behaviour_audio.md §6)
QUEUE_BLOCKS = 3
LEVEL_SLOTS = 10                               # レベルの升。1升 100ms で、1秒ぶんを画面へ渡す
LEVEL_MS = 100
LEVEL_STALE_S = 0.5                            # これだけ測れていなければ、レベルは無いものとして0を返す
COINIT_MULTITHREADED = 0x0
# 足し合わせるとき、片方がこれだけ溜まってももう片方が来なければ、来ているほうだけで出す。
# デバイスごとの時計のずれと、片方が止まったときの遅れをこの長さで抑える(behaviour_audio.md §2.1)
MIX_WAIT_BLOCKS = 2


def _import_soundcard():
    try:
        import soundcard
        return soundcard
    except Exception:  # noqa: BLE001  cffi の読み込み失敗も含めて拾う
        return None


# **soundcard は、この module を読み込んだ時点で1回だけ import する。**
# COM を初期化済みのスレッドで import すると、soundcard は COM の初期化が返す S_FALSE を
# エラーとして投げ、以後まったく使えなくなる。`comtypes`(appaudio.py / approute.py)を先に使った
# スレッドがこれに当たるので、COM を誰も初期化していない起動直後に済ませておく。
_SOUNDCARD = _import_soundcard()


def _module():
    return _SOUNDCARD


def _numpy():
    try:
        import numpy
        return numpy
    except Exception:  # noqa: BLE001
        return None


def available() -> bool:
    return _module() is not None


def devices() -> dict:
    """{"loopback": [名前...], "input": [名前...]}。取れなければ空の一覧。"""
    sc = _module()
    if sc is None:
        return {"loopback": [], "input": [], "error": "soundcard_missing"}
    out = {"loopback": [], "input": [], "error": ""}
    try:
        for mic in sc.all_microphones(include_loopback=True):
            out["loopback" if getattr(mic, "isloopback", False) else "input"].append(mic.name)
    except Exception as e:  # noqa: BLE001
        out["error"] = repr(e)[:200]
    return out


def default_loopback_name() -> str:
    sc = _module()
    if sc is None:
        return ""
    try:
        return sc.default_speaker().name
    except Exception:  # noqa: BLE001
        return ""


def outputs() -> list:
    """音の出し先にできるデバイスの一覧 [{"id":…, "name":…}]。アプリごとの振り分け(`approute.py`)で使う。
    ID は環境が変わっても同じなので、設定にはこちらを残す。"""
    sc = _module()
    if sc is None:
        return []
    found = []
    try:
        for speaker in sc.all_speakers():
            device_id = str(getattr(speaker, "id", "") or "")
            if device_id:
                found.append({"id": device_id, "name": speaker.name})
    except Exception:  # noqa: BLE001
        return found
    return found


def block_frames() -> int:
    """1ブロック(40ms)の標本の数。"""
    return max(64, int(SAMPLE_RATE * BLOCK_MS / 1000))


def block_bytes() -> int:
    """1ブロック(40ms)の `f32le` の大きさ。取り込み役の ffmpeg から受け取る単位でもある。"""
    return block_frames() * CHANNELS * PCM_SAMPLE_BYTES


class Source:
    """音源の土台。待ち行列・ミュート・レベル・途切れの埋め合わせをここで持つ。"""

    def __init__(self, muted: bool = False, error: str = "") -> None:
        self.sample_rate = SAMPLE_RATE
        self.channels = CHANNELS
        self.frames = block_frames()
        self.block_s = self.frames / float(SAMPLE_RATE)
        self.error = error
        self.detail = ""
        self.device_name = ""
        self.dropped = 0                           # 追いつかず捨てたブロック(動作状況に出す)
        self.muted = bool(muted)
        self.closed = False
        self.kind = ""
        self._silence = b"\x00" * block_bytes()        # 32bit フロートの 0.0 は全ビット 0
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_BLOCKS)
        self._spare = bytearray()                  # ブロックに満たない端数
        self._lock = threading.Lock()
        self._next_at = time.monotonic() + self.block_s
        self._np = _numpy()
        self._levels = [0.0] * LEVEL_SLOTS
        self._level_at = 0.0
        self._bucket_frames = max(1, int(SAMPLE_RATE * LEVEL_MS / 1000))
        self._bucket_left = self._bucket_frames
        self._bucket_peak = 0.0
        threading.Thread(target=self._pace, name="audio-pace", daemon=True).start()

    # ---- 外から ----
    def set_muted(self, muted: bool) -> None:
        self.muted = bool(muted)

    def levels(self) -> list:
        """直近1秒を10等分したピーク(0.0〜1.0)。画面はこれを100msずつ再生する
        (ui.md §1.2)。測れていなければ空の一覧を返す。"""
        if self._np is None or time.monotonic() - self._level_at > LEVEL_STALE_S:
            return []
        return list(self._levels)

    def flowing(self) -> bool:
        """音が来ているはずか(レベルゲージを出せるか)。理由が付いていれば来ていない。"""
        return not self.error

    def flush(self) -> None:
        """溜まっているものを捨てる。**配信を始めるときと、符号化役に入り直すときに呼ぶ。**
        溜めたまま渡すと、その分だけ古い音を流すことになる。"""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        with self._lock:
            self._next_at = time.monotonic() + self.block_s

    def read(self) -> bytes:
        """1ブロック返す。**待たない。** 無ければ b"" で、口(`PcmFeed`)が無音を書く。"""
        if self.closed:
            return b""
        try:
            return self._queue.get_nowait()
        except queue.Empty:
            return b""

    def close(self) -> None:
        self.closed = True

    # ---- 取り込み役から ----
    def emit(self, pcm: bytes) -> None:
        """取り込んだ `f32le` を渡す。ブロックに切り分け、端数は次へ持ち越す。"""
        if not pcm or self.closed:
            return
        if len(pcm) == len(self._silence) and not self._spare:
            self._block(pcm)
            return
        self._spare += pcm
        size = len(self._silence)
        while len(self._spare) >= size:
            self._block(bytes(self._spare[:size]))
            del self._spare[:size]

    def _block(self, pcm: bytes) -> None:
        self._measure(pcm)
        with self._lock:
            self._next_at += self.block_s
            if self._next_at < time.monotonic() - 1.0:     # 1秒以上遅れたら数え直す
                self._next_at = time.monotonic() + self.block_s
        self._put(self._silence if self.muted else pcm)

    def _put(self, data: bytes) -> None:
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            try:
                self._queue.get_nowait()               # 古いものを捨てて、遅延を溜めない
                self._queue.put_nowait(data)
                self.dropped += 1
            except (queue.Empty, queue.Full):
                pass

    def _measure(self, pcm: bytes) -> None:
        """100ms ごとのピークを溜める。**ミュートに差し替える前の音**から測る。
        32bit フロートはそのまま 0.0〜1.0 の振幅なので、掛け直さずに読む(1.0 を超えることもある)。"""
        np = self._np
        if np is None:
            return
        samples = np.frombuffer(pcm, "<f4")
        if samples.size < self.channels:
            return
        peaks = np.abs(samples[:samples.size // self.channels * self.channels]
                       .reshape(-1, self.channels)).max(axis=1)
        at = 0
        while at < peaks.size:
            take = min(self._bucket_left, peaks.size - at)
            self._bucket_peak = max(self._bucket_peak, min(1.0, float(peaks[at:at + take].max())))
            at += take
            self._bucket_left -= take
            if self._bucket_left <= 0:
                self._levels = self._levels[1:] + [self._bucket_peak]
                self._bucket_peak = 0.0
                self._bucket_left = self._bucket_frames
        self._level_at = time.monotonic()

    # ---- 途切れの間のレベル ----
    def _pace(self) -> None:
        """**1ブロック以上来ていなければ、レベルを無音へ落とす。** 止まった値を画面に残さない。

        **待ち行列には無音を足さない。** 音の時刻を刻むのは口(`PcmFeed`)で、口は音が無ければ自分で無音を書く。
        ここでも足すと、取り込みが戻ったときに足したぶんだけ音が遅れる。"""
        while not self.closed:
            with self._lock:
                wait = self._next_at + self.block_s - time.monotonic()
            if wait > 0:
                time.sleep(min(wait, self.block_s))
                continue
            with self._lock:
                self._next_at += self.block_s
                if self._next_at < time.monotonic() - self.block_s:
                    self._next_at = time.monotonic()   # レベルを落とすだけなので、遅れは数え直す
            self._measure(self._silence)               # レベルを0へ落とす(止まった値を残さない)


class Silence(Source):
    """理由つきの無音。音源が「無音」のときと、取り込めないときに使う。"""

    def __init__(self, muted: bool = False, error: str = "") -> None:
        super().__init__(muted, error)
        self.kind = "none"


class Device(Source):
    """WASAPI のループバック(PC の音)と入力(入力の音)(`soundcard`)。

    `sink` を渡すと、取り込んだ音を自分の待ち行列へ置かずにそこへ渡す(`Mix` が使う)。"""

    def __init__(self, source: str, device: str, muted: bool = False, sink=None) -> None:
        super().__init__(muted)
        self.kind = source
        self._sink = sink
        threading.Thread(target=self._loop, args=(source, device), name="audio-device",
                         daemon=True).start()

    def _loop(self, source: str, device: str) -> None:
        recorder = context = None
        sc = _module()
        np = self._np
        if sc is None:
            self.error = "soundcard_missing"
        elif np is None:
            self.error = "numpy_missing"
        else:
            try:
                import ctypes
                ctypes.windll.ole32.CoInitializeEx(None, COINIT_MULTITHREADED)   # このスレッドで COM を使う
            except Exception:  # noqa: BLE001  すでに初期化されていれば失敗してよい
                pass
            try:
                mic = self._find(sc, source, device)
                if mic is None:
                    self.error = "device_not_found"
                else:
                    self.device_name = mic.name
                    context = mic.recorder(samplerate=self.sample_rate, channels=self.channels,
                                           blocksize=self.frames)
                    recorder = context.__enter__()
            except Exception as e:  # noqa: BLE001
                self.error = "device_failed"
                self.detail = repr(e)[:200]
                recorder = context = None

        while not self.closed and recorder is not None:
            try:
                data = recorder.record(numframes=self.frames)
            except Exception as e:  # noqa: BLE001  抜かれた・他のアプリに取られた
                self.error = "device_failed"
                self.detail = repr(e)[:200]
                break
            # soundcard も float32 で返す。**丸めずにそのまま渡す**
            (self._sink or self.emit)(np.ascontiguousarray(data, dtype="<f4").tobytes())
        if context is not None:
            try:
                context.__exit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    def _find(self, sc, source: str, device: str):
        mics = sc.all_microphones(include_loopback=True)
        if device:
            for mic in mics:
                if mic.name == device:
                    return mic
            return None
        if source == "loopback":
            name = default_loopback_name()
            for mic in mics:
                if getattr(mic, "isloopback", False) and (not name or mic.name == name):
                    return mic
            return None
        return sc.default_microphone()


class Mix(Source):
    """PC の音と入力の音を足し合わせる(behaviour_audio.md §2.1)。

    **2つとも1ブロックずつ揃ったら足して出す。** デバイスごとに時計が少しずれるので、
    片方が `MIX_WAIT_BLOCKS` 溜まってももう片方が来なければ、来ているほうだけで出す(来ないほうは無音)。
    取り込めなくなったほうは待たない。足した結果は丸めない(1.0 を超えてもそのまま渡す)。"""

    def __init__(self, parts: list, muted: bool = False) -> None:
        super().__init__(muted)
        self.kind = "custom"
        self._own_error = ""
        self._pending = [bytearray() for _ in parts]
        self._mix_lock = threading.Lock()
        self._parts = [Device(source, device, sink=lambda pcm, i=i: self._take(i, pcm))
                       for i, (source, device) in enumerate(parts)]

    # 理由と名前は、中の2つから組み立てる(`Source.__init__` が代入するので setter も持つ)
    @property
    def error(self) -> str:
        if self._own_error:
            return self._own_error
        return next((p.error for p in getattr(self, "_parts", []) if p.error), "")

    @error.setter
    def error(self, value: str) -> None:
        self._own_error = value

    @property
    def device_name(self) -> str:
        return " + ".join(p.device_name for p in getattr(self, "_parts", []) if p.device_name)

    @device_name.setter
    def device_name(self, _value: str) -> None:
        pass

    def flowing(self) -> bool:
        """片方でも取り込めていれば音は来ている(理由は取り込めなくなったほうのものを出す)。"""
        return not self._own_error and any(not p.error for p in self._parts)

    def _take(self, index: int, pcm: bytes) -> None:
        np = self._np
        if np is None or self.closed:
            return
        size = len(self._silence)
        with self._mix_lock:
            self._pending[index] += pcm
            while True:
                live = [i for i, p in enumerate(self._parts) if not p.error]
                ready = [i for i in live if len(self._pending[i]) >= size]
                if not ready:
                    break
                if len(ready) < len(live) and not any(len(self._pending[i]) >= size * MIX_WAIT_BLOCKS
                                                      for i in ready):
                    break                              # もう片方を待つ
                mixed = None
                for i in ready:
                    block = np.frombuffer(bytes(self._pending[i][:size]), "<f4")
                    del self._pending[i][:size]
                    mixed = block.copy() if mixed is None else mixed + block
                self.emit(mixed.astype("<f4").tobytes())

    def close(self) -> None:
        super().close()
        for part in self._parts:
            part.close()


class App(Source):
    """配信元のアプリの音(プロセスループバック・`appaudio.py`)。

    **取り込むのも float32 なので、そのまま渡す。** 対象のプロセスは毎回
    `find_pid` に聞くので、配信元を切り替えても付いてくる。"""

    def __init__(self, find_pid, label: str, muted: bool = False) -> None:
        super().__init__(muted)
        self.kind = "app"
        self.device_name = label
        self.error = "app_audio_waiting"
        self._capture = None
        np = self._np
        if np is None:
            self.error = "numpy_missing"
            return
        import appaudio
        reason = appaudio.supported()
        if reason:
            self.error = reason
            return
        self._capture = appaudio.Capture(find_pid, SAMPLE_RATE, CHANNELS,
                                         on_block=self._on_block, on_state=self._on_state)

    def _on_block(self, raw: bytes, _frames: int) -> None:
        self.emit(raw)                                 # 仮想デバイスへ頼んだ形式のまま届く

    def _on_state(self, error: str) -> None:
        self.error = error
        if self._capture is not None:
            self.detail = self._capture.detail

    def close(self) -> None:
        super().close()
        if self._capture is not None:
            self._capture.close()


class Tap:
    """符号化役へ渡す口(`rawpipe.PcmFeed`)の読み手。**読むたびに今の音源から取る**ので、配信中に
    配信元を切り替えても ffmpeg を入れ直さずに音源が入れ替わる(behaviour.md §2.1)。

    **待たない。** 音源が無い・入れ替え中・まだ音が無いときは b"" を返し、口が無音を書く。
    時刻を刻むのは口の時計だけである(behaviour_audio.md §6)。"""

    def __init__(self, get_source) -> None:
        self.get_source = get_source
        self.closed = False

    def read(self) -> bytes:
        source = self.get_source()
        if source is None or source.closed:
            return b""
        return source.read()

    def close(self) -> None:
        """**音源は閉じない。** 音源は配信より長く生きる(プレビュー中も動く)。"""
        self.closed = True
