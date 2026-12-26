"""表示言語(doc_v2/core/15_localization.md)。

画面に出す文言は「メッセージID + プレースホルダ値」(`Msg`)の形で持ち、表示の直前に `tr()` で解決する。
"""

from __future__ import annotations

import ctypes
import json
import locale
import re
import string
import threading
from dataclasses import dataclass, field
from pathlib import Path

BASE_TAG = "en-GB"
_FILE_RE = re.compile(r"^messages\.([A-Za-z0-9-]+)\.json$")


@dataclass(frozen=True)
class Msg:
    """解決前の文言。`detail` はプラグイン由来など翻訳しない文字列を添えるときに使う。"""
    id: str
    params: tuple = ()
    raw: str | None = None             # 本体のカタログに載らない文字列(プラグインの detail 等)

    @staticmethod
    def of(msg_id: str, **params) -> "Msg":
        return Msg(msg_id, tuple(sorted(params.items())))

    @staticmethod
    def text(raw: str) -> "Msg":
        return Msg("", (), raw)


def norm(tag: str) -> str:
    return tag.lower()


@dataclass
class LangFile:
    tag: str
    display_name: str
    fallback: str | None
    entries: dict = field(default_factory=dict)


class Localizer:
    def __init__(self, dirs: list[Path], log=None) -> None:
        self.dirs = dirs                  # [同梱, ユーザー追加] の順。後ろが優先
        self.log = log
        self.langs: dict[str, LangFile] = {}   # norm(tag) -> LangFile
        self.current = BASE_TAG
        self._missing_logged: set = set()
        self._lock = threading.Lock()
        self.reload()

    # ---- 読み込み ----
    def reload(self) -> int:
        langs: dict[str, LangFile] = {}
        for d in self.dirs:
            if not d.exists():
                continue
            for path in sorted(d.iterdir()):
                m = _FILE_RE.match(path.name)
                if not m:
                    continue
                tag = m.group(1)
                if norm(tag) == "en":
                    self._warn(f"ignored {path}: use a tag with a region (e.g. en-GB)", path)
                    continue
                lf = self._read(path, tag)
                if lf is None:
                    continue
                key = norm(tag)
                if key in langs:          # ユーザー側を優先し、欠けたキーだけ同梱側で補う
                    merged = {**langs[key].entries, **lf.entries}
                    lf.entries = merged
                langs[key] = lf
        with self._lock:
            self.langs = langs
            if norm(self.current) not in langs:
                self.current = BASE_TAG
        return len(langs)

    def _read(self, path: Path, tag: str) -> LangFile | None:
        try:
            raw = path.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                raise ValueError("BOM is not allowed")
            data = json.loads(raw.decode("utf-8"))
            meta = data.get("_meta") or {}
            if norm(meta.get("tag", "")) != norm(tag):
                raise ValueError("_meta.tag does not match the file name")
            if not meta.get("display_name"):
                raise ValueError("_meta.display_name is missing")
        except (OSError, ValueError) as e:
            self._warn(f"cannot load {path}: {e}", path, "app.lang_file_invalid")
            return None
        entries = {k: v for k, v in data.items() if k != "_meta" and isinstance(v, dict)}
        return LangFile(meta["tag"], meta["display_name"], meta.get("fallback"), entries)

    def _warn(self, text: str, key, msg_id: str | None = None) -> None:
        if self.log:
            self.log.once(("lang", str(key)), "WARN", "ui", f"[{msg_id}] {text}" if msg_id else text)

    # ---- 選択 ----
    def available(self) -> list[LangFile]:
        """セレクタの並び: 日本語 → English (UK) → その他タグ昇順 → -x- を含む言語(§4.1)。"""
        def key(lf: LangFile):
            t = norm(lf.tag)
            if t == "ja":
                return (0, t)
            if t == norm(BASE_TAG):
                return (1, t)
            return (3 if "-x-" in t else 2, t)
        return sorted(self.langs.values(), key=key)

    def has(self, tag: str) -> bool:
        return norm(tag) in self.langs

    def resolve_setting(self, setting: str) -> str:
        if setting != "auto" and self.has(setting):
            return self.langs[norm(setting)].tag
        return self.os_default()

    def os_default(self) -> str:
        os_tag = _os_ui_tag()
        if os_tag and "-x-" not in norm(os_tag) and self.has(os_tag):
            return self.langs[norm(os_tag)].tag
        if os_tag and norm(os_tag).split("-")[0] == "ja" and self.has("ja"):
            return "ja"
        return BASE_TAG

    def set_current(self, tag: str) -> None:
        with self._lock:
            self.current = self.langs[norm(tag)].tag if self.has(tag) else BASE_TAG

    # ---- 解決 ----
    def chain(self, tag: str | None = None) -> list[str]:
        """フォールバック連鎖(§5)。地域なしの en は探索しない。"""
        tag = tag or self.current
        out: list[str] = []

        def add(t):
            if t and norm(t) != "en" and norm(t) not in out:
                out.append(norm(t))
        add(tag)
        lf = self.langs.get(norm(tag))
        if lf and lf.fallback:
            add(lf.fallback)
        parts = tag.split("-")
        while len(parts) > 1:
            parts.pop()
            if parts and parts[-1].lower() == "x":
                parts.pop()
            add("-".join(parts))
        add(BASE_TAG)
        return out

    def lookup(self, msg_id: str, part: str = "text") -> str | None:
        with self._lock:
            chain = self.chain()
            for i, t in enumerate(chain):
                lf = self.langs.get(t)
                if lf and msg_id in lf.entries and part in lf.entries[msg_id]:
                    if i and part == "text":
                        self._debug_missing(msg_id, chain[0])
                    return lf.entries[msg_id][part]
        return None

    def _debug_missing(self, msg_id: str, tag: str) -> None:
        if self.log and (msg_id, tag) not in self._missing_logged:
            self._missing_logged.add((msg_id, tag))
            self.log.core("DEBUG", "ui", f"missing key '{msg_id}' in {tag}, fell back")

    def tr(self, msg, part: str = "text", **params) -> str:
        """Msg またはメッセージID を現在の表示言語で解決する。"""
        if isinstance(msg, Msg):
            if msg.raw is not None:
                return msg.raw if part == "text" else ""
            params = {**dict(msg.params), **params}
            msg = msg.id
        template = self.lookup(msg, part)
        if template is None:
            return msg if part == "text" else ""
        return self._format(msg, template, params)

    def hint(self, msg) -> str:
        return self.tr(msg, "hint")

    def _format(self, msg_id: str, template: str, params: dict) -> str:
        out = []
        for literal, name, _spec, _conv in string.Formatter().parse(template):
            out.append(literal)
            if name is None:
                continue
            if name in params:
                out.append(str(params[name]))
            else:
                out.append("{" + name + "}")   # 置換できなかったプレースホルダはそのまま残す(§6)
                if self.log:
                    self.log.once(("placeholder", msg_id, name), "WARN", "ui",
                                  f"placeholder '{{{name}}}' of '{msg_id}' has no value")
        return "".join(out)

    def pick(self, base: str, i18n: dict | None) -> str:
        """plugin.toml の `X` / `X_i18n` を解決する(§10)。素の値は en-GB。"""
        table = {norm(k): v for k, v in (i18n or {}).items() if isinstance(v, str)}
        for t in self.chain():
            if t == norm(BASE_TAG):
                return base
            if t in table:
                return table[t]
        return base


def _os_ui_tag() -> str | None:
    try:
        lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        name = locale.windows_locale.get(lcid)
    except (AttributeError, OSError):
        name = None
    return name.replace("_", "-") if name else None
