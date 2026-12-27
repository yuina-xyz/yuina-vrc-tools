# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 yuina
"""XSOverlay の通知(UDP の JSON。既定 127.0.0.1:42069)。

通知プラグインができるまでの間、通知を出すプラグインがそれぞれ同じものを同梱する
(doc_v2/policy/roadmap.md §7)。
"""

from __future__ import annotations

import json
import socket


def notify(host: str, port: int, title: str, content: str, source_app: str,
           timeout_s: float = 5.0, volume: float = 0.5, height: float = 120.0) -> str:
    """送れたら空文字、失敗したら理由を返す。届いたかどうかは分からない(UDP)。"""
    payload = {"messageType": 1, "index": 0, "title": title, "content": content, "height": height,
               "sourceApp": source_app, "timeout": timeout_s, "volume": volume,
               "audioPath": "default" if volume > 0 else "", "opacity": 1.0,
               "useBase64Icon": False, "icon": ""}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(json.dumps(payload).encode("utf-8"), (host, int(port)))
    except OSError as e:
        return str(e)
    return ""
