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
from .manifest import is_custom
from .update_rules import (CHANNELS, DEV_CHANNEL, CoreRelease, CorePlan, Expiry, Feed, FeedError, Handover, Package,
                           ToolRelease, blocked_reason, expiry, held, is_old, newer, old_state, on_start, parse_time, plan_back,
                           plan_core, plan_handover, plan_switch, plan_tools, read_feed, verify, with_kept)

FEED_URL = "https://yuina-xyz.github.io/yuina-vrc-tools/feed/v1/{channel}.json"
DOWNLOAD_PAGE = "https://yuina-xyz.github.io/yuina-vrc-tools/"
FEED_TIMEOUT_SEC = 5
READ_TIMEOUT_SEC = 10
FEED_MAX_BYTES = 2_000_000
BACKUP_KEEP = 3
CHUNK = 64 * 1024
LAUNCHER = "YuinaVrcTools.exe"
CODE_DIR, NEW_DIR = "app", "app.new"
HANDOVER_DIR = "_handover"           # 引き継いだツールが受け取る、元のツールの設定の写し(plugin/13_handover.md)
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
        notice = self.status.pop("notice", None)       # 前回の終了間際に決まったこと(finish_core の失敗など)
        if notice:
            found["notice"] = notice
        if "updated_from" in found:
            self.log.core("INFO", "update", f"updated from {found['updated_from']} to {self.version}")
        if "switched_from" in found:
            self.log.core("INFO", "update", f"switched from {found['switched_from']} to {self.version}")
        reverted = self.status.pop("revert_state", None)
        if "failed" in found and reverted:               # 替わらなかったので、戻した設定も元に戻す
            try:
                self._put_state(paths.BACKUP_DIR / reverted / paths.STATE_FILE.name, keep=False)
                found["state_reverted"] = True
            except (OSError, ValueError) as e:
                self.log.core("ERROR", "update", f"could not put the settings back: {e}")
        if "failed" in found:
            self.log.core("ERROR", "update", f"update to {found['failed']} did not take effect", "update.apply_failed")
        try:
            self.save_status()
        except OSError as e:
            self.log.core("WARN", "update", f"could not write status.json: {e}")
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
        return self._with_kept(self._fetch_channel(self.channel), fetch=True)

    def _with_kept(self, feed: Feed, fetch: bool) -> Feed:
        """今の系統で配っていないツールが入っていれば、別の系統の情報を足す。取れなければ、前に受け取ったものを使う。"""
        if feed.channel == DEV_CHANNEL:
            return feed
        lost = {p for p in self.installed_ids() if p not in feed.tools and p not in feed.retired
                and p not in feed.gone and not is_custom(p)}
        for channel in CHANNELS:
            if not lost or channel in (feed.channel, DEV_CHANNEL):
                continue
            other = self._read_cached(channel)
            if fetch and (other is None or lost & (other.tools.keys() | other.gone)):
                try:
                    other = self._fetch_channel(channel)
                except (OSError, FeedError) as e:
                    self.log.core("INFO", "update", f"could not check '{channel}' for the kept tools: {e!r}")
            if other is not None:
                feed = with_kept(feed, other, lost)
        return feed

    def _fetch_channel(self, channel: str) -> Feed:
        if not self.keys:
            raise FeedError("no public keys are built in")
        raw = self._get(self.feed_url.format(channel=channel))
        feed = read_feed(verify(raw, self.keys), channel, self._serial(channel))
        self._write(self.dir / f"feed-{channel}.json", raw)
        self.save_status(serial={**(self.status.get("serial") or {}), channel: feed.serial})
        return feed

    def cached_feed(self, channel: str | None = None) -> Feed | None:
        """前回受け取ったフィード。使うたびに検証する。系統を指定しなければ、今の系統に残したツールの情報を足したもの。"""
        if channel is not None:
            return self._read_cached(channel)
        feed = self._read_cached(self.channel)
        return self._with_kept(feed, fetch=False) if feed is not None else None

    def _read_cached(self, channel: str) -> Feed | None:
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

    # ---- 古い版の固定(§6) ----
    @property
    def allow_old(self) -> bool:
        return self.status.get("allow_old") is True

    def set_allow_old(self, on: bool) -> None:
        self.save_status(allow_old=True if on else None)

    @property
    def pins(self) -> dict[str, str]:
        pins = self.status.get("pins")
        return dict(pins) if isinstance(pins, dict) else {}

    def set_pin(self, target: str, version: str | None) -> None:
        pins = {k: v for k, v in self.pins.items() if k != target}
        if version is not None:
            pins[target] = version
        self.save_status(pins=pins or None)

    def installed_version(self, target: str) -> str:
        return self.version if target == "core" else bundled.version_text(self.plugins_dir / target)

    def check_pins(self, feed: Feed | None) -> list[str]:
        """効かなくなった固定を外す。期限か使用停止で外したものを返す(このあと最新に上げる)。"""
        over, pins = [], self.pins
        for target, version in self.pins.items():
            if self.installed_version(target) != version:    # 手で入れ替えた・削除した
                del pins[target]
            elif old_state(feed, target, version, self.now()).state == "stop" or blocked_reason(feed, target, version) is not None:
                del pins[target]
                over.append(target)
        for h in feed.handovers if feed is not None else ():     # 一緒に戻したものは、一緒に引き継ぐ(§4.5)
            if any(p in over for p in h.ids) and h.waiting(self.installed_tools(feed)):
                both = [p for p in h.ids if p in pins]
                over += both
                for p in both:
                    del pins[p]
        if pins != self.pins:
            self.save_status(pins=pins or None)
        return over

    def old_pins(self, feed: Feed | None) -> list[tuple[str, str, Expiry]]:
        """固定している古い版の (対象, 版, 期限)。更新情報が無ければ、固定しているものはすべて古いとみなす。"""
        return [(t, v, old_state(feed, t, v, self.now())) for t, v in sorted(self.pins.items(), key=lambda x: (x[0] != "core", x[0]))
                if feed is None or is_old(feed, t, v)]

    def tool_block(self, feed: Feed | None, pid: str, version: str) -> tuple[str, dict] | None:
        """起動させないツールの (文言の ID, 理由の表)。使用停止・古い版の期限切れ・配布を終えて日がたったもの。"""
        reason = blocked_reason(feed, pid, version)
        if reason is not None:
            return "update.tool_blocked", reason
        ex = old_state(feed, pid, version, self.now())
        if ex.state != "stop":
            return None
        return ("update.tool_retired", feed.retired[pid][1]) if ex.reason == "retired" else ("update.tool_expired", {})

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

    def plan_switch(self, release: CoreRelease) -> CorePlan:
        return plan_switch(release, self.base)

    def plan_tools(self, feed: Feed | None) -> list[ToolRelease]:
        if feed is None:
            return []
        installed, pins, wait = {}, self.pins, held(feed, self.installed_tools(feed))
        for pid, tool in feed.tools.items():
            folder = self.plugins_dir / pid
            if pid in pins or pid in wait or not (folder / "plugin.toml").exists():
                continue
            version = bundled.version_text(folder)
            # ハッシュの計算は重いので、版が新しいものだけ手が加えられていないかを確かめる
            if bundled.version_tuple(tool.version) > bundled.version_tuple(version) and bundled.untouched(folder):
                installed[pid] = version
        return plan_tools(feed, installed, self.version)

    def installed_ids(self) -> set[str]:
        return {d.name for d in self.plugins_dir.iterdir() if d.is_dir()} if self.plugins_dir.exists() else set()

    def installed_tools(self, feed: Feed | None) -> dict[str, str]:
        """引き継ぎに関わるツールのうち、入っているものの {id: 版}。"""
        ids = {p for h in (feed.handovers if feed else ()) for p in h.ids}
        return {p: self.installed_version(p) for p in ids if (self.plugins_dir / p / "plugin.toml").exists()}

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

    def finish_core(self, plan: CorePlan, pin: bool = False, settings: Path | None = None) -> None:
        """控えを取り、入れ替え役を起動する。呼んだあと本体はすぐに終了すること。全ツールを止めてから呼ぶ。

        pin は、入れた版に固定するか(しなければ固定を外す)。settings は、一緒に戻す state.json の控え。
        """
        path = self.file_for(plan)
        if plan.kind == "large" and sha256_of(path) != plan.package.sha256:
            path.unlink(missing_ok=True)
            raise UpdateError("update.verify_failed", path.name)
        saved = self.backup()
        before = self.status.get("pins")
        pins = {k: v for k, v in self.pins.items() if k != "core"}
        if pin:
            pins["core"] = plan.release.version
        try:
            self.save_status(attempted=plan.release.version, attempt_from=self.version, attempt_reported=None,
                             pins=pins or None, revert_state=saved.name if settings is not None else None)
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
            self.save_status(attempted=None, attempt_from=None, pins=before, revert_state=None)
            raise UpdateError("update.apply_failed", repr(e)) from e
        if settings is not None:                         # 入れ替え役は本体の終了を待つので、先に書いても困らない
            try:
                self._put_state(settings, keep=True)
            except (OSError, ValueError) as e:           # 今の設定のまま替わる
                self.log.core("ERROR", "update", f"could not restore the old settings: {e}")

    def _spawn(self, argv: list[str]) -> None:
        subprocess.Popen(argv, cwd=str(self.root), creationflags=DETACHED_PROCESS, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def restart(self, notice: str | None = None) -> None:
        """今の版で起動し直す。notice は、次の起動で知らせる理由(終了間際に適用できなくなったとき)。"""
        try:
            self.save_status(notice=notice)
            if paths.installed():                        # 開発環境では、呼んだ側(tools\\try_handover.py)が起動し直す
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
        self._prune_backups()
        return dest

    def _prune_backups(self) -> None:
        """新しい順に BACKUP_KEEP 個はすべて残す。それより古いものは、選べる版の最後の1つの state.json だけを残す。"""
        feed = self.cached_feed()
        past = {r.version for r in feed.past.get("core", ())} if feed is not None else set()
        seen: set[str] = set()
        for i, d in enumerate(paths.backups()):
            version = d.name.split("-", 1)[0]
            if i >= BACKUP_KEEP:
                shutil.rmtree(d / "plugin_data" if version in past - seen else d, ignore_errors=True)
            seen.add(version)

    def core_settings(self, version: str) -> Path | None:
        """その版を使っていた頃の state.json の控え。"""
        for d in paths.backups():
            f = d / paths.STATE_FILE.name
            if d.name.split("-", 1)[0] == version and f.exists():
                return f
        return None

    def _put_state(self, src: Path, keep: bool) -> None:
        """控えの state.json を今の設定にする。keep なら、戻すと困る項目(系統・既読・カスタムツールの許可)は今のものを使う。"""
        data = json.loads(src.read_text(encoding="utf-8"))
        if keep and paths.STATE_FILE.exists():
            now = json.loads(paths.STATE_FILE.read_text(encoding="utf-8"))
            for key in ("update", "news", "custom_tools"):
                data.pop(key, None)
                if key in now:
                    data[key] = now[key]
        self._write(paths.STATE_FILE, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))

    def backup_tool(self, pid: str) -> None:
        """ツールの設定を、版ごとに1つ控える。止めてから呼ぶ。"""
        dest, data = paths.tool_backup(pid, self.installed_version(pid)), paths.data_dir(pid)
        tmp = dest.with_name(dest.name + ".tmp")
        try:
            shutil.rmtree(tmp, ignore_errors=True)
            if data.exists():
                shutil.copytree(data, tmp)
            else:
                tmp.mkdir(parents=True)
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
        except OSError as e:
            shutil.rmtree(tmp, ignore_errors=True)
            raise UpdateError("update.backup_failed", str(e)) from e

    def tool_settings(self, pid: str, version: str) -> Path | None:
        d = paths.tool_backup(pid, version)
        return d if version and d.is_dir() else None

    def prune_tool_backups(self, feed: Feed | None) -> None:
        """期限が切れて選べなくなった版の控えを消す。"""
        root = paths.BACKUP_DIR / "tools"
        for d in root.glob("*/*") if feed is not None and root.exists() else ():
            if d.parent.name not in feed.retired and old_state(feed, d.parent.name, d.name, self.now()).state == "stop":
                shutil.rmtree(d, ignore_errors=True)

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

    def install_tool(self, tool: ToolRelease, staged: Path, restore: bool = False, settings: Path | None = None) -> None:
        """入れ替える。止めてから呼ぶ。失敗したら旧版のまま UpdateError。

        restore は、手を加えた分も消して戻すとき。settings は、一緒に戻す設定の控え(tool_settings)。
        """
        dest, data = self.plugins_dir / tool.id, paths.data_dir(tool.id)
        fresh, old = data.with_name(data.name + ".new"), data.with_name(data.name + ".old")
        try:
            if dest.exists() and not restore and not bundled.untouched(dest):
                raise UpdateError("update.apply_failed", f"'{tool.id}' has been changed")
            if settings is not None:                     # 入れ替える前に、写しをそろえておく
                shutil.rmtree(fresh, ignore_errors=True)
                shutil.copytree(settings, fresh)
            if dest.exists() and not restore:
                self.backup_tool(tool.id)
            if settings is not None:
                shutil.rmtree(old, ignore_errors=True)
                if data.exists():
                    data.rename(old)
                fresh.rename(data)
            try:
                bundled.place(staged, dest, source="feed")
            except OSError:
                if settings is not None:                 # ツールが元のままなら、設定も元のままにする
                    shutil.rmtree(data, ignore_errors=True)
                    if old.exists():
                        old.rename(data)
                raise
            shutil.rmtree(old, ignore_errors=True)
        except OSError as e:
            raise UpdateError("update.apply_failed", repr(e)) from e
        finally:
            shutil.rmtree(staged, ignore_errors=True)
            shutil.rmtree(fresh, ignore_errors=True)
        self.log.core("INFO", "update", f"installed '{tool.id}' {tool.version} from the feed")

    # ---- 引き継ぎ(§4.5) ----
    # 入れ替えも、元へ戻すのも、起動したとき(どのツールも動いていないうち)だけに行う
    @property
    def handed(self) -> dict[str, dict]:
        """引き継いだ記録。{Handover.key: {"before": 引き継ぐ前の {id: 版}, "waiting": まだ一度も動いていないもの}}"""
        found = self.status.get("handed")
        return {k: v for k, v in found.items() if isinstance(v, dict) and isinstance(v.get("before"), dict)} if isinstance(
            found, dict) else {}

    def _set_handed(self, key: str, record: dict | None, **changes) -> None:
        rows = {k: v for k, v in self.handed.items() if k != key}
        if record is not None:
            rows[key] = record
        self.save_status(handed=rows or None, **changes)

    def _aside(self, h: Handover) -> Path:
        """引き継ぐ前のツールを、新しいツールが一度動くまで残しておく場所。"""
        return self.dir / "handed" / h.key

    def plan_handover(self, feed: Feed, h: Handover) -> list[ToolRelease] | None:
        have = self.installed_tools(feed)
        tools = plan_handover(h, feed, have, self.pins, self.version)
        # 手を加えたツールは、更新と同じく触らない
        if tools is None or not all(bundled.untouched(self.plugins_dir / p)
                                    for p in {*h.waiting(have), *(t.id for t in tools if t.id in have)}):
            return None
        return tools

    def hand_over(self, feed: Feed, h: Handover, staged: dict[str, Path]) -> None:
        """引き継ぐ。staged は、入れるツールの展開先。失敗したら元のまま UpdateError。"""
        have, new = self.installed_tools(feed), {p: bundled.version_text(d) for p, d in staged.items()}
        sources = h.waiting(have)
        given = []
        try:
            for pid in {*sources, *(p for p in new if p in have)}:
                self.backup_tool(pid)
            for pid in h.to:                             # 切り出しで残るツールは、自分の設定をそのまま使う
                rows = [s for s in sources if s != pid]
                if not rows or pid in sources:
                    continue
                dest = paths.data_dir(pid) / HANDOVER_DIR
                given.append(dest)
                shutil.rmtree(dest, ignore_errors=True)
                for s in rows:
                    if paths.data_dir(s).exists():
                        shutil.copytree(paths.data_dir(s), dest / s)
                    else:
                        (dest / s).mkdir(parents=True)   # 設定が無くても、使っていたことは伝わるようにする
            self._exchange(staged, [p for p in h.gone if p in have], self._aside(h))
        except (OSError, UpdateError) as e:
            for dest in given:
                shutil.rmtree(dest, ignore_errors=True)
            if isinstance(e, UpdateError):
                raise
            raise UpdateError("update.apply_failed", repr(e)) from e
        before = {p: have[p] for p in h.ids if p in have}
        try:
            self._set_handed(h.key, {"before": before, "waiting": sorted(h.to)})
        except OSError as e:                             # 記録が無くても使える。元へ戻すときは取り直す
            self.log.core("WARN", "update", f"could not record the handover: {e}")
        self.log.core("INFO", "update", f"handed over {', '.join(before)} to {', '.join(h.to)}")

    def _exchange(self, put: dict[str, Path], remove: list[str], aside: Path | None) -> None:
        """いくつものツールをまとめて入れ替える。1つでも失敗したら、全部を元に戻して OSError。

        aside は、入れ替える前のツールを残しておく場所。None なら残さない。
        """
        work, done = self.dir / "exchange", []
        old = [p for p in {*put, *remove} if (self.plugins_dir / p).exists()]
        shutil.rmtree(work, ignore_errors=True)
        try:
            work.mkdir(parents=True)
            for pid in old:                              # 先に写しをそろえる。足りなければ、何も変えずに終わる
                shutil.copytree(self.plugins_dir / pid, work / pid)
            for pid, folder in put.items():
                done.append(pid)
                bundled.place(folder, self.plugins_dir / pid, source="feed")
            for pid in remove:
                if pid in old:
                    done.append(pid)
                    gone = self.plugins_dir / f"{pid}.old"
                    shutil.rmtree(gone, ignore_errors=True)
                    (self.plugins_dir / pid).rename(gone)
            if aside is not None:
                shutil.rmtree(aside, ignore_errors=True)
                aside.parent.mkdir(parents=True, exist_ok=True)
                work.rename(aside)
        except OSError:
            for pid in done:
                self._put_back(pid, work / pid if pid in old else None)
            raise
        finally:
            shutil.rmtree(work, ignore_errors=True)
        for pid in remove:
            shutil.rmtree(self.plugins_dir / f"{pid}.old", ignore_errors=True)

    def _put_back(self, pid: str, saved: Path | None) -> None:
        dest = self.plugins_dir / pid
        try:
            if saved is None:
                shutil.rmtree(dest)
            else:
                record = bundled.read_record(saved)
                bundled.place(saved, dest, source=record[1] if record else "feed")
                shutil.rmtree(self.plugins_dir / f"{pid}.old", ignore_errors=True)
        except OSError as e:
            self.log.core("ERROR", "update", f"could not put '{pid}' back: {e}")

    def tools_ran(self, running: set[str]) -> list[str]:
        """動いたツールを記録する。引き継いだ先がすべて一度動いたら、残しておいた元のツールを片付けてよい。その id を返す。"""
        out = []
        for key, record in self.handed.items():
            left = [p for p in record.get("waiting", []) if p not in running]
            if left == record.get("waiting", []):
                continue
            self._set_handed(key, {**record, "waiting": left})
            if not left:
                out += [p for p in record["before"] if p not in key.partition("=")[2].split(",")]
        return out

    def prune_handed(self, feed: Feed | None) -> None:
        """期限が切れて戻せなくなった、元のツールのフォルダを消す。"""
        for key, record in self.handed.items() if feed is not None else ():
            if all(old_state(feed, p, v, self.now()).state == "stop" for p, v in record["before"].items()):
                shutil.rmtree(self.dir / "handed" / key, ignore_errors=True)

    def clean_handed(self, ids: list[str]) -> None:
        """役目を終えた元のツールの、残しておいたフォルダ・依存・キャッシュを消す。設定は消さない。"""
        for key, record in self.handed.items():
            if not record.get("waiting"):
                shutil.rmtree(self.dir / "handed" / key, ignore_errors=True)
        for pid in ids:
            if not (self.plugins_dir / pid).exists():
                shutil.rmtree(paths.venv_dir(pid), ignore_errors=True)
                shutil.rmtree(paths.cache_dir(pid), ignore_errors=True)

    def plan_back(self, feed: Feed, h: Handover) -> dict[str, ToolRelease | None] | None:
        before, aside = (self.handed.get(h.key) or {}).get("before"), self._aside(h)
        local = {p: bundled.version_text(aside / p) for p in before or {} if (aside / p / "plugin.toml").exists()}
        return plan_back(h, feed, before, local, self.installed_tools(feed), self.version, self.now())

    def hand_back(self, feed: Feed, h: Handover, staged: dict[str, Path]) -> None:
        """引き継ぐ前の組み合わせへ戻し、その版に固定する。staged に無いものは、手元に残してあるものを使う。"""
        have, aside = self.installed_tools(feed), self._aside(h)
        ids = list(self.plan_back(feed, h) or staged)
        put = {p: staged.get(p, aside / p) for p in ids}
        pins = {**{k: v for k, v in self.pins.items() if k not in h.ids}, **{p: bundled.version_text(d) for p, d in put.items()}}
        try:
            for pid in h.to:
                if pid in have:
                    self.backup_tool(pid)
            self._exchange(put, [p for p in h.to if p in have and p not in put], None)
            self._set_handed(h.key, None, pins=pins)
        except OSError as e:
            raise UpdateError("update.apply_failed", repr(e)) from e
        for pid in h.to:
            shutil.rmtree(paths.data_dir(pid) / HANDOVER_DIR, ignore_errors=True)
            if pid in put and (saved := self.tool_settings(pid, pins[pid])) is not None:     # 前からあったものは、その頃の設定へ
                self._swap_data(pid, saved)
        shutil.rmtree(aside, ignore_errors=True)
        self.log.core("INFO", "update", "went back to " + ", ".join(f"{p} {pins[p]}" for p in put))

    def _swap_data(self, pid: str, saved: Path) -> None:
        """設定を控えのものにする。できなければ、今の設定のまま使う。"""
        data = paths.data_dir(pid)
        fresh, old = data.with_name(data.name + ".new"), data.with_name(data.name + ".old")
        try:
            for d in (fresh, old):
                shutil.rmtree(d, ignore_errors=True)
            shutil.copytree(saved, fresh)
            if data.exists():
                data.rename(old)
            try:
                fresh.rename(data)
            except OSError:
                if old.exists():
                    old.rename(data)
                raise
        except OSError as e:
            self.log.core("ERROR", "update", f"could not restore the settings of '{pid}': {e}")
        finally:
            for d in (fresh, old):
                shutil.rmtree(d, ignore_errors=True)
