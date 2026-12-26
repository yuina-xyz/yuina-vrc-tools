"""生の映像と音を名前付きパイプで符号化役へ渡す(doc_v2/standard_plugins/video_stream/behaviour_encode.md §2)。

- **渡し役**(`Feed`): **配信フレーム率ちょうど**の目盛りで、配信サイズの NV12 を1枚ずつ符号化役の
  ffmpeg へ書き続ける。書く1枚は、目盛りごとに取り込みの土台へ求める(どれを出すかは土台の間隔調整が
  決める)か、置かれた画像1枚である。入力は**動かしたまま差し替えられる**ので、配信元を切り替えても
  ffmpeg を入れ直さずに済む。
- **音の口**(`PcmFeed`): 音源のブロックを実時間より先へ出しすぎないように書く。

**バッファは2枚ぶんしか取らない。** 大きく取ると、書いた絵が読まれるまでパイプの中で待ち、
その待ち時間がそのまま配信の遅れになる。小さくしておけば書き込みが詰まった所で止まり、
**いちばん新しい絵を渡せる。**

pywin32 は遅れて import する。
"""

from __future__ import annotations

import ctypes
import itertools
import os
import threading
import time

BUFFER_FRAMES = 2                   # パイプに持たせる枚数。遅れを溜めないために小さくする
MIN_BUFFER = 64 * 1024
CHUNK = 1024 * 1024                 # Windows のパイプは巨大な一括の書き込みを拒む(Errno 22)
WRITER_JOIN_S = 1.5                 # 止めるとき、書き手が借りた1枚を返すのを待つ上限
CONNECT_TIMEOUT_S = 20.0            # 相手がこの時間内に開かなければ、待つのをやめる
CATCHUP_LIMIT_S = 1.0               # これ以上遅れたら、取り返すのをあきらめて今から数え直す
POLL_S = 0.5                        # 1回に眠る上限(閉じたことに気づくため)
FILE_PIPE_LOCAL_INFORMATION = 24
_ids = itertools.count(1)


_timer_lock = threading.Lock()
_timer_users = 0


def timer_resolution(on: bool) -> None:
    """Windows の待ちの刻みを 1ms にする / 戻す(behaviour_encode.md §2)。

    **これが無いと、取り込みの土台が読み戻しを待つ `Sleep(1)` が 15.6ms 刻みでしか返らない。**
    配信フレーム率 60 の間隔(16.7ms)より粗いので、1回待つたびに書く時刻が目盛りを丸ごと食う
    (実測: 5ms の待ちが 15.5ms。1ms にすると 5.0ms)。
    `time.sleep()` だけは高分解能のタイマーを使うので、これに関わらず正確である。

    渡し役が1つでも生きている間だけ上げる。上げっぱなしにすると、何もしていない間も
    OS の割り込みが増える。
    """
    global _timer_users
    with _timer_lock:
        want = _timer_users + (1 if on else -1)
        if want < 0:
            return
        try:
            if on and _timer_users == 0:
                ctypes.windll.winmm.timeBeginPeriod(1)
            elif not on and want == 0:
                ctypes.windll.winmm.timeEndPeriod(1)
        except Exception:  # noqa: BLE001  winmm が無い環境
            pass
        _timer_users = want


def frame_bytes(width: int, height: int, pix: str) -> int:
    """生の1枚の大きさ。"""
    w, h = int(width), int(height)
    if pix == "nv12":
        return w * h * 3 // 2
    if pix == "yuv420p":
        return w * h * 3 // 2
    if pix == "bgr24":
        return w * h * 3
    return w * h * 4


