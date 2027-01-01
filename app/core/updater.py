"""更新の取得・検証・適用(doc_v2/core/16_updater.md)。画面には触れない。

ネットワークを使う関数はワーカースレッドから呼ぶ。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath

from . import bundled, paths
from .update_rules import (CHANNELS, CorePlan, Expiry, Feed, FeedError, Package, ToolRelease, expiry, newer, on_start,
                           parse_time, plan_core, plan_tools, read_feed, verify)

FEED_URL = "https://yuina-xyz.github.io/yuina-vrc-tools/feed/v1/{channel}.json"
DOWNLOAD_PAGE = "https://yuina-xyz.github.io/yuina-vrc-tools/"
FEED_TIMEOUT_SEC = 5
READ_TIMEOUT_SEC = 10
FEED_MAX_BYTES = 2_000_000
BACKUP_KEEP = 3
CHUNK = 64 * 1024
LAUNCHER = "YuinaVrcTools.exe"
CODE_DIR, NEW_DIR = "app", "app.new"
DETACHED_PROCESS = 0x00000008


class UpdateError(Exception):
    """更新を中止する理由。msg_id は利用者に見せる文言の ID。"""

    def __init__(self, msg_id: str, detail: str = "") -> None:
        super().__init__(f"{msg_id}: {detail}" if detail else msg_id)
        self.msg_id = msg_id


class Cancelled(Exception):
    """取得を途中でやめた(時間切れ・系統の切り替え・本体の終了など)。失敗として知らせない。"""


def version_info() -> dict:
    try:
        data = json.loads(paths.VERSION_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_keys() -> dict[str, str]:
    try:
        data = json.loads(paths.UPDATE_KEYS_FILE.read_text(encoding="utf-8"))
        return {k: v for k, v in data.items() if isinstance(v, str) and v}
    except (OSError, ValueError, AttributeError):
        return {}


def extract_zip(archive: Path, dest: Path) -> None:
    """dest(空のフォルダ)へ展開する。dest の外を指す名前が1つでもあれば展開しない。"""
    with zipfile.ZipFile(archive) as z:
        for name in z.namelist():
            parts = PurePosixPath(name).parts
            if not parts or "\\" in name or ":" in name or name.startswith("/") or ".." in parts:
                raise UpdateError("update.verify_failed", f"unsafe name in archive: {name!r}")
        z.extractall(dest)


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1024 * 1024):
            h.update(block)
    return h.hexdigest()


class Updater:
    def __init__(self, log, channel: str, *, root: Path | None = None, work_dir: Path | None = None,
                 keys: dict | None = None, feed_url: str = FEED_URL, info: dict | None = None,
                 plugins_dir: Path | None = None) -> None:
        self.log = log
        self.root = root or paths.INSTALL_ROOT
        self.dir = work_dir or paths.UPDATE_DIR
        self.keys = load_keys() if keys is None else keys
        self.feed_url = feed_url
        self.plugins_dir = plugins_dir or paths.PLUGINS_DIR
        info = version_info() if info is None else info
        self.version = str(info.get("version", "0.0.0"))
        self.base = str(info.get("base") or "")
        self.built = parse_time(str(info.get("build") or "")[:10])      # 本体を作った日。時刻と後ろの注記は使わない
        self._clock: tuple[float, float] | None = None   # 最後に受け取ったサーバーの時刻と、そのときの monotonic
        self.channel = channel if channel in CHANNELS else "stable"
        self._status_lock = threading.Lock()
        self.status = self._load_status()

    # ---- 記録(status.json) ----
    def _load_status(self) -> dict:
        try:
            data = json.loads((self.dir / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def save_status(self, **changes) -> None:
        """changes の値が None の項目は消す。書けなければ OSError。"""
        with self._status_lock:
            merged = {**self.status, **changes}
            self.status = {k: v for k, v in merged.items() if v is not None}
            self._write(self.dir / "status.json", json.dumps(self.status, ensure_ascii=False, indent=2).encode("utf-8"))

    def _write(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)

    def note_start(self) -> dict:
        """起動したことを記録する。戻り値は update_rules.on_start の「分かったこと」。"""
        self.status, found = on_start(self.status, self.version)
        notice = self.status.pop("notice", None)       # 前回の終了間際に起きた失敗(finish_core)
        if notice:
            found["notice"] = notice
        try:
            self.save_status()
        except OSError as e:
            self.log.core("WARN", "update", f"could not write status.json: {e}")
        if "updated_from" in found:
            self.log.core("INFO", "update", f"updated from {found['updated_from']} to {self.version}")
        if "failed" in found:
            self.log.core("ERROR", "update", f"update to {found['failed']} did not take effect", "update.apply_failed")
        if "attempted" not in self.status:
            self._clean_downloads()
        return found

    def _clean_downloads(self) -> None:
        """もう使わない取得済みのファイルを消す。これから使うインストーラー(と取りかけのもの)は残す。"""
        for f in self.dir.glob("core-*"):
            version = f.name.split("-")[1] if f.name.count("-") >= 2 else ""
            if not newer(version, self.version):
                f.unlink(missing_ok=True)

    def prune(self, plan: CorePlan, tools: list[ToolRelease]) -> None:
        """今の計画に無い版のファイル(取りかけを含む)を消す。"""
        keep = [self.tool_file(t).name for t in tools]
        if plan.appliable:
            keep.append(self.file_for(plan).name)
        for pattern in ("core-*", "tool-*"):
            for f in self.dir.glob(pattern):
                if f.name.removesuffix(".part") not in keep:
                    f.unlink(missing_ok=True)

    # ---- フィード ----
    def _serial(self, channel: str) -> int:
        value = (self.status.get("serial") or {}).get(channel, 0)
        return value if isinstance(value, int) else 0

    def fetch_feed(self) -> Feed:
        """取得・検証して保存する。通信の失敗は OSError、使えない中身は FeedError。"""
        channel = self.channel
        if not self.keys:
            raise FeedError("no public keys are built in")
        raw = self._get(self.feed_url.format(channel=channel))
        feed = read_feed(verify(raw, self.keys), channel, self._serial(channel))
        self._write(self.dir / f"feed-{channel}.json", raw)
        self.save_status(serial={**(self.status.get("serial") or {}), channel: feed.serial})
        return feed

    def cached_feed(self, channel: str | None = None) -> Feed | None:
        """前回受け取ったフィード。使うたびに検証する。"""
        channel = channel or self.channel
        try:
            raw = (self.dir / f"feed-{channel}.json").read_bytes()
            return read_feed(verify(raw, self.keys), channel, self._serial(channel))
        except (OSError, FeedError, ImportError):
            return None

    # ---- 期限(§5.1) ----
    def now(self) -> float:
        """サーバーから受け取った時刻が分かればそれを、無ければ PC の時計を使う。"""
        if self._clock is None:
            return time.time()
        return self._clock[0] + time.monotonic() - self._clock[1]

    def last_update(self, feed: Feed | None) -> float | None:
        """最終更新。更新情報の日付と、本体を作った日の新しいほう。どちらも分からなければ None。"""
        known = [feed.published if feed else None, self.built]
        if feed is None:                                 # 系統を変えた直後で、まだ受け取っていない
            known += [f.published for c in CHANNELS if (f := self.cached_feed(c)) is not None]
        return max((t for t in known if t is not None), default=None)

    def expiry(self, feed: Feed | None) -> Expiry:
        return expiry(feed, self.last_update(feed), self.version, self.now())

    def _open(self, url: str, timeout: float, headers: dict | None = None):
        # 版や利用者の情報は送らない(既定の User-Agent には Python の版が入る)
        req = urllib.request.Request(url, headers={"User-Agent": "YuinaVrcTools", "Cache-Control": "no-cache",
                                                   **(headers or {})})
        return urllib.request.urlopen(req, timeout=timeout)

    def _get(self, url: str) -> bytes:
        with self._open(url, FEED_TIMEOUT_SEC) as r:
            raw = r.read(FEED_MAX_BYTES + 1)
            try:
                self._clock = parsedate_to_datetime(r.headers["Date"]).timestamp(), time.monotonic()
            except (TypeError, ValueError):              # Date が無い・読めない
                pass
        if len(raw) > FEED_MAX_BYTES:
            raise FeedError("feed is too large")
        return raw

    # ---- 何をするか ----
    def plan_core(self, feed: Feed | None) -> CorePlan:
        return plan_core(feed, self.version, self.base, self.status)

    def plan_tools(self, feed: Feed | None) -> list[ToolRelease]:
        if feed is None:
            return []
        installed = {}
        for pid, tool in feed.tools.items():
            folder = self.plugins_dir / pid
            if not (folder / "plugin.toml").exists():
                continue
            version = bundled.version_text(folder)
            # ハッシュの計算は重いので、版が新しいものだけ手が加えられていないかを確かめる
            if bundled.version_tuple(tool.version) > bundled.version_tuple(version) and bundled.untouched(folder):
                installed[pid] = version
        return plan_tools(feed, installed, self.version)

    def installed_ids(self) -> set[str]:
        return {d.name for d in self.plugins_dir.iterdir() if d.is_dir()} if self.plugins_dir.exists() else set()

    # ---- 取得 ----
    def file_for(self, plan: CorePlan) -> Path:
        ext = "zip" if plan.kind == "small" else "exe"
        return self.dir / f"core-{plan.release.version}-{plan.package.sha256[:12]}.{ext}"

    def tool_file(self, tool: ToolRelease) -> Path:
        return self.dir / f"tool-{tool.id}-{tool.version}-{tool.package.sha256[:12]}.zip"

    def is_ready(self, plan: CorePlan) -> bool:
        """取得済みか(大きさだけを見る。中身は使う直前に確かめる)。"""
        return self._has(self.file_for(plan), plan.package)

    def tool_ready(self, tool: ToolRelease) -> bool:
        return self._has(self.tool_file(tool), tool.package)

    @staticmethod
    def _has(path: Path, pkg: Package) -> bool:
        try:
            return path.stat().st_size == pkg.size
        except OSError:
            return False

    def download(self, pkg: Package, dest: Path, progress=None, cancelled=None, deadline: float | None = None) -> Path:
        """`.part` へ取得し、大きさと sha256 を確かめてから名前を変える。途中まで取れていれば続きから取る。"""
        if dest.exists():
            if dest.stat().st_size == pkg.size and sha256_of(dest) == pkg.sha256:
                return dest
            dest.unlink()
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        have = part.stat().st_size if part.exists() else 0
        if have > pkg.size:
            part.unlink()
            have = 0
        try:
            if have < pkg.size:
                self._fetch(pkg, part, have, progress, cancelled, deadline)
        except (OSError, urllib.error.URLError, ValueError) as e:
            raise UpdateError("update.download_failed", repr(e)) from e
        except Exception as e:
            if type(e).__module__ == "http.client":      # 途中で切れた(IncompleteRead など)
                raise UpdateError("update.download_failed", repr(e)) from e
            raise
        if not part.exists() or part.stat().st_size != pkg.size or sha256_of(part) != pkg.sha256:
            part.unlink(missing_ok=True)
            raise UpdateError("update.verify_failed", dest.name)
        os.replace(part, dest)
        return dest

    def _fetch(self, pkg: Package, part: Path, have: int, progress, cancelled, deadline) -> None:
        with self._open(pkg.url, READ_TIMEOUT_SEC, {"Range": f"bytes={have}-"} if have else None) as r:
            if have and r.status != 206:                 # 続きから送ってもらえなければ最初から
                have = 0
            with open(part, "ab" if have else "wb") as f:
                while block := r.read1(CHUNK):
                    if cancelled is not None and cancelled():
                        raise Cancelled()
                    if deadline is not None and time.monotonic() > deadline:
                        raise Cancelled()
                    have += len(block)
                    if have > pkg.size:
                        break                            # 宣言より大きい。続きを読まず、検証で落とす
                    f.write(block)
                    if progress is not None:
                        progress(have, pkg.size)
                else:
                    return
        part.unlink(missing_ok=True)

    # ---- 本体の適用 ----
    def fetch_core(self, plan: CorePlan, progress=None, cancelled=None, deadline: float | None = None) -> Path:
        """使える状態まで用意する。小さい更新は app.new\\ への展開まで。"""
        path = self.download(plan.package, self.file_for(plan), progress, cancelled, deadline)
        if plan.kind == "small":
            self._stage_code(plan, path)
        return path

    def _stage_code(self, plan: CorePlan, archive: Path) -> None:
        new = self.root / NEW_DIR
        try:
            if new.exists():
                shutil.rmtree(new)
            extract_zip(archive, new)
            info = json.loads((new / "version.json").read_text(encoding="utf-8"))
            ok = (info.get("version") == plan.release.version and info.get("base") == plan.release.base
                  and (new / "core" / "main.py").exists())
        except UpdateError:
            shutil.rmtree(new, ignore_errors=True)
            raise
        except (OSError, ValueError, zipfile.BadZipFile) as e:
            shutil.rmtree(new, ignore_errors=True)
            raise UpdateError("update.apply_failed", repr(e)) from e
        if not ok:
            shutil.rmtree(new, ignore_errors=True)
            raise UpdateError("update.verify_failed", "version.json in the archive does not match the feed")

    def finish_core(self, plan: CorePlan) -> None:
        """控えを取り、入れ替え役を起動する。呼んだあと本体はすぐに終了すること。全ツールを止めてから呼ぶ。"""
        path = self.file_for(plan)
        if plan.kind == "large" and sha256_of(path) != plan.package.sha256:
            path.unlink(missing_ok=True)
            raise UpdateError("update.verify_failed", path.name)
        self.backup()
        try:
            self.save_status(attempted=plan.release.version, attempt_reported=None)
        except OSError as e:                             # 書けないまま進めると、失敗を起動のたびに繰り返しうる
            raise UpdateError("update.apply_failed", repr(e)) from e
        if plan.kind == "small":
            argv = [str(self.root / LAUNCHER), "--apply-update", "--wait-pid", str(os.getpid())]
        else:
            argv = [str(path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/WAITPID={os.getpid()}",
                    f"/DIR={self.root}"]
        self.log.core("INFO", "update", f"applying {plan.kind} update {self.version} -> {plan.release.version}")
        try:
            self._spawn(argv)
        except OSError as e:
            self.save_status(attempted=None)
            raise UpdateError("update.apply_failed", repr(e)) from e

    def _spawn(self, argv: list[str]) -> None:
        subprocess.Popen(argv, cwd=str(self.root), creationflags=DETACHED_PROCESS, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def restart_after_failure(self, msg_id: str) -> None:
        """終了間際に適用できなくなったとき。今の版で起動し直し、次の起動で理由を知らせる。"""
        try:
            self.save_status(notice=msg_id)
            self._spawn([str(self.root / LAUNCHER), "--wait-pid", str(os.getpid())])
        except OSError as e:
            self.log.core("ERROR", "update", f"could not restart: {e}")

    # ---- 設定の控え ----
    def backup(self) -> Path:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = paths.BACKUP_DIR / f"{self.version}-{stamp}"
        tmp = dest.with_name(dest.name + ".tmp")
        try:
            for leftover in paths.BACKUP_DIR.glob("*.tmp"):
                shutil.rmtree(leftover, ignore_errors=True)
            tmp.mkdir(parents=True)
            if paths.STATE_FILE.exists():
                shutil.copy2(paths.STATE_FILE, tmp / paths.STATE_FILE.name)
            data = paths.ROAMING / "plugin_data"
            if data.exists():
                shutil.copytree(data, tmp / "plugin_data")
            tmp.rename(dest)
        except OSError as e:
            shutil.rmtree(tmp, ignore_errors=True)
            raise UpdateError("update.backup_failed", str(e)) from e
        for old in paths.backups()[BACKUP_KEEP:]:
            shutil.rmtree(old, ignore_errors=True)
        return dest

    # ---- ツール ----
    def fetch_tool(self, tool: ToolRelease, progress=None, cancelled=None, deadline: float | None = None) -> Path:
        """取得・展開・検証まで行い、展開先を返す。"""
        archive = self.tool_file(tool)
        self.download(tool.package, archive, progress, cancelled, deadline)
        staged = self.dir / "staged" / tool.id
        shutil.rmtree(staged, ignore_errors=True)
        try:
            staged.mkdir(parents=True)
            extract_zip(archive, staged)
            if bundled.id_of(staged) != tool.id or bundled.version_text(staged) != tool.version:
                raise UpdateError("update.verify_failed", f"plugin.toml of '{tool.id}' does not match the feed")
        except UpdateError:
            shutil.rmtree(staged, ignore_errors=True)
            raise
        except (OSError, zipfile.BadZipFile) as e:
            shutil.rmtree(staged, ignore_errors=True)
            raise UpdateError("update.apply_failed", repr(e)) from e
        finally:
            archive.unlink(missing_ok=True)
        return staged

    def install_tool(self, tool: ToolRelease, staged: Path, restore: bool = False) -> None:
        """入れ替える。止めてから呼ぶ。失敗したら旧版のまま UpdateError。restore は、手を加えた分も消して戻すとき。"""
        dest = self.plugins_dir / tool.id
        try:
            if dest.exists() and not restore and not bundled.untouched(dest):
                raise UpdateError("update.apply_failed", f"'{tool.id}' has been changed")
            bundled.place(staged, dest, source="feed")
        except OSError as e:
            raise UpdateError("update.apply_failed", repr(e)) from e
        finally:
            shutil.rmtree(staged, ignore_errors=True)
        self.log.core("INFO", "update", f"installed '{tool.id}' {tool.version} from the feed")
