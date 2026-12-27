"""画像共有の判定部分(プロセスを起動しない)。"""

import struct

import pytest

from plugin_loader import _load


# ---- 画像共有: 表示できる最新の月(空の月・無い月は選ばない) ----
def test_image_share_pick_month(tmp_path):
    photos = _load("image_share", "photos")
    for m in ("2026-10", "2026-09", "2026-08", "2026-07"):
        (tmp_path / m).mkdir()
    (tmp_path / "2026-07" / "a.png").write_bytes(b"x")
    (tmp_path / "2026-10" / "future.png").write_bytes(b"x")                          # 今月より先の月は選ばない
    (tmp_path / "Screenshots").mkdir()
    months = photos.month_folders(tmp_path)
    assert months == ["2026-10", "2026-09", "2026-08", "2026-07"]                      # 無い月(今月)は含めない
    month, rows = photos.pick_month(tmp_path, months, "2026-09")
    assert month == "2026-07" and [r["name"] for r in rows] == ["a.png"]
    assert photos.pick_month(tmp_path, months, "2026-12")[0] == "2026-10"             # 今月のフォルダが無ければ前の月から
    (tmp_path / "2026-09" / "b.jpg").write_bytes(b"x")
    assert photos.pick_month(tmp_path, months, "2026-09")[0] == "2026-09"
    assert photos.pick_month(tmp_path, ["2026-11"], "2026-09")[0] == "2026-11"        # 今月以前が無ければ一番古い月
    assert photos.browse(tmp_path)["dirs"] == ["2026-07", "2026-08", "2026-09", "2026-10", "Screenshots"]
    assert photos.in_place(tmp_path, tmp_path / "2026-07" / "a.png")                 # VRChatの写真: 月のフォルダの写真も表示中の場所の写真
    assert not photos.in_place(tmp_path, tmp_path / "2026-07" / "a.png", by_month=False)   # 選んだフォルダ: そのフォルダだけ
    assert photos.in_place(tmp_path / "2026-07", tmp_path / "2026-07" / "a.png", by_month=False)
    assert not photos.in_place(tmp_path / "2026-07", tmp_path / "x.png")              # 場所の外は指せない


def test_image_share_library(tmp_path):
    lib_mod = _load("image_share", "library")
    lib = lib_mod.Library(tmp_path / "library.json")
    lib.add_folder_history(r"C:\Photos\A")
    lib.add_folder_history(r"C:\Photos\B")
    lib.add_folder_history(r"c:\photos\a\\")                                         # 同じフォルダは1件にまとめて先頭へ
    assert lib.folder_history == [r"c:\photos\a", r"C:\Photos\B"]
    lib.set_folder_favorite(r"C:\Photos\B", True)
    assert lib.recent_folders() == [r"c:\photos\a"]                                  # お気に入りのフォルダは履歴に出さない
    for i in range(12):
        lib.add_folder_history(rf"D:\F{i}")
    assert len(lib.recent_folders()) == 10

    lib.add_photo_history(r"C:\p\1.png", 90, "image", "https://s/1.jpg", now=1)
    lib.set_photo_favorite(r"C:\p\1.png", True, now=2)
    lib.add_photo_history(r"C:\p\2.png", 0, "video", "https://s/2.mp4", now=3)
    lib.add_photo_history(r"C:\P\1.PNG", 270, "video", "https://s/3.mp4", now=4)    # 同じ写真は最後の回転で先頭へ
    assert [(r["path"], r["rotation"]) for r in lib.photo_history] == [(r"C:\P\1.PNG", 270), (r"C:\p\2.png", 0)]
    assert lib.is_photo_favorite(r"c:\p\1.png") and lib.knows_photo(r"C:\p\2.png") and not lib.knows_photo(r"C:\p\3.png")
    lib.add_photo_history(r"C:\p\4.png", 90, "image", "", now=5, flip_h=True)      # 反転も残す
    assert lib.history_entry(r"C:\p\4.png")["flip_h"] and not lib.history_entry(r"C:\p\4.png")["flip_v"]
    for i in range(310):
        lib.add_photo_history(rf"C:\q\{i}.png", 0, "image", "", now=10 + i)
    assert len(lib.photo_history) == 300

    lib.save()
    again = lib_mod.Library(tmp_path / "library.json")
    assert again.photo_history == lib.photo_history and again.folder_favorites == [r"C:\Photos\B"]
    again.remove_folder_history(None)
    assert again.folder_history == []
    removed = again.remove_photo_history(r"c:\Q\308.PNG")                          # 1件だけ消す(元の位置と行を返す)
    assert removed[0] == 1 and len(again.photo_history) == 299 and again.history_entry(r"C:\q\308.png") is None
    assert again.remove_photo_history(r"C:\nothing.png") is None
    assert again.restore_photo_history(removed[1], removed[0])                       # 元の位置へ戻す
    assert again.photo_history[1]["path"] == r"C:\q\308.png" and len(again.photo_history) == 300
    assert not again.restore_photo_history(removed[1], 0)                            # もうある写真は戻さない
    again.remove_photo_history(None)
    assert again.photo_history == []