def blank_frame(width: int, height: int, pix: str) -> bytes:
    """まだ1枚も来ていない間に書く黒。**0埋めにしない。** NV12 を0で埋めると
    limited range の下を割り、色差が0(緑)になる。シェーダが出す黒と同じ値にする。"""
    w, h = int(width), int(height)
    if pix in ("nv12", "yuv420p"):
        return bytes([16]) * (w * h) + bytes([128]) * (w * h // 2)
    return bytes(frame_bytes(w, h, pix))


def make_name(kind: str) -> str:
    return r"\\.\pipe\yuina_vs_{}_{}_{}".format(kind, os.getpid(), next(_ids))


def _create(name: str, inbound: bool, buffer: int):
    """書き込み用は**双方向で作る。** 未読量の問い合わせ(`unread_bytes`)には FILE_READ_ATTRIBUTES が要り、
    `PIPE_ACCESS_OUTBOUND` では足りずに STATUS_ACCESS_DENIED になる。読む側は読み取りだけで開いてよい。"""
    import win32pipe
    access = win32pipe.PIPE_ACCESS_INBOUND if inbound else win32pipe.PIPE_ACCESS_DUPLEX
    size = max(MIN_BUFFER, int(buffer))
    return win32pipe.CreateNamedPipe(
        name, access, win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_WAIT, 1, size, size, 0, None)


def _release(name: str) -> None:
    """開かれないパイプの待ちを解く。待っているスレッドを残したままにすると、
    取り込みを入れ替えたときにアクセス違反で落ちる。自分で開いて ConnectNamedPipe を返させる。"""
    try:
        import win32file
        handle = win32file.CreateFile(name, win32file.GENERIC_READ | win32file.GENERIC_WRITE, 0, None,
                                      win32file.OPEN_EXISTING, 0, None)
        win32file.CloseHandle(handle)
    except Exception:  # noqa: BLE001  すでに開かれた・閉じられた
        pass


class _PipeInfo(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulong) for name in (
        "NamedPipeType", "NamedPipeConfiguration", "MaximumInstances", "CurrentInstances",
        "InboundQuota", "ReadDataAvailable", "OutboundQuota", "WriteQuotaAvailable",
        "NamedPipeState", "NamedPipeEnd")]


class _IoStatus(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_void_p)]


def unread_bytes(handle) -> int:
    """そのパイプに溜まっている、**相手がまだ読んでいない**バイト数。分からなければ -1。

    これが1枚ぶんを超えて居座るなら、ffmpeg が配信フレーム率に追いついていない
    (動作状況に出す・behaviour_encode.md §3)。"""
    info, iosb = _PipeInfo(), _IoStatus()
    try:
        status = ctypes.windll.ntdll.NtQueryInformationFile(
            ctypes.c_void_p(int(handle)), ctypes.byref(iosb), ctypes.byref(info),
            ctypes.sizeof(info), FILE_PIPE_LOCAL_INFORMATION)
    except Exception:  # noqa: BLE001
        return -1
    if status != 0:
        return -1
    return max(0, int(info.OutboundQuota) - int(info.WriteQuotaAvailable))


class _Held:
    """書き手が持っている1枚。取り込みの土台から借りたリングスロットである。

    **持つのは1枚だけで、次を受け取ったら前のものは返す。** 取り込み役が外されたら、
    返す前に中身を写し取っておき(`keep`)、次の絵が来るまでそれを書く。黒い画面を挟まないため。
    """

    __slots__ = ("feed", "slot", "pull", "kept", "fresh")

    def __init__(self, feed: "Feed") -> None:
        self.feed = feed
        self.slot = None                          # 借りているリングスロット
        self.pull = None                          # そのスロットを出した取り込み役
        self.kept = None                          # 取り込み役を外されたときに写し取った1枚
        self.fresh = False                        # まだ書いていない新しい絵を持っているか

    def take(self, frame, pull) -> None:
        """新しい1枚を持つ。前の1枚は返す。"""
        self.release()
        self.slot, self.pull, self.kept, self.fresh = frame, pull, None, True
        self.feed._hold(1)

    def keep(self) -> None:
        """いまの1枚を写し取ってから返す(取り込み役を外されたとき)。"""
        if self.slot is not None:
            self.kept = bytes(self.slot.buffer())
        self.release()

    def release(self) -> None:
        if self.slot is not None:
            self.slot.release()
            self.feed._hold(-1)
            self.slot, self.pull = None, None

    def data(self, blank: bytes):
        if self.slot is not None:
            return self.slot.buffer()
        return self.kept if self.kept is not None else blank


