"""共有サーバー3台(主・副・予備)の使い分け(doc_v2/standard_plugins/image_share/behaviour.md §6)。通信は行わない。

サーバーごとの状態(最後に確かめた結果)は次の形の dict で受け取る。
    {"reachable": True / False / None(まだ確かめていない), "error": "", "key": "ok" など,
     "maintenance": [{"start": 秒, "end": 秒, "message": ""}]}
"""

from __future__ import annotations

import datetime as dt

# アップロードに失敗したとき、次のサーバーで試し直す理由(サーバーに届かなかった・サーバー側の問題)。
# キーの期限切れ・大きすぎるなど、どのサーバーでも同じ結果になるものは試し直さない。
RETRY_CODES = ("network", "timeout", "server", "server_full")


def parse_time(value) -> float | None:
    """ISO 8601 の日時を UNIX 秒へ。時差の無い値は UTC とみなす(サーバーは時差付きで返す)。"""
    try:
        t = dt.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.timestamp()


def parse_maintenance(items) -> list[dict]:
    """サーバーの /api/v1/status の maintenance を検証する。開始・終了が読めないもの、終了が開始以前のものは捨てる。"""
    out = []
    for m in items if isinstance(items, list) else []:
        if not isinstance(m, dict):
            continue
        start, end = parse_time(m.get("start")), parse_time(m.get("end"))
        if start is None or end is None or end <= start:
            continue
        out.append({"start": start, "end": end, "message": str(m.get("message") or "")[:200]})
    return sorted(out, key=lambda m: m["start"])


def in_maintenance(status: dict, now: float) -> dict | None:
    """メンテナンス中(開始〜終了)なら、そのメンテナンス。"""
    return next((m for m in status.get("maintenance", []) if m["start"] <= now < m["end"]), None)


def avoided_by(status: dict, now: float, margin_h: float) -> dict | None:
    """使わない期間(開始の margin_h 時間前〜終了)に入っていれば、そのメンテナンス。

    共有した URL は保存期間のあいだ見られる必要があるので、メンテナンスの直前に共有したファイルが
    すぐ見られなくならないよう、開始より前から使わない。
    """
    return next((m for m in status.get("maintenance", []) if m["start"] - margin_h * 3600 <= now < m["end"]), None)


def candidates(statuses: list[dict], now: float, margin_h: float) -> list[int]:
    """アップロードを試す順(サーバーの番号)。同じ段の中では番号順(主 → 副 → 予備)。

    1. 接続できて、使わない期間に入っていない
    2. まだ確かめていないが、使わない期間に入っていない
    3. 接続できるが、メンテナンスの前(使わない期間に入っている)。他に無いときだけ使う
    4. 前回は接続できなかったが、メンテナンス中ではない(回線が戻っていることがあるので最後に試す)
    メンテナンス中のサーバーは使わない。
    """
    tiers: list[list[int]] = [[], [], [], []]
    for i, s in enumerate(statuses):
        if in_maintenance(s, now):
            continue
        avoided = avoided_by(s, now, margin_h) is not None
        if s.get("reachable") is True:
            tiers[2 if avoided else 0].append(i)
        elif s.get("reachable") is None and not avoided:
            tiers[1].append(i)
        else:
            tiers[3].append(i)
    return [i for tier in tiers for i in tier]


def unusable(statuses: list[dict], now: float) -> list[int]:
    """使えないサーバーの番号: 接続できない、またはメンテナンス中。
    すべてのサーバーが使えないときだけ警告にする(§5.6)。まだ確かめていないサーバーは使えないとはみなさない。"""
    return [i for i, s in enumerate(statuses) if s.get("reachable") is False or in_maintenance(s, now) is not None]