def test_image_share_history_url_expiry():
    lib = _load("image_share", "library").Library(None)
    lib.add_photo_history(r"C:\p\a.png", 0, "image", "https://s/a.jpg", now=0, expires_at=0)        # 期限が不明
    lib.add_photo_history(r"C:\p\b.png", 0, "image", "https://s/b.jpg", now=0, expires_at=1800)     # サーバーの期限が先に来る
    assert not lib.expire_urls(3600, now=1799)
    assert lib.expire_urls(3600, now=1800)
    assert lib.history_entry(r"C:\p\b.png")["url"] == "" and lib.history_entry(r"C:\p\a.png")["url"]
    assert lib.expire_urls(3600, now=3600)                                           # 残す時間を過ぎた
    assert lib.history_entry(r"C:\p\a.png")["url"] == "" and len(lib.photo_history) == 2   # 行は残す
    assert not lib.expire_urls(3600, now=9999)


# ---- 画像共有: 撮影日時(埋め込み情報 → VRChat のファイル名 → OS の作成日時) ----
def _tiff_exif(date: bytes, offset: bytes = b"") -> bytes:
    """IFD0 に ExifIFD へのポインタだけ、ExifIFD に DateTimeOriginal(と OffsetTimeOriginal)を持つ TIFF。"""
    tags = [(0x9003, date + b"\0")] + ([(0x9011, offset + b"\0")] if offset else [])
    exif_at = 8 + 2 + 12 + 4
    data_at = exif_at + 2 + 12 * len(tags) + 4
    ifd0 = struct.pack("<H", 1) + struct.pack("<HHII", 0x8769, 4, 1, exif_at) + b"\0\0\0\0"
    entries, blob = b"", b""
    for tag, value in tags:
        entries += struct.pack("<HHII", tag, 2, len(value), data_at + len(blob))
        blob += value
    return b"II*\0" + struct.pack("<I", 8) + ifd0 + struct.pack("<H", len(tags)) + entries + b"\0\0\0\0" + blob


def _png(*chunks) -> bytes:
    import zlib
    body = b"".join(struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d)) for k, d in chunks)
    return b"\x89PNG\r\n\x1a\n" + body


