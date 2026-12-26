"""テスト用モックプラグイン(doc_v2/build/02_testing.md §2)。依存パッケージを持たない。

    --mode normal    hello を返し、--topic へ --rate 件/秒で publish する
    --mode silent    起動するが hello を送らない
    --mode crash     hello の後すぐ終了する
    --mode hang      shutdown を無視する
    --mode flood     受信側のキューを溢れさせる速度で publish する
    --mode violator  system. への発行と、宣言範囲外の ports を送る
    --mode echo      受信した封筒を --out のファイルへ1行ずつ書く
    --mode farewell  何も送らずに待ち、shutdown を受けたら --topic へ最後の1件を送ってから終わる
    --mode attention         hello の後に activity(活動中) と badge(2件) と notices を送る
    --mode attention_crash   attention と同じものを送ってから異常終了する
    --mode media     音の出力とマイク(ミュート中)の使用を知らせ、mute を受けたら切り替えて送り直す
    --mode settings  set_tool_settings で「一覧に表示」「自動起動」の変更を要求し、届いた tool_settings を log で返す
"""

import argparse
import os
import struct
import sys
import threading
import time
from multiprocessing.connection import Client

ap = argparse.ArgumentParser()
ap.add_argument("--mode", default="normal")
ap.add_argument("--topic", default="axis.out.pedal.accelerator")
ap.add_argument("--rate", type=float, default=50)
ap.add_argument("--out", default="")
a = ap.parse_args()

addr = os.environ["LAUNCHER_CONTROL_ADDR"]
key = bytes.fromhex(os.environ["LAUNCHER_AUTHKEY"])
link_addr = os.environ.get("LAUNCHER_LINK_ADDR")

ctrl = Client(addr, authkey=key)
if a.mode == "silent":
    time.sleep(60)
    sys.exit(0)
ctrl.send({"type": "hello", "name": "Mock", "version": "0.0.1", "pid": os.getpid()})
link = Client(link_addr, authkey=key) if link_addr else None
if a.mode == "crash":
    sys.exit(3)
if a.mode.startswith("attention"):
    ctrl.send({"type": "activity", "active": True, "label": "Streaming"})
    ctrl.send({"type": "badge", "kind": "message", "count": 2})
    ctrl.send({"type": "notices", "items": [{"text": "Battery low", "level": "warn"}, {"text": "", "level": "info"},
                                            {"text": "Odd", "level": "purple"}, "not a dict"]
                                           + [{"text": f"n{i}"} for i in range(12)]})
    if a.mode == "attention_crash":
        time.sleep(1)                           # 本体が受信し終えてから終了する
        sys.exit(3)

lock = threading.Lock()
stop = threading.Event()
media = {"audio": False, "mic": True}


def media_items():
    return [{"kind": k, "muted": v} for k, v in media.items()]


def send(msg):
    with lock:
        ctrl.send(msg)


def publish(topic, payload):
    t = topic.encode()
    link.send_bytes(bytes([len(t)]) + t + payload)


def publisher():
    if not link:
        return
    if a.mode == "violator":
        publish("system.out.fake", b"x")
        send({"type": "ports", "publish": [{"topic": "button.out.other.x", "kind": "button"}], "subscribe": []})
    interval = 0 if a.mode == "flood" else 1.0 / max(a.rate, 0.001)
    v = 0.0
    while not stop.is_set():
        v = (v + 0.01) % 1.0
        try:
            publish(a.topic, struct.pack("<f", v))
        except OSError:
            return
        if interval:
            time.sleep(interval)


def receiver():
    if not link or a.mode != "echo":
        return
    with open(a.out, "a", encoding="utf-8") as f:
        while not stop.is_set():
            try:
                raw = link.recv_bytes()
            except (EOFError, OSError):
                return
            n = raw[0]
            sender = raw[1:1 + n].decode()
            m = raw[1 + n]
            topic = raw[2 + n:2 + n + m].decode()
            f.write(f"{sender}\t{topic}\t{len(raw) - 2 - n - m}\n")
            f.flush()


if a.mode in ("normal", "flood", "violator"):
    threading.Thread(target=publisher, daemon=True).start()
threading.Thread(target=receiver, daemon=True).start()
if a.mode == "media":
    send({"type": "media", "items": [*media_items(), {"kind": "audio", "muted": True}, {"kind": "camera"}, "x"]})
if a.mode == "settings":
    send({"type": "set_tool_settings", "listed": False})
    send({"type": "set_tool_settings", "autostart": True})
    send({"type": "set_tool_settings", "listed": "no"})     # 不正な要求。error が返り、要求は積まれない

while True:
    try:
        msg = ctrl.recv()
    except (EOFError, OSError):
        break
    if msg.get("type") == "ping":
        send({"type": "pong", "seq": msg["seq"]})
    elif msg.get("type") == "mute" and a.mode == "media" and msg.get("kind") in media:
        media[msg["kind"]] = bool(msg.get("muted"))
        send({"type": "media", "items": media_items()})
    elif msg.get("type") in ("tool_settings", "error") and a.mode == "settings":
        send({"type": "log", "level": "info", "text": repr(sorted(msg.items()))})
    elif msg.get("type") == "shutdown" and a.mode != "hang":
        stop.set()
        if a.mode == "farewell":
            publish(a.topic, b"last")       # 終了直前の最後の一報(02_startup_contract.md §3.1)
        send({"type": "bye"})
        break
