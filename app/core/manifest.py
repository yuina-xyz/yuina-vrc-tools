"""`plugin.toml` の読み込みと検証(doc_v2/plugin/01_manifest.md, 06_port_descriptor.md)。"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import DEV, paths, topics
from .localization import Msg

SUPPORTED_API = 1
CUSTOM_PREFIX = "custom_"          # カスタムツール(作者が配っていないもの)の名前の始まり(core/17_tool_guard.md)
ID_RE = re.compile(r"^[a-z0-9_]{1,64}$")
VERSION_RE = re.compile(r"(\d{1,6})\.(\d{1,6})\.(\d{1,6})")


@dataclass
class Port:
    direction: str                 # "publish" | "subscribe"
    topic: str
    kind: str = "opaque"
    label: str = ""
    label_i18n: dict = field(default_factory=dict)
    unit: str | None = None
    range: list | None = None
    dims: int | None = None
    rate_hz: float | None = None
    expect_peer: str = "none"
    dynamic: bool = False
    reason: str = ""
    reason_i18n: dict = field(default_factory=dict)
    description: str = ""
    description_i18n: dict = field(default_factory=dict)
    source: str = "manifest"       # "manifest" | "runtime"

    @property
    def is_pattern(self) -> bool:
        return topics.is_pattern(self.topic)


@dataclass
class ExternalProgram:
    id: str
    url: str
    sha256: str
    archive: str
    reason: str = ""
    reason_i18n: dict = field(default_factory=dict)


@dataclass
class Manifest:
    dir: Path
    id: str
    name: str = ""
    name_i18n: dict = field(default_factory=dict)
    version: str = ""
    api_version: str = "1"
    dev_only: bool = False         # 開発中。通常版では起動しない
    author: str = ""
    description: str = ""
    description_i18n: dict = field(default_factory=dict)
    exec: str = "python"
    args: list = field(default_factory=list)
    autostart_default: bool = False
    restart_on_crash: bool = True
    heartbeat_timeout_ms: int = 3000
    shutdown_timeout_ms: int = 5000
    shutdown_last: bool = False              # 他のプラグインが終わってから止める(中継役。02_process_lifecycle.md §5.1)
    min_core: str = ""                       # 必要な本体の版。空なら問わない
    requirements: str | None = None
    lock: str | None = None                  # 連れてくるものも含めて、版とハッシュを書いた一覧(plugin/10_dependencies.md §2.3)
    external_programs: list = field(default_factory=list)
    ui_mode: str = "none"
    has_links: bool = False
    discovery: bool = False
    requires_plugins: list = field(default_factory=list)
    ports: list = field(default_factory=list)
    error: Msg | None = None       # 読み込み失敗・起動不可の理由

    @property
    def loaded(self) -> bool:
        return self.error is None

    @property
    def requirements_path(self) -> Path | None:
        """venv に入れるものの一覧。固定した一覧があればそれを使う。"""
        name = self.lock or self.requirements
        return self.dir / name if name else None


class ManifestError(Exception):
    pass


def _i18n(table: dict, key: str) -> dict:
    v = table.get(f"{key}_i18n", {})
    return {str(k): str(x) for k, x in v.items()} if isinstance(v, dict) else {}


def _port(direction: str, raw, log, pid: str) -> Port | None:
    if isinstance(raw, str):
        raw = {"topic": raw}
    if not isinstance(raw, dict) or not isinstance(raw.get("topic"), str):
        raise ManifestError(f"[[links.{direction}]] needs a 'topic' string")
    topic = raw["topic"]
    err = topics.topic_error(topic, allow_pattern=True)
    if err:
        if log:
            log.core("WARN", "registry", f"plugin '{pid}' declares invalid topic '{topic}': {err}",
                     "link.pattern_invalid")
        return None
    kind = raw.get("kind", "opaque")
    if kind not in topics.KINDS:
        raise ManifestError(f"unknown kind '{kind}' for '{topic}'")
    expect = raw.get("expect_peer", "none")
    if expect not in ("none", "warn"):
        raise ManifestError(f"expect_peer must be 'none' or 'warn' ('{topic}')")
    return Port(
        direction=direction, topic=topic, kind=kind,
        label=str(raw.get("label", "")), label_i18n=_i18n(raw, "label"),
        unit=raw.get("unit"), range=raw.get("range"), dims=raw.get("dims"), rate_hz=raw.get("rate_hz"),
        expect_peer=expect, dynamic=bool(raw.get("dynamic", False)),
        reason=str(raw.get("reason", "")), reason_i18n=_i18n(raw, "reason"),
        description=str(raw.get("description", "")), description_i18n=_i18n(raw, "description"),
    )


def port_from_runtime(direction: str, raw: dict) -> Port | None:
    """`ports` メッセージのディスクリプタ。label はプラグインが解決済みの1つの文字列。"""
    if not isinstance(raw, dict) or not isinstance(raw.get("topic"), str):
        return None
    if topics.topic_error(raw["topic"], allow_pattern=True):
        return None
    kind = raw.get("kind", "opaque")
    return Port(direction=direction, topic=raw["topic"], kind=kind if kind in topics.KINDS else "opaque",
                label=str(raw.get("label", "")), unit=raw.get("unit"), range=raw.get("range"),
                dims=raw.get("dims"), rate_hz=raw.get("rate_hz"),
                expect_peer=raw.get("expect_peer", "none") if raw.get("expect_peer") in ("none", "warn") else "none",
                dynamic=bool(raw.get("dynamic", False)), reason=str(raw.get("reason", "")),
                description=str(raw.get("description", "")), source="runtime")


def is_custom(pid: str) -> bool:
    return pid.startswith(CUSTOM_PREFIX)


def api_supported(api_version) -> bool:
    """世代は整数1つ。`"1.0"` のように小数点以下があっても見ない(plugin/01_manifest.md §2)。"""
    try:
        major = int(str(api_version).split(".")[0])
    except ValueError:
        return False
    return major == SUPPORTED_API


def core_version() -> str:
    try:
        return str(json.loads(paths.VERSION_FILE.read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def core_new_enough(min_core: str) -> bool:
    """本体の版が足りているか。本体の版が読めないときは止めない。"""
    now = VERSION_RE.fullmatch(core_version())
    need = VERSION_RE.fullmatch(min_core)
    return not now or not need or tuple(map(int, now.groups())) >= tuple(map(int, need.groups()))


def dev_tools_allowed() -> bool:
    """開発中のツール(dev_only)を動かしてよいか。開発用のアプリと開発環境だけ(build/05_distribution.md §4.2)。"""
    return DEV or not paths.installed()


def load(plugin_dir: Path, log=None, known_domains: set | None = None) -> Manifest:
    pid = plugin_dir.name
    m = Manifest(dir=plugin_dir, id=pid, name=pid)
    try:
        with open(plugin_dir / "plugin.toml", "rb") as f:
            doc = tomllib.load(f)
        _fill(m, doc, log)
    except FileNotFoundError:
        m.error = Msg.of("plugin.manifest_invalid", reason="plugin.toml not found")
    except (tomllib.TOMLDecodeError, ManifestError, TypeError, ValueError) as e:
        m.error = Msg.of("plugin.manifest_invalid", reason=str(e))
    if m.error is None:
        if not ID_RE.match(m.id) or m.id != pid:
            m.error = Msg.of("plugin.id_invalid", id=m.id)
        elif not api_supported(m.api_version):
            m.error = Msg.of("plugin.api_version_unsupported", required=m.api_version, supported=SUPPORTED_API)
        elif not core_new_enough(m.min_core):
            m.error = Msg.of("plugin.core_too_old", required=m.min_core, version=core_version())
        elif m.dev_only and not dev_tools_allowed():
            m.error = Msg.of("plugin.dev_only")
    if m.error is None and known_domains is not None and log:
        for p in m.ports:
            d = topics.domain_of(p.topic)
            if d and not p.topic.startswith("system.") and d not in known_domains:
                log.once(("domain", m.id, p.topic), "WARN", "registry",
                         f"[link.unknown_domain] plugin '{m.id}' uses unknown domain '{d}' in '{p.topic}'")
    if m.error and log:
        detail = ", ".join(f"{k}={v}" for k, v in m.error.params)
        log.core("ERROR", "registry", f"plugin folder '{pid}': {detail}", m.error.id)
    return m


def _fill(m: Manifest, doc: dict, log) -> None:
    plugin = doc.get("plugin")
    if not isinstance(plugin, dict):
        raise ManifestError("[plugin] section is missing")
    for key in ("id", "name", "version"):
        if not isinstance(plugin.get(key), str) or not plugin[key]:
            raise ManifestError(f"[plugin].{key} is required")
    m.id, m.name, m.version = plugin["id"], plugin["name"], plugin["version"]
    m.name_i18n = _i18n(plugin, "name")
    m.api_version = str(plugin.get("api_version", "1"))
    m.dev_only = plugin.get("dev_only") is True
    m.min_core = str(plugin.get("min_core", ""))
    if m.min_core and not VERSION_RE.fullmatch(m.min_core):
        raise ManifestError("[plugin].min_core must be three numbers such as '0.2.0'")
    m.author = str(plugin.get("author", ""))
    m.description = str(plugin.get("description", ""))
    m.description_i18n = _i18n(plugin, "description")

    proc = doc.get("process") or {}
    if not isinstance(proc.get("args"), list) or not all(isinstance(a, str) for a in proc["args"]):
        raise ManifestError("[process].args is required (list of strings)")
    m.exec = str(proc.get("exec", "python"))
    m.args = list(proc["args"])
    m.autostart_default = bool(proc.get("autostart_default", False))
    m.restart_on_crash = bool(proc.get("restart_on_crash", True))
    m.heartbeat_timeout_ms = int(proc.get("heartbeat_timeout_ms", 3000))
    m.shutdown_timeout_ms = int(proc.get("shutdown_timeout_ms", 5000))
    m.shutdown_last = bool(proc.get("shutdown_last", False))

    deps = doc.get("dependencies") or {}
    m.requirements, m.lock = deps.get("requirements"), deps.get("lock")
    if m.lock and not (m.dir / m.lock).is_file():        # 確かめずに入れることにならないよう、無ければ起動しない
        raise ManifestError(f"[dependencies].lock file not found: {m.lock}")

    for raw in doc.get("external_programs", []) or []:
        for key in ("id", "url", "sha256", "archive"):
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise ManifestError(f"[[external_programs]].{key} is required")
        if raw["archive"] not in ("zip", "7z", "none"):
            raise ManifestError("[[external_programs]].archive must be 'zip', '7z' or 'none'")
        m.external_programs.append(ExternalProgram(raw["id"], raw["url"], raw["sha256"].lower(), raw["archive"],
                                                   str(raw.get("reason", "")), _i18n(raw, "reason")))

    ui = doc.get("ui") or {}
    m.ui_mode = ui.get("mode", "none")
    if m.ui_mode not in ("none", "webview"):
        raise ManifestError("[ui].mode must be 'none' or 'webview'")

    links = doc.get("links")
    if isinstance(links, dict):
        m.discovery = bool(links.get("discovery", False))
        m.requires_plugins = [str(x) for x in links.get("requires_plugins", [])]
        for direction in ("publish", "subscribe"):
            entries = links.get(direction, [])
            if not isinstance(entries, list):
                raise ManifestError(f"links.{direction} must be a list")
            kinds = {type(e) for e in entries}
            if len(kinds) > 1:
                raise ManifestError(f"links.{direction} mixes the short and detailed forms")
            for raw in entries:
                port = _port(direction, raw, log, m.id)
                if port:
                    m.ports.append(port)
        m.has_links = True