def test_image_share_taken_time(tmp_path):
    import datetime as dt
    import os
    photos = _load("image_share", "photos")
    local = lambda *a: dt.datetime(*a).timestamp()                                  # noqa: E731
    ihdr = (b"IHDR", b"\0" * 13)
    idat = (b"IDAT", b"\0" * 5000)
    iend = (b"IEND", b"")

    jpg = tmp_path / "exif.jpg"                                                      # JPEG の EXIF(時差あり)
    app1 = b"Exif\0\0" + _tiff_exif(b"2026:09:13 21:04:05", b"+09:00")
    jpg.write_bytes(b"\xff\xd8\xff\xe1" + (len(app1) + 2).to_bytes(2, "big") + app1 + b"\xff\xda\0\0")
    assert photos.embedded_taken(jpg) == dt.datetime(2026, 9, 13, 12, 4, 5, tzinfo=dt.timezone.utc).timestamp()

    xmp = ('<x:xmpmeta><rdf:Description xmp:CreateDate="2026-09-12T10:20:30.5+09:00"/></x:xmpmeta>').encode()
    png = tmp_path / "VRChat_2020-01-01_00-00-00.000_1920x1080.png"               # 埋め込み(画像のデータの後ろの XMP)を名前より優先
    png.write_bytes(_png(ihdr, idat, (b"iTXt", b"XML:com.adobe.xmp\0\0\0\0\0" + xmp), iend))
    assert photos.embedded_taken(png) == dt.datetime(2026, 9, 12, 1, 20, 30, 500000, tzinfo=dt.timezone.utc).timestamp()

    exif_png = tmp_path / "exif.png"
    exif_png.write_bytes(_png(ihdr, (b"eXIf", _tiff_exif(b"2026:08:01 08:00:00")), idat, iend))
    assert photos.embedded_taken(exif_png) == local(2026, 8, 1, 8, 0, 0)            # 時差が無ければこの PC の時刻

    named = tmp_path / "VRChat_2026-09-13_21-04-00.123_1920x1080.png"               # 埋め込みが無ければ VRChat のファイル名
    named.write_bytes(_png(ihdr, idat, iend))
    assert photos.embedded_taken(named) is None
    assert photos.taken(named, named.stat()) == local(2026, 9, 13, 21, 4, 0, 123000)

    plain = tmp_path / "shot.png"                                                    # どちらも無ければ OS の作成日時
    plain.write_bytes(b"not an image")
    assert photos.taken(plain, plain.stat()) == photos.created(plain.stat())
    assert photos.name_taken("VRChat_2026-13-40_00-00-00.png") is None               # ありえない日付は使わない

    os.utime(named, (0, 0))
    names = [r["name"] for r in photos.list_photos(tmp_path, "")]                   # 一覧は撮影日時の新しい順
    assert [n for n in names if n in (named.name, png.name, exif_png.name)] == [named.name, png.name, exif_png.name]


def test_image_share_server_choice():
    sv = _load("image_share", "servers")
    h = 3600
    maint = sv.parse_maintenance([{"start": "1970-01-01T10:00:00+00:00", "end": "1970-01-01T12:00:00Z"},
                                  {"start": "bad", "end": "x"}, {"start": "1970-01-02T00:00:00", "end": "1970-01-01T00:00:00"}])
    assert maint == [{"start": 10 * h, "end": 12 * h, "message": ""}]              # 読めないもの・逆転したものは捨てる
    ok = {"reachable": True, "maintenance": []}
    planned = {"reachable": True, "maintenance": maint}
    assert sv.candidates([ok, ok, ok], 0, 8) == [0, 1, 2]                           # 主 → 副 → 予備の順
    assert sv.candidates([planned, ok], 1 * h, 8) == [0, 1]                         # 開始の8時間より前なら使う
    assert sv.candidates([planned, ok], 2 * h, 8) == [1, 0]                         # 8時間前からは予備を使う(他に無いときだけ戻す)
    assert sv.candidates([planned, ok], 11 * h, 8) == [1]                           # メンテナンス中は使わない
    assert sv.candidates([planned, ok], 12 * h, 8) == [0, 1]                        # 終わったら戻す
    down = {"reachable": False, "maintenance": []}
    unknown = {"reachable": None, "maintenance": []}
    assert sv.candidates([down, unknown], 0, 8) == [1, 0]                           # 接続できなかったサーバーは最後に試す
    assert sv.candidates([down, down, ok], 0, 8) == [2, 0, 1]                       # 主・副に接続できなければ予備を先に試す
    # 警告は3台とも使えない(接続できない・メンテナンス中)ときだけ。まだ確かめていないサーバーは使えないとみなさない
    assert sv.unusable([down, ok, ok], 0) == [0]
    assert sv.unusable([down, planned, unknown], 11 * h) == [0, 1]
    assert sv.unusable([down, planned, down], 11 * h) == [0, 1, 2]
    assert sv.unusable([down, planned, down], 1 * h) == [0, 2]                      # メンテナンスの前は使える


def test_image_share_edits():
    ed = _load("image_share", "edits")
    assert ed.normalize(None) == {"rot": 0, "fh": False, "fv": False, "crop": None, "adj": None}
    assert ed.normalize("not json")["rot"] == 0
    e = ed.normalize('{"rot": 450, "fh": 1, "crop": {"x": 0.5, "y": -1, "w": 0.9, "h": 0.25}, "adj": {"hue": 999, "effect": "x"}}')
    assert e["rot"] == 270 and e["fh"] and not e["fv"]
    assert e["crop"] == {"x": 0.5, "y": 0.0, "w": 0.5, "h": 0.25}                 # はみ出した分は詰める
    assert e["adj"]["hue"] == 180 and e["adj"]["effect"] == "none"
    assert ed.normalize({"crop": {"x": 0, "y": 0, "w": 1, "h": 1}})["crop"] is None    # 全体は切り抜かない
    assert ed.normalize({"crop": {"x": 0, "y": 0, "w": 0.01, "h": 1}})["crop"] is None # 小さすぎる範囲は無視する
    assert ed.normalize({"adj": {"brightness": 0, "effect": "none"}})["adj"] is None   # 変えないなら調整なし
    assert ed.normalize({"adj": {"effect": "sepia"}})["adj"]["effect"] == "sepia"


