"""VRChat の写真フォルダ(doc_v2/standard_plugins/image_share/behaviour.md §1)。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import struct
import threading
import zlib
from email.utils import parsedate_to_datetime
from pathlib import Path

MONTH = re.compile(r"^\d{4}-\d{2}$")
EXTENSIONS = (".png", ".jpg", ".jpeg")


PICTURES = (0x33E28130, 0x4E1E, 0x4676, (0x83, 0x5A, 0x98, 0x39, 0x5C, 0x3B, 0xC3, 0xBB))
DESKTOP = (0xB4BFCC3A, 0xDB2C, 0x424C, (0xB0, 0x29, 0x7F, 0xE9, 0x9A, 0x87, 0xC6, 0x41))
SCREENSHOTS = (0xB7BEDE81, 0xDF94, 0x4682, (0xA7, 0xD8, 0x57, 0xA5, 0x26, 0x20, 0xB8, 0x6F))
DOWNLOADS = (0x374DE290, 0x123F, 0x4565, (0x91, 0x64, 0x39, 0xC4, 0x92, 0x5E, 0x46, 0x7B))


def known_folder(folder_id: tuple) -> Path | None:
    """Windows の既知のフォルダ(OneDrive などへ移していても実際の場所を返す)。"""
    try:
        import ctypes
        from ctypes import wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                        ("Data4", ctypes.c_ubyte * 8)]

        gid = GUID(folder_id[0], folder_id[1], folder_id[2], (ctypes.c_ubyte * 8)(*folder_id[3]))
        out = ctypes.c_wchar_p()
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(gid), 0, None, ctypes.byref(out)) == 0:
            path = Path(out.value)
            ctypes.windll.ole32.CoTaskMemFree(out)
            return path
    except (OSError, AttributeError):
        pass
    return None


def known_pictures_folder() -> Path:
    return known_folder(PICTURES) or Path(os.environ.get("USERPROFILE", "~")).expanduser() / "Pictures"


def vrchat_config_folder() -> Path | None:
    """VRChat の config.json の picture_output_folder。"""
    config = Path(os.environ.get("USERPROFILE", "~")).expanduser() / "AppData" / "LocalLow" / "VRChat" / "VRChat" / "config.json"
    try:
        value = json.loads(config.read_text(encoding="utf-8")).get("picture_output_folder")
    except (OSError, ValueError, AttributeError):
        return None
    return Path(value) if isinstance(value, str) and value.strip() else None


def resolve_root(override: str) -> Path:
    if override.strip():
        return Path(override.strip())
    return vrchat_config_folder() or known_pictures_folder() / "VRChat"


def this_month(today: dt.date | None = None) -> str:
    return (today or dt.date.today()).strftime("%Y-%m")


def created(stat) -> float:
    return getattr(stat, "st_birthtime", None) or stat.st_ctime


# ---- 撮影日時(§5.2.1): 埋め込み情報 → VRChat 形式のファイル名 → OS の作成日時 ----
VRCHAT_NAME = re.compile(r"^VRChat_(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})(?:\.(\d{1,3}))?")
XMP_DATE = re.compile(r"(?:exif:DateTimeOriginal|photoshop:DateCreated|xmp:CreateDate)"
                      r"\s*(?:=\s*[\"']([^\"']+)[\"']|>\s*([^<\s][^<]*?)\s*<)")
ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?\s*(Z|[+-]\d{2}:?\d{2})?$")
EXIF_DATE = re.compile(r"^(\d{4}):(\d{2}):(\d{2}) (\d{2}):(\d{2}):(\d{2})")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TEXT_LIMIT = 1_000_000                   # 1つのテキストで読む上限(壊れたファイルで大量に読まない)
TAKEN_CACHE_MAX = 20000
_taken_cache: dict[tuple, float] = {}
_taken_lock = threading.Lock()


def _stamp(y, mo, d, h=0, mi=0, s=0, frac=None, tz=None) -> float | None:
    """時差が無ければこの PC の時刻として読む。ありえない日付は None。"""
    try:
        value = dt.datetime(int(y), int(mo), int(d), int(h or 0), int(mi or 0), int(s or 0),
                            int((str(frac) + "000000")[:6]) if frac else 0)
        if tz:
            tz = tz.replace(":", "")
            sign = 1 if tz[0] == "+" else -1
            offset = dt.timedelta(0) if tz == "Z" else sign * dt.timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5]))
            value = value.replace(tzinfo=dt.timezone(offset))
        if not 1990 <= value.year <= 2100:
            return None
        return value.timestamp()
    except (ValueError, OverflowError, OSError, IndexError):
        return None


def _from_iso(text: str) -> float | None:
    """時刻まである ISO 8601(日付だけのものは撮影日時として粗すぎるので使わない)。"""
    m = ISO_DATE.match(text.strip())
    return _stamp(*m.groups()) if m and m.group(4) else None


def _from_rfc2822(text: str) -> float | None:
    try:
        value = parsedate_to_datetime(text.strip())
    except (TypeError, ValueError, IndexError):
        return None
    return value.timestamp() if value and 1990 <= value.year <= 2100 else None


def _from_xmp(text: str) -> float | None:
    for m in XMP_DATE.finditer(text):
        value = _from_iso(m.group(1) or m.group(2) or "")
        if value is not None:
            return value
    return None


def _from_exif(tiff: bytes) -> float | None:
    """TIFF 形式の EXIF の DateTimeOriginal(無ければ DateTimeDigitized)。OffsetTime* があれば時差として使う。"""
    if len(tiff) < 8 or tiff[:2] not in (b"II", b"MM"):
        return None
    end = "<" if tiff[:2] == b"II" else ">"

    def entries(offset: int) -> dict:
        out = {}
        count = struct.unpack_from(end + "H", tiff, offset)[0]
        for i in range(min(count, 512)):
            pos = offset + 2 + i * 12
            if pos + 12 > len(tiff):
                break
            tag, kind, n = struct.unpack_from(end + "HHI", tiff, pos)
            out[tag] = (kind, n, pos + 8)
        return out

    def ascii_at(entry) -> str:
        kind, n, pos = entry
        if kind != 2:
            return ""
        start = pos if n <= 4 else struct.unpack_from(end + "I", tiff, pos)[0]
        return tiff[start:start + n].split(b"\0")[0].decode("ascii", "ignore")

    try:
        ifd0 = entries(struct.unpack_from(end + "I", tiff, 4)[0])
        if 0x8769 not in ifd0:
            return None
        exif = entries(struct.unpack_from(end + "I", tiff, ifd0[0x8769][2])[0])
        for date_tag, offset_tag in ((0x9003, 0x9011), (0x9004, 0x9012)):
            m = EXIF_DATE.match(ascii_at(exif[date_tag])) if date_tag in exif else None
            if m:
                tz = ascii_at(exif[offset_tag]) if offset_tag in exif else ""
                value = _stamp(*m.groups(), tz=tz if re.fullmatch(r"[+-]\d{2}:\d{2}", tz) else None)
                if value is not None:
                    return value
    except struct.error:
        return None
    return None


def _png_text(kind: bytes, data: bytes) -> tuple[str, str]:
    key, _, rest = data.partition(b"\0")
    try:
        if kind == b"tEXt":
            return key.decode("latin-1"), rest.decode("latin-1")
        if kind == b"zTXt":
            return key.decode("latin-1"), zlib.decompressobj().decompress(rest[1:], TEXT_LIMIT).decode("latin-1")
        compressed, rest = rest[0], rest[2:]                  # iTXt: 圧縮の有無・方式・言語・訳したキー・本文
        _lang, _, rest = rest.partition(b"\0")
        _tkey, _, text = rest.partition(b"\0")
        if compressed:
            text = zlib.decompressobj().decompress(text, TEXT_LIMIT)
        return key.decode("latin-1"), text.decode("utf-8", "ignore")
    except (zlib.error, IndexError):
        return "", ""


def _from_png(f) -> float | None:
    """PNG のチャンクを順に見る(画像のデータは読み飛ばす)。eXIf → XMP(iTXt) → テキストの "Creation Time" の順に使う。"""
    found: dict[str, float | None] = {}
    while True:
        head = f.read(8)
        if len(head) < 8:
            break
        size, kind = struct.unpack(">I4s", head)
        if kind == b"IEND":
            break
        if kind in (b"tEXt", b"zTXt", b"iTXt", b"eXIf") and size <= TEXT_LIMIT:
            data = f.read(size)
            if kind == b"eXIf":
                found["exif"] = found.get("exif") or _from_exif(data)
            else:
                key, text = _png_text(kind, data)
                if key == "XML:com.adobe.xmp":
                    found["xmp"] = found.get("xmp") or _from_xmp(text)
                elif key == "Creation Time":
                    found["text"] = found.get("text") or _from_iso(text) or _from_rfc2822(text)
            f.seek(4, os.SEEK_CUR)                             # CRC
        else:
            f.seek(size + 4, os.SEEK_CUR)
    return next((found[k] for k in ("exif", "xmp", "text") if found.get(k) is not None), None)


def _from_jpeg(f) -> float | None:
    """JPEG の APP1(EXIF → XMP)を見る。画像のデータ(SOS)の手前で止める。"""
    exif = xmp = None
    while True:
        marker = f.read(2)
        if len(marker) < 2 or marker[0] != 0xFF or marker[1] in (0xD9, 0xDA):
            break
        if marker[1] == 0x01 or 0xD0 <= marker[1] <= 0xD7:
            continue
        length = struct.unpack(">H", f.read(2))[0] - 2
        if marker[1] == 0xE1 and 0 < length <= 70000:
            data = f.read(length)
            if data.startswith(b"Exif\0\0") and exif is None:
                exif = _from_exif(data[6:])
            elif data.startswith(b"http://ns.adobe.com/xap/1.0/\0") and xmp is None:
                xmp = _from_xmp(data[29:].decode("utf-8", "ignore"))
        else:
            f.seek(length, os.SEEK_CUR)
    return exif if exif is not None else xmp


def embedded_taken(path: Path) -> float | None:
    """ファイルに埋め込まれた撮影日時。無ければ None。"""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
            if head == PNG_SIGNATURE:
                return _from_png(f)
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                return _from_jpeg(f)
    except (OSError, struct.error, ValueError):
        return None
    return None


def name_taken(name: str) -> float | None:
    """VRChat 形式のファイル名(VRChat_2026-09-13_21-04-00.123_1920x1080.png)の日時。"""
    m = VRCHAT_NAME.match(name)
    return _stamp(*m.groups()) if m else None


def taken(path: Path, stat) -> float:
    """撮影日時(§5.2.1)。ファイル(パス・更新時刻・大きさ)ごとに覚え、読み直すたびにファイルを開かない。"""
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _taken_lock:
        hit = _taken_cache.get(key)
    if hit is not None:
        return hit
    value = embedded_taken(path)
    if value is None:
        value = name_taken(path.name)
    if value is None:
        value = created(stat)
    with _taken_lock:
        if len(_taken_cache) >= TAKEN_CACHE_MAX:
            _taken_cache.clear()
        _taken_cache[key] = value
    return value


def pick_month(root: Path, months: list[str], current: str) -> tuple[str, list[dict]]:
    """表示できる最新の月: 今月以前の月フォルダ(新しい順)のうち、写真がある最初の月。
    どこにも無ければ今月以前で一番新しい月(それも無ければ一番古い月)。months は新しい順で、空にしない。"""
    start = next((i for i, m in enumerate(months) if m <= current), len(months) - 1)
    for m in months[start:]:
        rows = list_photos(root, m)
        if rows:
            return m, rows
    return months[start], list_photos(root, months[start])


def month_folders(root: Path) -> list[str]:
    try:
        return sorted((e.name for e in os.scandir(root) if e.is_dir() and MONTH.match(e.name)), reverse=True)
    except OSError:
        return []


def drives() -> list[str]:
    try:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
    except (OSError, AttributeError):
        return []
    return [f"{chr(65 + i)}:\\" for i in range(26) if mask >> i & 1]


def quick_places(vrchat_root: Path) -> list[dict]:
    """「よく使う場所」(§5.1.1)。VRChatの写真・ピクチャ・スクリーンショット・デスクトップ・ダウンロードと各ドライブ。
    VRChatの写真以外は、存在するものだけを出す。"""
    places = [{"key": "vrchat", "path": str(vrchat_root)}]
    for key, folder in (("pictures", known_pictures_folder()), ("screenshots", known_folder(SCREENSHOTS)),
                        ("desktop", known_folder(DESKTOP)), ("downloads", known_folder(DOWNLOADS))):
        if folder is not None and folder.is_dir() and not any(p["path"].lower() == str(folder).lower() for p in places):
            places.append({"key": key, "path": str(folder)})
    return places + [{"key": "drive", "path": d} for d in drives()]


def browse(path: Path) -> dict:
    """選んだフォルダのサブフォルダ(名前順。`.` / `$` で始まるものは出さない)。"""
    dirs = []
    try:
        for e in os.scandir(path):
            try:
                if e.is_dir() and not e.name.startswith((".", "$")):
                    dirs.append(e.name)
            except OSError:
                continue
    except OSError:
        return {"ok": False, "path": str(path), "dirs": [], "parent": str(path.parent)}
    return {"ok": True, "path": str(path), "parent": str(path.parent) if path.parent != path else "",
            "dirs": sorted(dirs, key=str.lower)}


def is_photo(path: Path) -> bool:
    return path.name.lower().endswith(EXTENSIONS) and not path.name.startswith(".") and path.is_file()


def in_place(root: Path, photo: Path, by_month: bool = True) -> bool:
    """表示している場所の写真か。by_month(VRChatの写真)なら場所そのものとその中の月のフォルダ、
    そうでなければ(選んだフォルダ)場所そのものだけ。"""
    parent = photo.parent
    try:
        return parent.samefile(root) or (by_month and MONTH.match(parent.name) is not None and parent.parent.samefile(root))
    except OSError:
        return False


def list_photos(root: Path, month: str) -> list[dict]:
    """その月(month が空ならフォルダそのもの)の写真(撮影日時の新しい順。§5.2.1)。"""
    if month and not MONTH.match(month):
        return []
    rows = []
    folder = root / month if month else root
    try:
        for e in os.scandir(folder):
            if e.is_file() and e.name.lower().endswith(EXTENSIONS):
                st = e.stat()
                rows.append({"name": e.name, "size": st.st_size, "taken": taken(folder / e.name, st), "mtime": st.st_mtime})
    except OSError:
        return []
    rows.sort(key=lambda r: (r["taken"], r["name"]), reverse=True)
    return rows


def cache_key(path: Path, extra: str = "") -> str:
    st = path.stat()
    return hashlib.sha1(f"{path}|{st.st_mtime_ns}|{st.st_size}|{extra}".encode("utf-8")).hexdigest()
