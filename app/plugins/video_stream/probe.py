"""ffmpeg の場所と能力、取り込み先の一覧(doc_v2/standard_plugins/video_stream/behaviour.md §4)。

何が使えるかは環境によって違う。**入っていないものは画面の選択肢に出さない。**
pywin32 は遅れて import する(入っていなくても、ここ以外は動く)。
"""

from __future__ import annotations

import ctypes
import re
import subprocess
import threading
import time
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
# 8.1.1 の NVENC は NVIDIA ドライバ 596 でも開ける。8.1.2 以降は NVENC API 13.1(ドライバ 610 以上)を求める
FFMPEG_REL = Path("bin") / "ffmpeg-8.1.1-essentials_build" / "bin" / "ffmpeg.exe"
DEVICE_CACHE_S = 30.0                   # カメラ・マイクの一覧は取得に数秒かかる
DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")   # ffmpeg -i が出す長さ
AUDIO_STREAM_RE = re.compile(r"Stream #\d+:\d+.*: Audio:")                # 音声を持っているか(§3.3)
PICK_MIN = (160, 90)                    # 画面の一覧に出す窓の中身の最小(実ピクセル・behaviour_capture.md §10)
DWMWA_CLOAKED = 14

# 映像の形式 -> (ソフト, NVIDIA, Intel, AMD)。使えるものだけを選択肢に出す
ENCODERS = {
    "h264": {"software": "libx264", "nvidia": "h264_nvenc", "intel": "h264_qsv", "amd": "h264_amf"},
    "hevc": {"software": "libx265", "nvidia": "hevc_nvenc", "intel": "hevc_qsv", "amd": "hevc_amf"},
    "av1": {"software": "libsvtav1", "nvidia": "av1_nvenc", "intel": "av1_qsv", "amd": "av1_amf"},
    "vp9": {"software": "libvpx-vp9", "nvidia": "", "intel": "vp9_qsv", "amd": ""},
}
AUDIO_ENCODERS = {"aac": "aac", "mp3": "libmp3lame", "opus": "libopus"}
HW_ORDER = ("nvidia", "intel", "amd")   # 自動のときに試す順(専用の符号化器を先に使う)


def ffmpeg_path(cache_dir: Path) -> Path | None:
    """本体が取得した ffmpeg。無ければ PATH のものを使う(開発中に手元で動かすため)。"""
    bundled = Path(cache_dir) / FFMPEG_REL
    if bundled.is_file():
        return bundled
    # 宣言している版がまだ取得されていないときは、キャッシュにある別の版を使う(新しい版から)
    others = sorted((Path(cache_dir) / "bin").glob("ffmpeg-*/bin/ffmpeg.exe"), reverse=True)
    if others:
        return others[0]
    for name in ("ffmpeg.exe", "ffmpeg"):
        found = _which(name)
        if found:
            return found
    return None


def _first_reason(text: str) -> str:
    for line in text.splitlines():
        if "rror" in line or "not support" in line:
            return line.strip()[:200]
    return ""


def _which(name: str) -> Path | None:
    import shutil
    found = shutil.which(name)
    return Path(found) if found else None