def test_image_share_convert_edits(tmp_path):
    Image = pytest.importorskip("PIL.Image")                                        # プラグインの環境にだけ入っている
    ed = _load("image_share", "edits")
    conv = _load("image_share", "convert")
    im = Image.new("RGB", (40, 20), (200, 100, 50))
    im.putpixel((0, 0), (255, 0, 0))                                                # 左上だけ赤
    src = tmp_path / "a.png"
    im.save(src)
    out = conv.edited_base(src, ed.normalize({"rot": 90}))
    assert out.size == (20, 40) and out.getpixel((19, 0)) == (255, 0, 0)            # 右回転で左上は右上へ
    out = conv.edited_base(src, ed.normalize({"fh": True, "fv": True}))
    assert out.getpixel((39, 19)) == (255, 0, 0)
    out = conv.edited_base(src, ed.normalize({"crop": {"x": 0.5, "y": 0, "w": 0.5, "h": 0.5}}))
    assert out.size == (20, 10)
    mono = conv.adjust(im, ed.normalize({"adj": {"effect": "mono"}})["adj"])
    r, g, b = mono.getpixel((5, 5))
    assert r == g == b
    inv = conv.adjust(im, ed.normalize({"adj": {"effect": "invert"}})["adj"])
    assert inv.getpixel((5, 5)) == (55, 155, 205)
    for k in ("brightness", "contrast", "saturation", "hue", "gamma", "temperature"):
        assert conv.adjust(im, ed.normalize({"adj": {k: 50}})["adj"]).size == im.size
    warm = conv.adjust(im, ed.normalize({"adj": {"temperature": 100}})["adj"]).getpixel((5, 5))
    assert warm[0] >= 200 and warm[2] < 50                                          # 暖色は赤を上げ、青を下げる
    data, size = conv.to_jpeg(src, ed.normalize({"rot": 90, "crop": {"x": 0, "y": 0, "w": 0.5, "h": 0.5}}))
    assert data[:2] == b"\xff\xd8" and size == (10, 20)


def test_image_share_qr_order_and_urls():
    Image = pytest.importorskip("PIL.Image")
    qr = _load("image_share", "qr")
    from types import SimpleNamespace as NS

    def code(text, x, y, size=100, valid=True):                                    # (x, y) は左上
        pt = lambda px, py: NS(x=px, y=py)
        pos = NS(top_left=pt(x, y), top_right=pt(x + size, y), bottom_right=pt(x + size, y + size), bottom_left=pt(x, y + size))
        return NS(text=text, position=pos, valid=valid)

    found = [code("C", 50, 400), code("https://b.example/", 600, 20), code("https://a.example/x?y=1", 30, 40),
             code("https://a.example/x?y=1", 900, 900), code("bad", 0, 0, valid=False), code("", 5, 5)]
    calls = []
    read = lambda im: calls.append(im.size) or found
    out = qr.scan(Image.new("RGB", (2000, 1200)), read)
    # 上から下、同じ段(高さの差が QR コードの半分まで)は左から右。同じ中身・読めなかったもの・空は除く
    assert [c["text"] for c in out] == ["https://a.example/x?y=1", "https://b.example/", "C"]
    assert [c["url"] for c in out] == [True, True, False]
    assert calls == [(2000, 1200)]
    calls.clear()
    assert qr.scan(Image.new("RGB", (800, 600)), lambda im: calls.append(im.size) or []) == []
    assert calls == [(800, 600), (1600, 1200)]                                       # 小さい画像は2倍にして読み直す
    assert not qr.is_url("javascript:alert(1)") and not qr.is_url("ftp://a.example/")
    assert not qr.is_url("https://a.example/ x") and not qr.is_url("https://")
    assert qr.is_url(" HTTPS://a.example ")
