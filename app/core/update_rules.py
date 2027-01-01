"""更新の判定(doc_v2/core/16_updater.md、形式は doc_v2/build/06_update_feed.md)。

通信・画面・ファイルに触れない関数だけを置く。ここにあるものはテストで確かめる。
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from .manifest import ID_RE, api_supported, is_custom

FORMAT = 1
DEV_CHANNEL = "dev-app"             # 開発用のアプリが読む系統。通常版は読まない(build/06_update_feed.md)
CHANNELS = ("stable", "preview", DEV_CHANNEL)
DEV_KEYS = ("d1",)                  # 開発用のアプリの更新情報だけに使える鍵。ほかの系統では、署名が合っていても受け付けない
# 期限(16_updater.md §5.1)。警告と停止の日数は、フィードの expiry に書いてあればそちらを使う
WARN_DAYS, STOP_DAYS = 120, 240
STOP_DAYS_MIN = 60                  # 書き間違いで全員を止めないための下限
OLD_DAYS, OLD_WARN_DAYS = 180, 14    # 次の版が出てから使える日数と、残り何日から知らせるか(16_updater.md §5.2)
PIN_SINCE = "0.2.7"                 # 選べる本体のうち最も古い版。これより前の本体は、固定も同意も知らない
HANDOVER_SINCE = "0.2.8"            # 引き継ぎを知っている本体のうち最も古い版。引き継ぐ先のツールは、これ以降の本体を求める
DAY = 86400
NEWS_MAX = 20
BASE_TAG = "en-GB"
_VERSION = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})")
_SHA256 = re.compile(r"[0-9a-f]{64}")
NEWS_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")   # お知らせの id。既読の記録に使う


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
    if name in DEV_KEYS and data.get("channel") != DEV_CHANNEL:
        raise FeedError(f"key {name!r} is only for {DEV_CHANNEL!r}")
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
    installer: Package | None       # 開発用のアプリでは無い(公開側に置かず、直接渡す)
    notes: dict = field(default_factory=dict)
    released: float | None = None   # その系統に出した日


@dataclass(frozen=True)
class ToolRelease:
    id: str
    version: str
    min_core: str
    package: Package
    name: dict = field(default_factory=dict)
    summary: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)
    released: float | None = None


@dataclass(frozen=True)
class Handover:
    """ツールの役目を、別のツールが引き継ぐ(統合・分離・名前の変更・吸収・切り出し。16_updater.md §4.5)。"""
    sources: tuple[str, ...]        # 引き継ぐ元
    to: dict[str, str]              # {引き継ぐ先の id: 引き継いだ後の最初の版}。元と同じ id が入ることがある(切り出し)
    at: float | None = None         # その系統で始めた日
    news: str = ""                  # 知らせるお知らせの id

    @property
    def key(self) -> str:
        return f"{','.join(self.sources)}={','.join(self.to)}"

    @property
    def gone(self) -> tuple[str, ...]:
        """配らなくなるもの。"""
        return tuple(p for p in self.sources if p not in self.to)

    @property
    def ids(self) -> tuple[str, ...]:
        return (*self.gone, *self.to)

    def waiting(self, have: dict[str, str]) -> list[str]:
        """まだ引き継いでいない元のツール。have は入っているツールの {id: 版}。"""
        return [p for p in self.sources if p in have and (p not in self.to or newer(self.to[p], have[p]))]

    def done(self, have: dict[str, str]) -> bool:
        """引き継いだ後のツールが1つでも入っているか。"""
        return any(p in have and not newer(v, have[p]) for p, v in self.to.items())


@dataclass(frozen=True)
class Feed:
    channel: str
    serial: int
    core: CoreRelease
    tools: dict[str, ToolRelease]
    blocked: tuple
    news: tuple
    published: float | None = None  # 更新情報の日付(UNIX 秒)
    expiry: tuple = (WARN_DAYS, STOP_DAYS)
    hashes: dict = field(default_factory=dict)      # {id: {版: 中身のハッシュの集合}}。配った版すべて(17_tool_guard.md §2)
    custom_stop: dict | None = None                 # カスタムツールをすべて止める指定。理由の表(空のことがある)
    # 古い版(16_updater.md §5.2・§6)。対象は "core" かツールの id
    past: dict = field(default_factory=dict)        # {対象: (選べる過去の版, …)}。新しい順
    ended: dict = field(default_factory=dict)       # {対象: {版: 次の版が出た日}}
    steady: dict = field(default_factory=dict)      # {対象: 安定版で今も最新の版}。先行版だけが持つ
    retired: dict = field(default_factory=dict)     # {id: (配るのをやめた日, 理由の表)}
    old_days: int = OLD_DAYS
    kept: dict = field(default_factory=dict)        # {id: 系統}。今の系統では配らず、別の系統から更新を受け取るもの
    handovers: tuple = ()                           # 引き継ぎ(Handover)。古い順

    @property
    def gone(self) -> frozenset:
        """ほかのツールに引き継いで、配らなくなったもの。"""
        return frozenset(p for h in self.handovers for p in h.gone if p not in self.tools)


def _texts(value) -> dict:
    """言語ごとの文。`en-GB` が無ければ空(出さない)。"""
    if not isinstance(value, dict) or not isinstance(value.get(BASE_TAG), str):
        return {}
    return {k: v for k, v in value.items() if isinstance(v, str)}


def parse_time(value) -> float | None:
    """時差付きの ISO 8601 を UNIX 秒へ。時差の無いものは UTC とみなす。"""
    try:
        t = datetime.fromisoformat(value)
        return (t if t.tzinfo else t.replace(tzinfo=UTC)).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _expiry(d) -> tuple[int, int]:
    """(警告, 停止) の日数。おかしな値なら、組み込んだ日数を使う。"""
    warn, stop = (d.get("warn_days"), d.get("stop_days")) if isinstance(d, dict) else (None, None)
    if type(warn) is int and type(stop) is int and 0 < warn < stop and stop >= STOP_DAYS_MIN:
        return warn, stop
    return WARN_DAYS, STOP_DAYS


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
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid) or is_custom(pid):
        return None                                   # フォルダ名に使うので、形の違う id は受け付けない
    if parse_version(version) is None or parse_version(min_core) is None or not api_supported(d.get("api_version")):
        return None
    try:
        pkg = _package(d)
    except FeedError:
        return None
    return ToolRelease(pid, version, min_core, pkg, _texts(d.get("name")), _texts(d.get("summary")),
                       _texts(d.get("notes")), parse_time(d.get("released_at")))


def _core(c, dev: bool) -> CoreRelease:
    if not isinstance(c, dict) or parse_version(c.get("version")) is None:
        raise FeedError("core is missing or has no valid version")
    if not isinstance(c.get("base"), str) or not c["base"]:
        raise FeedError("core.base is missing")
    installer = None if dev and c.get("installer") is None else _package(c.get("installer"))
    return CoreRelease(c["version"], c["base"], _package(c.get("code")), installer, _texts(c.get("notes")),
                       parse_time(c.get("released_at")))


def _past(value, dev: bool) -> dict:
    """選べる過去の版。読めないものは飛ばす。"""
    out = {}
    for target, rows in value.items() if isinstance(value, dict) else ():
        found = []
        for d in rows if isinstance(rows, list) else ():
            try:
                r = _core(d, dev) if target == "core" else _tool(d)
            except FeedError:
                continue
            if r is not None and (r.id == target if target != "core" else not newer(PIN_SINCE, r.version)):
                found.append(r)
        out[target] = tuple(sorted(found, key=lambda r: parse_version(r.version), reverse=True))
    return out


def _ended(value) -> dict:
    return {target: {v: t for v, d in rows.items() if parse_version(v) and (t := parse_time(d)) is not None}
            for target, rows in (value.items() if isinstance(value, dict) else ()) if isinstance(rows, dict)}


def _retired(value) -> dict:
    return {pid: (t, _texts(d.get("reason"))) for pid, d in (value.items() if isinstance(value, dict) else ())
            if isinstance(d, dict) and (t := parse_time(d.get("ended_at"))) is not None}


def _handovers(value) -> tuple:
    """引き継ぎ。読めないものは飛ばす。"""
    out = []
    for d in value if isinstance(value, list) else ():
        if not isinstance(d, dict) or not isinstance(d.get("from"), list) or not isinstance(d.get("to"), dict):
            continue
        ids = [*d["from"], *d["to"]]
        if (d["from"] and d["to"] and all(isinstance(p, str) and ID_RE.fullmatch(p) and not is_custom(p) for p in ids)
                and len(set(d["from"])) == len(d["from"]) and all(parse_version(v) for v in d["to"].values())):
            news = d.get("news")
            out.append(Handover(tuple(d["from"]), dict(d["to"]), parse_time(d.get("at")), news if isinstance(news, str) else ""))
    return tuple(out)


def _hashes(value) -> dict:
    out = {}
    for pid, versions in value.items() if isinstance(value, dict) else ():
        if isinstance(versions, dict):
            out[pid] = {v: frozenset(x for x in known if isinstance(x, str) and _SHA256.fullmatch(x))
                        for v, known in versions.items() if parse_version(v) and isinstance(known, list)}
    return out


def read_feed(data: dict, channel: str, last_serial: int = 0) -> Feed:
    """検証済みの中身を読む。使えなければ FeedError。知らない項目は無視する。"""
    if data.get("format") != FORMAT:
        raise FeedError(f"unsupported feed format: {data.get('format')!r}", unsupported=True)
    if data.get("channel") != channel:
        raise FeedError(f"channel is {data.get('channel')!r}, expected {channel!r}")
    serial = data.get("serial")
    if isinstance(serial, bool) or not isinstance(serial, int) or serial < last_serial:
        raise FeedError(f"serial {serial!r} is older than {last_serial}")
    dev = channel == DEV_CHANNEL
    core = _core(data.get("core"), dev)

    def rows(key):
        value = data.get(key)
        return value if isinstance(value, list) else []
    tools = {t.id: t for t in map(_tool, rows("tools")) if t is not None}
    blocked = tuple(b for b in rows("blocked") if isinstance(b, dict) and isinstance(b.get("id"), str)
                    and parse_version(b.get("min")) and parse_version(b.get("max")))
    news = tuple({n["id"]: {"id": n["id"], "date": str(n.get("date", "")), "important": n.get("important") is True,
                            "title": _texts(n["title"]), "body": _texts(n.get("body"))}
                  for n in rows("news") if isinstance(n, dict) and isinstance(n.get("id"), str)
                  and NEWS_ID.fullmatch(n["id"]) and _texts(n.get("title"))}.values())[:NEWS_MAX]
    steady, days = data.get("steady"), data.get("old_days")
    stop = data.get("custom_stop")
    return Feed(channel, serial, core, tools, blocked, news, parse_time(data.get("published_at")),
                _expiry(data.get("expiry")), _hashes(data.get("hashes")),
                _texts(stop.get("reason")) if isinstance(stop, dict) else None,
                _past(data.get("past"), dev), _ended(data.get("ended")),
                {k: v for k, v in steady.items() if parse_version(v)} if isinstance(steady, dict) else {},
                _retired(data.get("retired")), days if type(days) is int and days >= STOP_DAYS_MIN else OLD_DAYS,
                handovers=_handovers(data.get("handovers")))


def blocked_reason(feed: Feed | None, target: str, version: str) -> dict | None:
    """使用停止なら理由の文(言語ごとの表。空のことがある)、そうでなければ None。両端を含む。"""
    v = parse_version(version)
    if feed is None or v is None:
        return None
    for b in feed.blocked:
        if b["id"] == target and parse_version(b["min"]) <= v <= parse_version(b["max"]):
            return _texts(b.get("reason"))
    return None


def with_kept(feed: Feed, other: Feed, installed) -> Feed:
    """今の系統で配っていないが、入れてあるツールの情報を、別の系統から足す(16_updater.md §7.1)。"""
    lost = [p for p in installed if p not in feed.tools and p not in feed.retired and p not in feed.gone]
    known = {h.key for h in feed.handovers}
    # 残したツールが引き継がれたら、引き継いだ先も同じ系統から受け取る
    passed = tuple(h for h in other.handovers if h.key not in known and any(p in h.ids for p in lost))
    add = [p for p in dict.fromkeys([*lost, *(t for h in passed for t in h.to)]) if p in other.tools and p not in feed.tools]
    if not add and not passed:
        return feed
    extra = {*add, *(p for h in passed for p in h.gone if p not in feed.tools)}

    def more(key):
        return {**getattr(feed, key), **{p: v for p, v in getattr(other, key).items() if p in extra}}
    return replace(feed, tools=more("tools"), past=more("past"), ended=more("ended"), steady=more("steady"), hashes=more("hashes"),
                   blocked=feed.blocked + tuple(b for b in other.blocked if b["id"] in extra),
                   kept={**feed.kept, **dict.fromkeys(add, other.channel)}, handovers=feed.handovers + passed)


# ---- 起動の記録 ---------------------------------------------------------------
def on_start(status: dict, version: str) -> tuple[dict, dict]:
    """起動した版を記録に反映する。(新しい記録, 分かったこと) を返す(16_updater.md §4.2・§6)。

    分かったこと: updated_from = 自動で上がる前の版 / switched_from = 選んだ版に替わる前の版 /
    failed = 入れ替えたのに替わらなかった版
    """
    s, found = dict(status), {}
    last, attempted, hold = s.get("last_run"), s.get("attempted"), s.pop("hold", None)
    pins = dict(s.pop("pins", None) or {})
    if attempted:
        down = newer(s.get("attempt_from"), attempted)     # 古い版へ戻そうとしていた
        if version == attempted or (newer(version, attempted) and not (down and version == s["attempt_from"])):
            _forget_attempt(s)
            if newer(version, last):
                found["updated_from"] = last
            elif newer(last, version):
                found["switched_from"] = last
        elif down:
            _forget_attempt(s)                             # 自動では繰り返さないので、覚えておかなくてよい
            found["failed"] = attempted
        elif not s.get("attempt_reported"):
            found["failed"] = attempted
            s["attempt_reported"] = True                   # 知らせるのは1回だけ
    if newer(last, version) and attempted != version:      # 手で前の版へ戻した。その版に固定したとみなす
        pins["core"] = version
        _forget_attempt(s)
        found.pop("failed", None)
        found.pop("updated_from", None)
    elif hold and newer(hold, version):                    # 0.2.6 までの記録
        pins.setdefault("core", version)
    if pins.get("core") not in (None, version):
        del pins["core"]
    if pins:
        s["pins"] = pins
    s["last_run"] = version
    return s, found


def _forget_attempt(s: dict) -> None:
    for key in ("attempted", "attempt_from", "attempt_reported"):
        s.pop(key, None)


# ---- 何をするか ---------------------------------------------------------------
@dataclass(frozen=True)
class CorePlan:
    kind: str            # "none" | "small" | "large" | "manual"(新しいインストーラーを受け取ってもらう)
    automatic: bool      # 自動で進めてよいか(False なら印だけ出す)
    release: CoreRelease | None = None

    @property
    def package(self) -> Package | None:
        if self.release is None:
            return None
        return self.release.code if self.kind == "small" else self.release.installer

    @property
    def appliable(self) -> bool:
        """本体が自分で入れ替えられるか。"""
        return self.kind in ("small", "large")


def plan_core(feed: Feed | None, version: str, base: str, status: dict) -> CorePlan:
    """本体の更新があるか、大小どちらか、自動で進めてよいか。"""
    if feed is None or not newer(feed.core.version, version) or blocked_reason(feed, "core", feed.core.version) is not None:
        return CorePlan("none", False)
    kind = "small" if base and feed.core.base == base else "large"
    if kind == "large" and feed.core.installer is None:
        return CorePlan("manual", False, feed.core)
    held = (status.get("pins") or {}).get("core") == version
    failed = status.get("attempted") == feed.core.version
    return CorePlan(kind, not held and not failed, feed.core)


def plan_switch(release: CoreRelease, base: str) -> CorePlan:
    """選んだ版へ替える。自動では行わない。"""
    kind = "small" if base and release.base == base else "large" if release.installer is not None else "manual"
    return CorePlan(kind, False, release)


def best_tool(feed: Feed, pid: str, core_version: str) -> ToolRelease | None:
    """今の本体で動く中で、最も新しい版。本体を固定していると、フィードの最新は動かないことがある。"""
    rows = [*([feed.tools[pid]] if pid in feed.tools else []), *feed.past.get(pid, ())]
    return max((t for t in rows if usable(t, feed, core_version)), key=lambda t: parse_version(t.version), default=None)


def plan_tools(feed: Feed | None, installed: dict[str, str], core_version: str) -> list[ToolRelease]:
    """更新するツール。installed は {id: 版} で、手が加えられておらず固定もしていない、更新してよいものだけを渡す。"""
    if feed is None:
        return []
    rows = [(best_tool(feed, pid, core_version), installed[pid]) for pid in sorted(feed.tools) if pid in installed]
    return [t for t, have in rows if t is not None and newer(t.version, have)]


def usable(tool: ToolRelease, feed: Feed, core_version: str) -> bool:
    return not newer(tool.min_core, core_version) and blocked_reason(feed, tool.id, tool.version) is None


# ---- 引き継ぎ(16_updater.md §4.5) ----------------------------------------------
def held(feed: Feed | None, have: dict[str, str]) -> set[str]:
    """引き継ぎがまだなので、単独では入れない・上げないもの。入れると、元のツールと同じ働きが二重になる。"""
    return {t for h in (feed.handovers if feed else ()) if h.waiting(have)
            for t, v in h.to.items() if t not in have or newer(v, have[t])}


def replaced(feed: Feed | None, have: dict[str, str]) -> set[str]:
    """引き継いだ先が入っているので、追加させないもの。"""
    return {p for h in (feed.handovers if feed else ()) if h.done(have) for p in h.gone}


def plan_handover(h: Handover, feed: Feed, have: dict[str, str], pins: dict, core_version: str) -> list[ToolRelease] | None:
    """引き継ぐために入れるもの。まだ引き継げない・引き継ぐものが無いときは None。空なら、元のツールを片付けるだけでよい。"""
    if not h.waiting(have) or any(p in pins for p in h.ids):
        return None
    out = []
    for pid, least in h.to.items():
        if pid in have and not newer(least, have[pid]):
            continue
        tool = best_tool(feed, pid, core_version)
        if tool is None or newer(least, tool.version):
            return None
        out.append(tool)
    return out


def plan_back(h: Handover, feed: Feed, before: dict[str, str] | None, local: dict[str, str], have: dict[str, str],
              core_version: str, now: float) -> dict[str, ToolRelease | None] | None:
    """引き継ぐ前の組み合わせへ戻すために入れるもの。{id: 入れる版。手元に残してあるものは None}。戻せなければ None。

    before は引き継ぐ前に入っていたもの(記録が無ければ None)、local は手元に残してあるもの。どちらも {id: 版}。
    """
    if not h.done(have):
        return None

    def allowed(pid, version):
        return blocked_reason(feed, pid, version) is None and old_state(feed, pid, version, now).state != "stop"

    def newest(pid):
        rows = [r for r in feed.past.get(pid, ()) if usable(r, feed, core_version) and allowed(pid, r.version)
                and (pid not in h.to or newer(h.to[pid], r.version))]
        return max(rows, key=lambda r: parse_version(r.version), default=None)
    ids = list(before) if before else [*h.gone, *(p for p in h.to if p in have and (p in h.sources or newest(p)))]
    out = {}
    for pid in ids:
        out[pid] = None if pid in local and allowed(pid, local[pid]) else newest(pid)
        if out[pid] is None and not (pid in local and allowed(pid, local[pid])):
            return None
    return out or None


# ---- 古い版(16_updater.md §5.2) ------------------------------------------------
def latest(feed: Feed, target: str) -> str | None:
    release = feed.core if target == "core" else feed.tools.get(target)
    return release.version if release else None


def is_old(feed: Feed, target: str, version: str) -> bool:
    """最新でなく、安定版で今も最新の版でもない。引き継いで配らなくなったツールは、どの版も古い。"""
    return (target in feed.gone or newer(latest(feed, target), version)) and feed.steady.get(target) != version


def ended_at(feed: Feed, target: str, version: str) -> float | None:
    """その版の次が出た日。載っていない古い版は、それより新しい版の中で最も早く終わった日とみなす。"""
    rows = feed.ended.get(target, {})
    return rows.get(version) or min((t for v, t in rows.items() if newer(v, version)), default=None)


def old_state(feed: Feed | None, target: str, version: str, now: float) -> Expiry:
    """古い版と、配布を終えたツールの期限。日付が分からなければ止めない。"""
    if feed is None:
        return Expiry()
    if target in feed.retired and target not in feed.tools:
        return _judge("retired", feed.retired[target][0], now, feed.old_days - OLD_WARN_DAYS, feed.old_days)
    since = ended_at(feed, target, version) if is_old(feed, target, version) else None
    if since is None:
        return Expiry()
    return _judge("behind", since, now, feed.old_days - OLD_WARN_DAYS, feed.old_days)


# ---- 期限(16_updater.md §5.1) --------------------------------------------------
@dataclass(frozen=True)
class Expiry:
    state: str = "ok"    # "ok" | "warn" | "stop"
    reason: str = ""     # "stale" = 更新情報が古い / "behind" = 古い版のまま / "retired" = 配布を終えたツール
    days: int = 0        # 数え始めからの日数
    left: int = 0        # 止まるまでの日数
    since: float = 0.0   # 数え始めの日時


def _judge(reason: str, since: float, now: float, warn: int, stop: int) -> Expiry:
    days = int(max(0.0, now - since) // DAY)
    state = "stop" if days >= stop else "warn" if days >= warn else "ok"
    return Expiry(state, reason, days, max(0, stop - days), since)


def expiry(feed: Feed | None, last_update: float | None, version: str, now: float) -> Expiry:
    """起動してよいか。last_update は最終更新(更新情報の日付と、本体を作った日の新しいほう)。"""
    found = []
    if last_update is not None:
        found.append(_judge("stale", last_update, now, *(feed.expiry if feed else (WARN_DAYS, STOP_DAYS))))
    found.append(old_state(feed, "core", version, now))
    order = {"stop": 0, "warn": 1}
    found = sorted((e for e in found if e.state in order), key=lambda e: (order[e.state], e.left))
    return found[0] if found else Expiry()