def run_code(exe: Path, args: list, timeout: float = 20.0) -> tuple:
    """(終了コード, 出た文字)。調べもの専用で、配信には使わない。
    `-nostdin` を付けるのは、ffmpeg が標準入力を読みに行って止まらないようにするため。"""
    try:
        done = subprocess.run([str(exe), "-hide_banner", "-nostdin", *args], capture_output=True,
                              timeout=timeout, creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return -1, ""
    return done.returncode, (done.stdout + b"\n" + done.stderr).decode("utf-8", "replace")


def run(exe: Path, args: list, timeout: float = 20.0) -> str:
    """ffmpeg を1回動かして、出た文字をまとめて返す。"""
    return run_code(exe, args, timeout)[1]


class Probe:
    """ffmpeg に何が入っているか、どのカメラ・画面・ウィンドウが使えるか。"""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = Path(cache_dir)
        self.exe = ffmpeg_path(self.cache_dir)
        self.version = ""
        self.encoders: set = set()
        self.hwaccels: set = set()
        self.verified: dict = {}          # 実際に開けた符号化器(ハードウェアのみ確かめる)
        self.unusable: dict = {}          # 開けなかった理由
        self.verified_done = False
        self.scanned = False
        self.error = ""
        self._devices: dict = {"video": [], "audio": []}
        self._devices_at = 0.0
        self._durations: dict = {}        # (パス, 更新時刻, 大きさ) -> {"duration": 秒, "audio": 音声の有無}
        self._duration_busy: set = set()

    # ---- ffmpeg 自身 ----
    def scan(self) -> None:
        """起動時に1回。ffmpeg が無ければ error に理由を残す。"""
        self.exe = ffmpeg_path(self.cache_dir)
        if self.exe is None:
            self.error, self.scanned = "ffmpeg_missing", True
            return
        text = run(self.exe, ["-version"], timeout=15)
        head = text.splitlines()[0] if text else ""
        self.version = head.replace("ffmpeg version ", "").split(" ")[0] if head else ""
        self.encoders = {m.group(1) for m in re.finditer(r"^\s*[VAS][\w.]{5}\s+(\S+)", run(self.exe, ["-encoders"]), re.M)}
        self.hwaccels = {line.strip() for line in run(self.exe, ["-hwaccels"]).splitlines()[1:] if line.strip()}
        self.error = "" if self.version else "ffmpeg_broken"
        self.scanned = True
        threading.Thread(target=self._verify_hw, name="verify", daemon=True).start()

    def _verify_hw(self) -> None:
        """ハードウェアの符号化器は、入っていても開けないことがある(ドライバが古い等)。
        短い映像を1回通して、本当に使えるものだけを選択肢に出す。"""
        try:
            for table in ENCODERS.values():
                for kind, name in table.items():
                    if kind == "software" or not name or name not in self.encoders or name in self.verified:
                        continue
                    code, out = run_code(self.exe, ["-f", "lavfi", "-i", "nullsrc=s=256x144:d=0.1",
                                                    "-c:v", name, "-f", "null", "-"], timeout=25)
                    self.verified[name] = code == 0
                    if code != 0:
                        self.unusable[name] = _first_reason(out)
        finally:
            self.verified_done = True

    def ready(self) -> bool:
        """調べ終わるまでは「使える」と答えない(符号化器が無いものとして配信を始めてしまう)。"""
        return self.scanned and self.exe is not None and not self.error

    def wait_scanned(self, seconds: float = 6.0, verified: bool = False) -> bool:
        """調べ終わるのを待つ。`verified` を立てると、符号化器を実際に開けるかの確認も待つ。"""
        limit = time.monotonic() + seconds
        while time.monotonic() < limit:
            if self.scanned and (not verified or self.verified_done):
                return True
            time.sleep(0.1)
        return self.scanned

    def video_encoder(self, codec: str, kind: str) -> tuple:
        """(実際に使う符号化器, 実際の種別)。希望のものが無ければ順に落とす。"""
        table = ENCODERS.get(codec, {})
        order = [kind] if kind != "auto" else [*HW_ORDER, "software"]
        if kind != "auto":
            order.append("software")
        for want in order:
            name = table.get(want, "")
            if name and name in self.encoders and self.verified.get(name, True):
                return name, want
        return "", ""

    def audio_encoder(self, codec: str) -> str:
        name = AUDIO_ENCODERS.get(codec, "aac")
        return name if name in self.encoders else ("aac" if "aac" in self.encoders else "")

    def available_encoders(self) -> dict:
        """画面の選択肢用: 形式ごとに使える種別の一覧。"""
        out = {}
        for codec, table in ENCODERS.items():
            kinds = [k for k, name in table.items()
                     if name and name in self.encoders and self.verified.get(name, True)]
            if kinds:
                out[codec] = kinds
        return out

    # ---- 動画の長さ ----
    def media_duration(self, path: str) -> float:
        """動画の長さ(秒)。**その場では調べない。** 分からない間は0を返し、裏で1回だけ
        `ffmpeg -i` に聞いて覚える。画面は1秒ごとに読みに来るので、そこで待たせない。"""
        return self._media(path).get("duration", 0.0)

    def media_has_audio(self, path: str) -> bool:
        """音声を持っているか。**調べ終わるまでは偽**なので、取り込み役は音声の出力を足さない
        (音声の無いファイルへ足すと ffmpeg が「stream が無い」で終わる)。"""
        return bool(self._media(path).get("audio", False))

    def _media(self, path: str) -> dict:
        """ファイルの長さと音声の有無。**その場では調べない。** 分からない間は空を返し、
        裏で1回だけ `ffmpeg -i` に聞いて覚える。"""
        try:
            stat = Path(path).stat()
        except OSError:
            return {}
        key = (str(path), stat.st_mtime, stat.st_size)
        if key in self._durations:
            return self._durations[key]
        if key in self._duration_busy or not self.ready():
            return {}
        self._duration_busy.add(key)
        threading.Thread(target=self._probe_media, args=(key,), name="duration", daemon=True).start()
        return {}

    def _probe_media(self, key: tuple) -> None:
        try:
            text = run(self.exe, ["-i", key[0]], timeout=20)
            found = DURATION_RE.search(text)
            self._durations[key] = {
                "duration": (int(found.group(1)) * 3600 + int(found.group(2)) * 60
                             + float(found.group(3))) if found else 0.0,
                "audio": bool(AUDIO_STREAM_RE.search(text)),
            }
        finally:
            self._duration_busy.discard(key)

    # ---- カメラ・マイク(DirectShow) ----
    def devices(self, refresh: bool = False) -> dict:
        now = time.monotonic()
        if refresh or now - self._devices_at > DEVICE_CACHE_S:
            self._devices = self._list_dshow()
            self._devices_at = now
        return self._devices

    def _list_dshow(self) -> dict:
        if not self.ready():
            return {"video": [], "audio": []}
        text = run(self.exe, ["-list_devices", "true", "-f", "dshow", "-i", "dummy"], timeout=25)
        out = {"video": [], "audio": []}
        for line in text.splitlines():
            m = re.search(r'"(.+)"\s+\((video|audio)\)\s*$', line.strip())
            if m and m.group(1) not in out[m.group(2)]:
                out[m.group(2)].append(m.group(1))
        return out

    # ---- 画面とウィンドウ ----
    def monitors(self) -> list:
        """左上からの位置と大きさ。`handle`(HMONITOR)が取り込みの対象になる。"""
        try:
            import win32api
        except ImportError:
            return [{"index": 0, "name": "", "handle": 0, "x": 0, "y": 0, "width": 0, "height": 0, "primary": True}]
        found = []
        for index, (handle, _dc, rect) in enumerate(win32api.EnumDisplayMonitors()):
            info = win32api.GetMonitorInfo(handle)
            x, y, right, bottom = info.get("Monitor", rect)
            found.append({"index": index, "handle": int(handle),
                          "name": str(info.get("Device", "")).replace("\\\\.\\", ""),
                          "x": x, "y": y, "width": right - x, "height": bottom - y,
                          "primary": bool(info.get("Flags", 0) & 1)})
        return found or [{"index": 0, "name": "", "handle": 0, "x": 0, "y": 0, "width": 0, "height": 0, "primary": True}]


def window_text(hwnd: int) -> str:
    """ウィンドウの題名(Unicode)。win32gui.GetWindowText は ANSI(日本語環境では Shift_JIS)で読むので、
    表せない文字(Edge の題名に入る記号など)が化ける。"""
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(ctypes.c_void_p(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(ctypes.c_void_p(hwnd), buf, length + 1)
    return buf.value


def window_alive(hwnd: int) -> bool:
    user32 = ctypes.windll.user32
    return bool(hwnd) and bool(user32.IsWindow(ctypes.c_void_p(hwnd))) and bool(
        user32.IsWindowVisible(ctypes.c_void_p(hwnd)))


def _cloaked(hwnd: int) -> bool:
    """別の仮想デスクトップにある・裏で止まっている UWP など、見えていない窓。"""
    val = ctypes.c_int(0)
    hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(hwnd), DWMWA_CLOAKED,
                                                    ctypes.byref(val), ctypes.sizeof(val))
    return hr == 0 and val.value != 0


def list_windows(pick: bool = False) -> list:
    """取り込める見えているウィンドウ。題名が空・極端に小さいものは出さない。

    `pick` は画面の一覧用(behaviour_capture.md §10)。最小化中の窓も入れ(元に戻したときの大きさで見る)、
    中身が PICK_MIN より小さい窓と見えていない窓を外す。配信する窓を探すときは立てない
    (配信中の窓を小さくしただけで「見つからない」にしない)。"""
    try:
        import win32con
        import win32gui
    except ImportError:
        return []
    found = []

    def visit(hwnd, _arg):
        if not win32gui.IsWindowVisible(hwnd) or win32gui.GetParent(hwnd):
            return
        title = window_text(hwnd)
        if not title.strip():
            return
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
        if style & win32con.WS_EX_TOOLWINDOW:
            return
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        minimized = bool(win32gui.IsIconic(hwnd))
        if pick:
            if _cloaked(hwnd):
                return
            if minimized:
                nl, nt, nr, nb = win32gui.GetWindowPlacement(hwnd)[4]
                size = (nr - nl, nb - nt)
            else:
                cl, ct, cr, cb = win32gui.GetClientRect(hwnd)
                size = (cr - cl, cb - ct)
            if size[0] < PICK_MIN[0] or size[1] < PICK_MIN[1]:
                return
        elif right - left < 64 or bottom - top < 64:
            return
        found.append({"hwnd": int(hwnd), "title": title,
                      "x": left, "y": top, "width": right - left, "height": bottom - top,
                      "ascii": title.isascii(), "minimized": minimized})

    try:
        win32gui.EnumWindows(visit, None)
    except Exception:  # noqa: BLE001  列挙中にウィンドウが消えることがある
        pass
    return sorted(found, key=lambda w: w["title"].lower())


def find_window(title: str, hwnd: int = 0) -> dict:
    """選んだウィンドウ。ウィンドウハンドルが生きていればそれを使う(題名はページの移動などで変わる)。
    無ければ題名が一致するもの。どちらも無ければ空の dict。"""
    windows = list_windows()
    if hwnd and window_alive(hwnd):
        for w in windows:
            if w["hwnd"] == hwnd:
                return w
    for w in windows:
        if w["title"] == title:
            return w
    return {}


def client_area(hwnd: int) -> dict:
    """枠・影を除いた中身の位置と大きさ(画面座標)。取り込み範囲はこれを使う。"""
    try:
        import win32gui
        left, top, right, bottom = win32gui.GetClientRect(int(hwnd))
        x, y = win32gui.ClientToScreen(int(hwnd), (left, top))
        return {"x": x, "y": y, "width": right - left, "height": bottom - top}
    except Exception:  # noqa: BLE001
        return {}