class Feed:
    """配信サイズの生の1枚を、配信フレーム率ちょうどで ffmpeg へ書き続ける渡し役(behaviour_encode.md §2)。

    **書く時刻は「目盛り」で決める。** 目盛りは配信フレーム率の等間隔で、取り込み役の出し方に合わせて
    動かさない。**時計はこの1つだけ**で、どの入力でも同じ目盛りで書く。入力は2つある。

    - `set_pull(fn)`: 取り込みの土台。目盛りごとに `fn(late_s)` を呼び、("new", 1枚) か ("repeat", None) を受け取る。
      `late_s` は目盛りの本来の時刻からどれだけ遅れて呼んだかで、**どの1枚を出すかは土台の間隔調整が
      本来の時刻と WGC の時刻で決める。** 新しい絵が無ければ直前の1枚をもう一度書く。
    - `set_image(data)`: 画像1枚(待機画面・配信ミュートの画面・静止画・behaviour_image.md)。
      置いている間は、取り込みの土台には求めずにその1枚を書く。**取り込み役には触らない**ので、
      配信ミュート中もプレビューには今の映像が出続け、外せば次の目盛りから映像へ戻る。

    どちらも**動かしたまま差し替えられる**。配信元を切り替えても ffmpeg を入れ直さない。
    """

    def __init__(self, *, size: tuple, pix: str, fps: int, kind: str = "video") -> None:
        self.size = (int(size[0]), int(size[1]))
        self.pix = pix
        self.fps = max(1, int(fps))
        self.kind = kind
        self.closed = False
        self.source = ""                              # いま絵を入れている取り込み役(画面に出す)
        self.arrived = 0                              # 取り込みの土台から受け取った新しい絵
        self.written = 0                              # ffmpeg へ書いた枚数
        self.duplicated = 0                           # 前と同じ絵をもう一度書いた回数
        self.behind = 0                               # 追いつけず、書く時刻を今から数え直した回数
        self.unread = -1                              # ffmpeg がまだ読んでいない量(バイト)
        self._pull = None
        self._image = None                            # 置いている画像1枚(配信サイズの NV12)
        self._last_image = None                       # 最後に置いた画像。外した直後、取り込みの絵が来るまでのつなぎ
        self._held = 0                                # 書き手が借りているスロットの数
        self._lock = threading.Lock()
        self._waiting: set = set()                    # まだ ffmpeg に開かれていないパイプ
        self._abandoned: set = set()                  # 待つのをやめたパイプ
        self._writers: list = []
        self._round = 0                               # 配信の回。`end_writers()` で進め、書き手を終わらせる
        timer_resolution(True)                        # 生きている間、待ちの刻みを 1ms にする

    @property
    def frame_bytes(self) -> int:
        return frame_bytes(self.size[0], self.size[1], self.pix)

    def stats(self) -> dict:
        one = self.frame_bytes or 1
        return {"arrived": self.arrived, "written": self.written, "duplicated": self.duplicated,
                "behind": self.behind,
                "unread_frames": round(self.unread / one, 2) if self.unread >= 0 else -1,
                "source": self.source}

    # ---- 画像(待機画面・配信ミュートの画面・静止画) ----
    def set_image(self, data) -> bool:
        """画像1枚を置く。None で外す。大きさが合わないものは受け取らない(はみ出して落ちる)。
        **次を置くまで中身を書き換えないもの**を渡すこと。"""
        if data is not None and len(data) != self.frame_bytes:
            return False
        self._image = data
        if data is not None:
            self._last_image = data
        return True

    def writing_image(self) -> bool:
        return self._image is not None

    # ---- 取り込みの土台 ----
    def set_pull(self, pull, source: str = "") -> None:
        """取り込みの土台を差し替える。"""
        self.clear_pull()
        self._pull = pull
        if source:
            self.source = source

    def clear_pull(self) -> None:
        """取り込みの土台を外す。**書き手が借りている1枚を返すまで待つ。**
        待たずに土台を閉じると、書いている最中の領域が消えて落ちる。"""
        if self._pull is None:
            return
        self._pull = None
        limit = time.monotonic() + WRITER_JOIN_S
        while self._held > 0 and time.monotonic() < limit:
            time.sleep(0.005)

    def _hold(self, delta: int) -> None:
        with self._lock:
            self._held = max(0, self._held + delta)

    # ---- ffmpeg へ ----
    def serve(self) -> str:
        """名前付きパイプを1本作り、ffmpeg が開いたら書き続ける。パイプ名を返す。"""
        name = make_name(self.kind)
        handle = _create(name, inbound=False, buffer=self.frame_bytes * BUFFER_FRAMES)
        self._waiting.add(name)
        thread = threading.Thread(target=self._write, args=(name, handle), name="rawpipe-write", daemon=True)
        self._writers = [w for w in self._writers if w.is_alive()]
        self._writers.append(thread)
        thread.start()
        timer = threading.Timer(CONNECT_TIMEOUT_S, self._abandon, args=(name,))
        timer.daemon = True
        timer.start()
        return name

    def _abandon(self, name: str) -> None:
        if name not in self._waiting:
            return
        self._abandoned.add(name)
        _release(name)

    def _advance(self, grid: float) -> float:
        """次に書く目盛り。**遅れても目盛りは置き直さず、そのまま次を書いて取り返す。**

        目盛りは必ず間隔ぶんだけ進めるので、1回書くのが遅れても次が引き寄せられ、平均の
        フレーム率が保たれる。**取り返しが暴走することはない。** パイプは2枚ぶんしか持たないので、
        続けて書いても符号化役が読める速さより速くは書けない。
        取り返せないほど遅れたら、そこから数え直す(「遅れ」に数える)。
        """
        now = time.monotonic()
        if now - grid > CATCHUP_LIMIT_S:
            self.behind += 1
            return now
        return grid

    def _next_picture(self, held: _Held, late: float, blank: bytes) -> tuple:
        """この目盛りで書く1枚と、それが前と違う絵かどうか。

        画像を外した直後で取り込みの絵がまだ1枚も無いときは、最後に置いた画像を書き続ける。
        **黒い画面を挟まない。**"""
        pull = self._pull
        if held.slot is not None and held.pull is not pull:
            held.keep()                           # 取り込み役を外された。写し取ってから返す
        image = self._image
        if image is not None:
            return image, False                   # 画像を置いている間は、取り込みの土台に求めない
        if pull is not None:
            kind, frame = pull(late)
            if kind == "new" and frame is not None:
                held.take(frame, pull)
                self.arrived += 1
        fresh, held.fresh = held.fresh, False
        return held.data(self._last_image if self._last_image is not None else blank), fresh

    def _write(self, name: str, handle) -> None:
        """1本のパイプへ、配信フレーム率ちょうどの間隔で書き続ける。

        目盛りまでは `time.sleep()` で待つ(待ちの刻みは 1ms・`timer_resolution`)。目盛りを過ぎたら
        本来の時刻からの遅れを添えて1枚を求め、すぐ書く。
        """
        import win32file
        import win32pipe
        try:
            win32pipe.ConnectNamedPipe(handle, None)
        except Exception:  # noqa: BLE001  相手が先に開いていた(ERROR_PIPE_CONNECTED)ときもここへ来るが、続けてよい
            pass
        self._waiting.discard(name)
        if name in self._abandoned or self.closed:
            win32file.CloseHandle(handle)
            return
        blank = blank_frame(self.size[0], self.size[1], self.pix)
        round_ = self._round
        interval = 1.0 / self.fps
        held = _Held(self)
        last = None                               # 前に書いた画像(同じ画像を書き続けたら「複製」)
        grid = time.monotonic()
        try:
            while not self.closed and round_ == self._round:
                wait = grid - time.monotonic()
                if wait > 0:
                    time.sleep(min(wait, POLL_S))
                    continue
                data, fresh = self._next_picture(held, time.monotonic() - grid, blank)
                if self._image is not None:
                    fresh, last = data is not last, data
                else:
                    last = None
                # **書く前に見る。** 書いたあとでは、いま書いた1枚が必ず入っていて1枚を下回らない
                self.unread = unread_bytes(handle)
                for off in range(0, len(data), CHUNK):
                    win32file.WriteFile(handle, data[off:off + CHUNK])
                self.written += 1
                if not fresh:
                    self.duplicated += 1          # 前と同じ絵をもう一度渡した
                grid = self._advance(grid + interval)
        except Exception:  # noqa: BLE001  ffmpeg が閉じた
            pass
        finally:
            held.release()
            try:
                win32file.CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass

    def end_writers(self, wait_s: float = 1.0) -> None:
        """いまの書き手を終わらせ、パイプを閉じる。**渡し役そのものは閉じない。**

        符号化役を止めるときに呼ぶ。パイプが閉じると ffmpeg は入力の終わりを受け取り、
        ファイルを書き終えて(mp4 の目次を書いて)から自分で終わる(behaviour_encode.md §5)。"""
        self._round += 1
        for name in list(self._waiting):
            self._abandon(name)
        for thread in self._writers:
            if thread is not threading.current_thread():
                thread.join(wait_s)
        self._writers = [w for w in self._writers if w.is_alive()]

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        for name in list(self._waiting):
            self._abandon(name)
        # 書き手が借りているものを返させてから取り込みを止める。借りたままの領域を
        # 先に解放すると、次に書いたときに落ちる
        for thread in self._writers:
            if thread is not threading.current_thread():
                thread.join(WRITER_JOIN_S)
        self._writers = []
        self.clear_pull()
        self._image = self._last_image = None         # 大きなフレームは手放す
        timer_resolution(False)


