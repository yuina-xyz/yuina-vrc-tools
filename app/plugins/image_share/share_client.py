"""画像共有サーバーへのアップロード(doc_v2/server/image_share_server.md §3)。

APP_KEY はプラグインの更新ごとに差し替える。サーバーは新しい方から数世代のキーを受け付け、
それより古いキーを拒否する(426)。キーは秘密ではなく、「このプラグインから来た」ことを示す目印である。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request

APP_KEY = "3vRMne7TBU_hcJ9x1-ECzuH6xSImnP2X"
# 主サーバー・副サーバー・予備サーバーの順(この順に優先して使う)
DEFAULT_SERVERS = ("https://image-share-t1.skuro.net", "https://image-share-t2.skuro.net", "https://image-share-t3.skuro.net")
UPLOAD_PATH = "/api/v1/upload"
STATUS_PATH = "/api/v1/status"
TYPES = {"image": "image/jpeg", "video": "video/mp4"}
# サーバーの上限と同じ。超えたものを送ると、サーバーは本文を読まずに切断するため理由が伝わらない
LIMITS = {"image": 2_000_000, "video": 5_000_000}


class ShareError(Exception):
    """code はメッセージキーの末尾(`error.<code>`)。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


STATUS_CODES = {400: "rejected", 401: "key_missing", 403: "key_unknown", 413: "too_large", 415: "rejected",
                426: "key_expired", 429: "rate_limited", 507: "server_full"}


def upload(server: str, kind: str, data: bytes, client: str, timeout_s: float) -> dict:
    """アップロードし、サーバーの応答(`url` / `id` / `expires_at`)を返す。"""
    if len(data) > LIMITS[kind]:
        raise ShareError("too_large", f"{len(data)} bytes")
    req = urllib.request.Request(server.rstrip("/") + UPLOAD_PATH, data=data, method="POST", headers={
        "Content-Type": TYPES[kind], "X-VShare-Key": APP_KEY, "X-VShare-Client": client,
        "User-Agent": client})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise ShareError(STATUS_CODES.get(e.code, "server"), f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ShareError("network", str(getattr(e, "reason", e))) from e
    except ValueError as e:
        raise ShareError("server", "invalid response") from e
    if not isinstance(body, dict) or not str(body.get("url", "")).startswith("https://"):
        raise ShareError("server", "invalid response")
    return body


def fetch_status(server: str, client: str, timeout_s: float) -> dict:
    """サーバーの状態(サーバー仕様 §3.1)。接続できなければ reachable=False と理由を返す(例外にしない)。

    返す形: {"reachable": bool, "error": str, "key": "ok" / "missing" / "unknown" / "expired" / "",
             "maintenance": [サーバーの応答のまま]}
    """
    req = urllib.request.Request(server.rstrip("/") + STATUS_PATH, method="GET", headers={
        "X-VShare-Key": APP_KEY, "X-VShare-Client": client, "User-Agent": client})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            body = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return {"reachable": False, "error": f"HTTP {e.code}", "key": "", "maintenance": []}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"reachable": False, "error": str(getattr(e, "reason", e)), "key": "", "maintenance": []}
    except ValueError:
        return {"reachable": False, "error": "invalid response", "key": "", "maintenance": []}
    if not isinstance(body, dict):
        return {"reachable": False, "error": "invalid response", "key": "", "maintenance": []}
    return {"reachable": True, "error": "", "key": str(body.get("key") or ""), "maintenance": body.get("maintenance") or []}


def confirm(url: str, timeout_s: float) -> None:
    """ダウンロードできる状態になったことを HEAD で確かめる。"""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "image_share"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            if r.status != 200:
                raise ShareError("not_ready", f"HTTP {r.status}")
    except urllib.error.HTTPError as e:
        raise ShareError("not_ready", f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ShareError("network", str(getattr(e, "reason", e))) from e
