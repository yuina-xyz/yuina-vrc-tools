"""更新の判定(doc_v2/core/16_updater.md、形式は doc_v2/build/06_update_feed.md)。

通信・画面・ファイルに触れない関数だけを置く。ここにあるものはテストで確かめる。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field

from .manifest import ID_RE, api_supported

FORMAT = 1
CHANNELS = ("stable", "preview", "dev")
NEWS_MAX = 20
BASE_TAG = "en-GB"
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class FeedError(Exception):
    """使えないフィード。unsupported は、中身の世代が新しすぎて読めないとき。"""

    def __init__(self, text: str, unsupported: bool = False) -> None:
        super().__init__(text)
        self.unsupported = unsupported


def parse_version(text) -> tuple[int, int, int] | None:
    m = _VERSION.fullmatch(text) if isinstance(text, str) else None
    return tuple(int(x) for x in m.groups()) if m else None


def newer(a, b) -> bool:
    """a が b より新しいか。どちらかが読めなければ False(読めない版を理由に動かない)。"""
    va, vb = parse_version(a), parse_version(b)
    return va is not None and vb is not None and va > vb


# ---- フィードの検証と読み取り -------------------------------------------------
def verify(raw: bytes, keys: dict[str, str]) -> dict:
    """署名を確かめてから中身を読む。keys は {名前: Ed25519 公開鍵の base64}。"""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        outer = json.loads(raw.decode("utf-8"))
        name, payload = outer["key"], base64.b64decode(outer["payload"], validate=True)
        sig = base64.b64decode(outer["sig"], validate=True)
        key = Ed25519PublicKey.from_public_bytes(base64.b64decode(keys[name], validate=True))
    except (ValueError, KeyError, TypeError, binascii.Error) as e:
        raise FeedError(f"malformed envelope or unknown key: {e!r}") from e
    try:
        key.verify(sig, payload)
    except InvalidSignature as e:
        raise FeedError("signature does not match") from e
    try:
        data = json.loads(payload.decode("utf-8"))
    except ValueError as e:
        raise FeedError(f"payload is not JSON: {e}") from e
    if not isinstance(data, dict):
        raise FeedError("payload is not an object")
    return data


@dataclass(frozen=True)
class Package:
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class CoreRelease:
    version: str
    base: str
    code: Package
    installer: Package
    notes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ToolRelease:
    id: str
    version: str
    min_core: str
    package: Package
    name: dict = field(default_factory=dict)
    summary: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Feed:
    channel: str
    serial: int
    core: CoreRelease
    tools: dict[str, ToolRelease]
    blocked: tuple
    news: tuple


def _texts(value) -> dict:
    """言語ごとの文。`en-GB` が無ければ空(出さない)。"""
    if not isinstance(value, dict) or not isinstance(value.get(BASE_TAG), str):
        return {}
    return {k: v for k, v in value.items() if isinstance(v, str)}


def _package(d) -> Package:
    if not isinstance(d, dict):
        raise FeedError("package is not an object")
    url, size, sha = d.get("url"), d.get("size"), d.get("sha256")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise FeedError(f"package url must be https: {url!r}")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise FeedError(f"bad package size: {size!r}")
    if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
        raise FeedError(f"bad sha256: {sha!r}")
    return Package(url, size, sha)


def _tool(d) -> ToolRelease | None:
    """読めないツールは飛ばす(1つの間違いで本体の更新まで止めない)。"""
    if not isinstance(d, dict):
        return None
    pid, version, min_core = d.get("id"), d.get("version"), d.get("min_core", "0.0.0")
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid):
        return None                                   # フォルダ名に使うので、形の違う id は受け付けない
    if parse_version(version) is None or parse_version(min_core) is None or not api_supported(d.get("api_version")):
        return None
    try:
        pkg = _package(d)
    except FeedError:
        return None
    return ToolRelease(pid, version, min_core, pkg, _texts(d.get("name")), _texts(d.get("summary")),
                       _texts(d.get("notes")))


def read_feed(data: dict, channel: str, last_serial: int = 0) -> Feed:
    """検証済みの中身を読む。使えなければ FeedError。知らない項目は無視する。"""
    if data.get("format") != FORMAT:
        raise FeedError(f"unsupported feed format: {data.get('format')!r}", unsupported=True)
    if data.get("channel") != channel:
        raise FeedError(f"channel is {data.get('channel')!r}, expected {channel!r}")
    serial = data.get("serial")
    if isinstance(serial, bool) or not isinstance(serial, int) or serial < last_serial:
        raise FeedError(f"serial {serial!r} is older than {last_serial}")
    c = data.get("core")
    if not isinstance(c, dict) or parse_version(c.get("version")) is None:
        raise FeedError("core is missing or has no valid version")
    if not isinstance(c.get("base"), str) or not c["base"]:
        raise FeedError("core.base is missing")
    core = CoreRelease(c["version"], c["base"], _package(c.get("code")), _package(c.get("installer")),
                       _texts(c.get("notes")))

    def rows(key):
        value = data.get(key)
        return value if isinstance(value, list) else []
    tools = {t.id: t for t in map(_tool, rows("tools")) if t is not None}
    blocked = tuple(b for b in rows("blocked") if isinstance(b, dict) and isinstance(b.get("id"), str)
                    and parse_version(b.get("min")) and parse_version(b.get("max")))
    news = tuple({"date": str(n.get("date", "")), "title": _texts(n["title"]), "body": _texts(n.get("body"))}
                 for n in rows("news") if isinstance(n, dict) and _texts(n.get("title")))[:NEWS_MAX]
    return Feed(channel, serial, core, tools, blocked, news)


def blocked_reason(feed: Feed | None, target: str, version: str) -> dict | None:
    """使用停止なら理由の文(言語ごとの表。空のことがある)、そうでなければ None。両端を含む。"""
    v = parse_version(version)
    if feed is None or v is None:
        return None
    for b in feed.blocked:
        if b["id"] == target and parse_version(b["min"]) <= v <= parse_version(b["max"]):
            return _texts(b.get("reason"))
    return None


# ---- 起動の記録 ---------------------------------------------------------------
def on_start(status: dict, version: str) -> tuple[dict, dict]:
    """起動した版を記録に反映する。(新しい記録, 分かったこと) を返す(16_updater.md §4.2・§6)。

    分かったこと: updated_from = 自動で上がる前の版 / failed = 入れ替えたのに上がらなかった版
    """
    s, found = dict(status), {}
    last, attempted = s.get("last_run"), s.get("attempted")
    if attempted:
        if not newer(attempted, version):             # 目当ての版か、それより新しい版で起動できた
            s.pop("attempted", None)
            s.pop("attempt_reported", None)
            if newer(version, last):
                found["updated_from"] = last
        elif not s.get("attempt_reported"):
            found["failed"] = attempted
            s["attempt_reported"] = True              # 知らせるのは1回だけ
    if newer(last, version):                          # 手で前の版へ戻した
        s["hold"] = last
        s.pop("attempted", None)
        found.pop("failed", None)
    elif s.get("hold") and not newer(s["hold"], version):
        s.pop("hold", None)
    s["last_run"] = version
    return s, found


# ---- 何をするか ---------------------------------------------------------------
@dataclass(frozen=True)
class CorePlan:
    kind: str            # "none" | "small" | "large"
    automatic: bool      # 自動で進めてよいか(False なら印だけ出す)
    release: CoreRelease | None = None

    @property
    def package(self) -> Package | None:
        if self.release is None:
            return None
        return self.release.code if self.kind == "small" else self.release.installer


def plan_core(feed: Feed | None, version: str, base: str, status: dict) -> CorePlan:
    """本体の更新があるか、大小どちらか、自動で進めてよいか。VRChat の起動中かどうかは呼ぶ側で見る。"""
    if feed is None or not newer(feed.core.version, version) or blocked_reason(feed, "core", feed.core.version) is not None:
        return CorePlan("none", False)
    kind = "small" if base and feed.core.base == base else "large"
    held = bool(status.get("hold")) and not newer(feed.core.version, status["hold"])
    failed = status.get("attempted") == feed.core.version
    return CorePlan(kind, not held and not failed, feed.core)


def plan_tools(feed: Feed | None, installed: dict[str, str], core_version: str) -> list[ToolRelease]:
    """更新するツール。installed は {id: 版} で、手が加えられていない、更新してよいものだけを渡す。"""
    if feed is None:
        return []
    return [t for pid, t in sorted(feed.tools.items())
            if pid in installed and newer(t.version, installed[pid]) and usable(t, feed, core_version)]


def usable(tool: ToolRelease, feed: Feed, core_version: str) -> bool:
    return not newer(tool.min_core, core_version) and blocked_reason(feed, tool.id, tool.version) is None