class PcmFeed:
    """音声を名前付きパイプで符号化役へ渡す(behaviour_audio.md §6)。

    **音の時刻は、書いた標本の数そのものである。** そこで、渡し役の映像と同じく**配信を始めてからの時計**で
    40ms ごとの目盛りを刻み、目盛りごとに必ず1ブロックを書く。音源に音があればそれを、無ければ無音を書く。
    書くのが遅れたら(音源の入れ替え・パイプの詰まり)、**遅れたぶんを無音で取り返して、音の時刻を実時間へ戻す。**
    取り返さないと音の時刻が映像より遅れたまま残り、符号化役は音を待って映像を読まなくなる
    (渡し役が待たされ、配信の絵が止まる・measurements.md §14)。

    **バッファは2ブロックぶんしか取らない。** 大きく取ると、書いた音が読まれるまでパイプの中で待ち、
    その待ち時間がそのまま音の遅れになる。**実時間より先へも書かない。**

    標準入力では、カーネルのバッファ(64KB ≒ 0.33秒)を小さくできず、ffmpeg が配信先へ
    つなぐまでのあいだに溜まった古い音が、そのまま配信の先頭に貼り付いてしまう。
    """

    def __init__(self, block_bytes: int, block_s: float = 0.04, kind: str = "aud") -> None:
        self.block = max(2, int(block_bytes))
        self.block_s = float(block_s)
        self.kind = kind
        self.closed = False
        self.name = ""
        self.written = 0
        self.filled = 0                               # 音源に音が無く、無音で埋めたブロック(取り返しを含む)
        self.unread = 0
        self._waiting = False
        self._thread: threading.Thread | None = None
        self._silence = b"\x00" * self.block

    def serve(self, read_fn) -> str:
        """パイプを作り、ffmpeg が開いたら書き続ける。`read_fn()` は**待たずに**1ブロックか b"" を返すもの
        (`audio.Tap.read`)。**ffmpeg を起動する前に呼ぶ**(開けなければ ffmpeg はすぐ終わる)。"""
        self.name = make_name(self.kind)
        handle = _create(self.name, inbound=False, buffer=self.block * BUFFER_FRAMES)
        self._waiting = True
        self._thread = threading.Thread(target=self._write, args=(handle, read_fn),
                                        name="rawpipe-audio", daemon=True)
        self._thread.start()
        timer = threading.Timer(CONNECT_TIMEOUT_S, self._abandon)
        timer.daemon = True
        timer.start()
        return self.name

    def stats(self) -> dict:
        """未読は、まだ ffmpeg が読んでいない音の長さ(バイト)。画面では ms に直す。"""
        return {"written": self.written, "filled": self.filled, "unread": self.unread}

    def _abandon(self) -> None:
        if self._waiting:
            _release(self.name)

    def due(self, start: float, now: float) -> int:
        """配信を始めてから `now` までに書いておくべきブロックの数。"""
        return int((now - start) / self.block_s) + 1

    def _write(self, handle, read_fn) -> None:
        import win32file
        import win32pipe
        try:
            win32pipe.ConnectNamedPipe(handle, None)
        except Exception:  # noqa: BLE001  相手が先に開いていた
            pass
        self._waiting = False
        start = time.monotonic()
        try:
            while not self.closed:
                now = time.monotonic()
                due = self.due(start, now)
                if self.written >= due:
                    # 次の目盛りまで待つ。実時間より先へは書かない
                    time.sleep(max(0.001, start + due * self.block_s - now))
                    continue
                # 目盛りが来た(遅れているなら続けて取り返す)。音源に溜まった音を先に使い、無ければ無音
                data = read_fn()
                if not data:
                    data = self._silence
                    self.filled += 1
                win32file.WriteFile(handle, data)     # 詰まったら、ここで止まってよい
                self.written += 1
                self.unread = unread_bytes(handle)
        except Exception:  # noqa: BLE001  ffmpeg が閉じた
            pass
        finally:
            try:
                win32file.CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        self.closed = True
        self._abandon()
