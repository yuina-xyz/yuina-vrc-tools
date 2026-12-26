"""ffmpeg を動かして見張る(doc_v2/standard_plugins/video_stream/behaviour_encode.md §6)。

符号化役(配信している間だけ)で使う。

- 標準エラー: `-progress` の `key=value` と、警告・エラーの文。前者は動作状況へ、後者はログへ。
  `-progress` は `progress=` の行で1組が終わる。1組をまとめて `stats` へ入れ、届いた時刻を `at` に置く
  (10秒平均はこの時刻で割る・ui_status.md §4)。

映像も音声も名前付きパイプでやりとりするので、ここでは触らない(`rawpipe.py`)。
**標準入力は開いたらすぐ閉じる**(ffmpeg が待ち続けないようにするため)。
落ちたときは、呼び出し側が渡す `plan_fn` にもう一度組み立てさせてから入り直す。
`plan_fn` はそのときに設定を落として(GPU→CPU など)別の手を出せる。
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections import deque

CREATE_NO_WINDOW = 0x08000000
FINISH_S = 4.0                         # 入力を閉じてから、ffmpeg が書き終えて終わるのを待つ長さ
FAST_FAIL_S = 5.0                      # これより早く終わったら、設定そのものが通らなかったとみなす
BACKOFF_S = (1.0, 2.0, 4.0, 8.0, 15.0)
LOG_KEEP = 200
PROGRESS_KEY = re.compile(r"[a-z0-9_]+")
PROGRESS_KEYS = ("frame", "fps", "bitrate", "total_size", "out_time_us", "dup_frames", "drop_frames", "speed",
                 "progress")


class Runner:
    def __init__(self, exe, on_event=None) -> None:
        self.exe = str(exe)
        self.on_event = on_event                  # callable(kind, detail) 状態が変わったときに呼ぶ
        self.proc: subprocess.Popen | None = None
        self.state = "idle"                       # idle / starting / running / retrying / error / stopping
        self.detail = ""
        self.stats: dict = {}
        self._block: dict = {}                    # `-progress` の組み途中の値
        self.log: deque = deque(maxlen=LOG_KEEP)
        self.command = ""
        self.attempt = 0
        self.started_at = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- 外から ----
    def running(self) -> bool:
        return self.state in ("starting", "running", "retrying")

    def start(self, plan_fn) -> None:
        if self.running():
            return
        self._stop.clear()
        self.stats, self.attempt, self.detail = {}, 0, ""
        self.state = "starting"
        self.log.clear()
        self._thread = threading.Thread(target=self._supervise, args=(plan_fn,),
                                        name="ffmpeg-supervisor", daemon=True)
        self._thread.start()

    def stop(self, wait_s: float = 5.0, end_inputs=None) -> None:
        """止める。`end_inputs` を渡したら、**先にそれで入力のパイプを閉じ、ffmpeg が書き終えて
        自分で終わるのを待つ**(最大 `FINISH_S` 秒)。強制終了すると mp4 の目次が書かれず、
        ファイルが読めなくなる。終わらなければ強制終了する。"""
        self._stop.set()
        self.state = "stopping"
        proc = self.proc
        if end_inputs is not None and proc is not None and proc.poll() is None:
            try:
                end_inputs()
                proc.wait(timeout=FINISH_S)
            except subprocess.TimeoutExpired:
                self._add_log("warn", "ffmpeg did not finish in %.0f s; terminating" % FINISH_S)
            except Exception as e:  # noqa: BLE001  入力を閉じられなくても、止めることはやめない
                self._add_log("warn", "end inputs: {!r}".format(e))
        self._quit_process()
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=wait_s)
        self.state = "idle"
        self.detail = ""
        self.stats = {}

    def log_tail(self, count: int) -> list:
        return list(self.log)[-count:]

    def uptime(self) -> float:
        return max(0.0, time.monotonic() - self.started_at) if self.state == "running" else 0.0

    # ---- 中 ----
    def _emit(self, kind: str, detail: str = "") -> None:
        self.detail = detail
        if self.on_event:
            try:
                self.on_event(kind, detail)
            except Exception:  # noqa: BLE001
                pass

    def _add_log(self, level: str, text: str) -> None:
        text = text.strip()
        if text:
            self.log.append({"at": time.time(), "level": level, "text": text[:400]})

    def _quit_process(self) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin:                         # 入力を閉じると ffmpeg は書き終えてから止まる
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass

    def _supervise(self, plan_fn) -> None:
        while not self._stop.is_set():
            plan = plan_fn(self.attempt, self.log_tail(8))
            if not plan or plan.get("error"):
                self.state = "error"
                self._emit("error", (plan or {}).get("error", "no_plan"))
                return
            ran_s = self._run_once(plan)
            if self._stop.is_set():
                break
            self.attempt += 1
            limit = plan.get("reconnect_max", 0) if plan.get("reconnect") else 0
            if self.attempt > limit:
                self.state = "error"
                self._emit("error", "exited_fast" if ran_s < FAST_FAIL_S else "exited")
                return
            wait = BACKOFF_S[min(self.attempt - 1, len(BACKOFF_S) - 1)]
            self.state = "retrying"
            self._emit("retrying", "{}/{}".format(self.attempt, limit))
            if self._stop.wait(wait):
                break
        self.state = "idle"

    def _run_once(self, plan: dict) -> float:
        args = [self.exe, *plan["args"]]
        self.command = plan.get("command", "")
        self.stats, self._block = {}, {}
        try:
            self.proc = subprocess.Popen(
                args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                bufsize=0, creationflags=CREATE_NO_WINDOW)
        except OSError as e:
            self._add_log("error", repr(e))
            self.state = "error"
            self._emit("error", "spawn_failed")
            return 0.0

        self.started_at = time.monotonic()
        self.state = "running"
        self._emit("running", "")
        threads = [threading.Thread(target=self._read_stderr, name="ffmpeg-err", daemon=True)]
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        for t in threads:
            t.start()

        code = self.proc.wait()
        ran_s = time.monotonic() - self.started_at
        for t in threads:
            t.join(timeout=1.0)
        if not self._stop.is_set():
            self._add_log("error" if code else "info", "ffmpeg exited with code {}".format(code))
        return ran_s

    def _read_stderr(self) -> None:
        proc = self.proc
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            key, sep, value = line.partition("=")
            if sep and PROGRESS_KEY.fullmatch(key.strip()):
                # `-progress` の行(key=value)。知らないキーは読み飛ばす。ログには残さない
                if key.strip() in PROGRESS_KEYS:
                    self._on_progress(key.strip(), value.strip())
                continue
            level = "error" if re.search(r"error|failed|invalid|unable|no such", line, re.I) else "warn"
            self._add_log(level, line)

    def _on_progress(self, key: str, value: str) -> None:
        block = self._block
        if key == "progress":
            block["at"] = time.monotonic()
            self.stats.update(block)
            self._block = {}
        elif key == "bitrate":
            block["bitrate_kbps"] = _float(value.replace("kbits/s", ""))
        elif key == "speed":
            block["speed"] = _float(value.replace("x", ""))
        elif key == "out_time_us":
            block["out_time_s"] = _float(value) / 1_000_000.0
        elif key == "total_size":
            block["sent_bytes"] = _float(value)
        elif key == "fps":
            block["fps"] = _float(value)
        else:
            block[key] = _float(value)

def _float(text: str) -> float:
    try:
        return float(text)
    except (TypeError, ValueError):
        return 0.0
