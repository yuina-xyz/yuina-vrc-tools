"""心拍数の解析・複数デバイスからの選択・再接続の待ち時間・警告の判定(doc_v2/standard_plugins/heart_rate/behaviour.md §2〜§5.5)。

BLE の通信は行わない。
"""

from __future__ import annotations

HR_MAX = 255
RSSI_STALE_S = 30.0                        # 広告がこの時間届かなければ受信感度を「不明」にする
RSSI_BARS = (-65, -75, -85)                # アンテナの段数の境目(dBm)。これ以上なら 4 / 3 / 2 本、下回れば 1 本


def parse_measurement(data: bytes) -> tuple[int | None, bool | None]:
    """Heart Rate Measurement(0x2A37)。(心拍数, センサー接触) を返す。接触を報告しない機器は None。

    flags bit0: 心拍数が uint16 / bit1: 接触を検出 / bit2: 接触の報告に対応
    """
    if len(data) < 2:
        return None, None
    flags = data[0]
    if flags & 0x01:
        if len(data) < 3:
            return None, None
        bpm = int.from_bytes(data[1:3], "little")
    else:
        bpm = data[1]
    contact = bool(flags & 0x02) if flags & 0x04 else None
    return bpm, contact


class Device:
    def __init__(self, address: str, name: str) -> None:
        self.address = address
        self.name = name
        self.connected = False
        self.bpm: int | None = None
        self.contact: bool | None = None
        self.battery: int | None = None
        self.last_valid: float | None = None       # 最後に使える値を受け取った時刻
        self.receiving_since: float | None = None  # 途切れずに受け取り続けている起点
        self.last_packet: float | None = None      # 最後に通知を受け取った時刻(値が使えなくても数える。無通知の検出用)
        self.rssi: int | None = None               # 最後に受け取った広告の受信感度(dBm)
        self.rssi_at: float | None = None

    def on_advert(self, rssi: int | None, now: float) -> None:
        if rssi is not None:
            self.rssi, self.rssi_at = rssi, now

    def signal(self, now: float) -> int | None:
        """受信感度(dBm)。広告が RSSI_STALE_S 届いていなければ None(接続中に広告を止める機器もある)。"""
        return self.rssi if self.rssi_at is not None and now - self.rssi_at <= RSSI_STALE_S else None

    def on_connected(self, now: float) -> None:
        self.connected = True
        self.last_packet = now                      # 無通知の時間は接続した時点から測る

    def silent_for(self, now: float) -> float:
        """接続してから通知が届いていない時間。未接続なら 0。"""
        return now - self.last_packet if self.connected and self.last_packet is not None else 0.0

    def on_measurement(self, bpm: int | None, contact: bool | None, now: float, timeout_s: float) -> None:
        self.last_packet = now
        self.contact = contact
        if bpm is None or bpm <= 0 or contact is False:
            return                                  # 0 や接触なしの値は「取得できていない」扱い
        if not self.receiving(now, timeout_s):
            self.receiving_since = now
        self.bpm, self.last_valid = bpm, now

    def on_disconnected(self) -> None:
        self.connected = False
        self.last_valid = self.receiving_since = self.last_packet = None

    def receiving(self, now: float, timeout_s: float) -> bool:
        return self.last_valid is not None and now - self.last_valid <= timeout_s


class Selector:
    """使うデバイスを選ぶ。順位は「取得できている → 接続中 → 優先順位(並び順)」。"""

    def __init__(self, timeout_s: float = 60.0, switch_delay_s: float = 15.0) -> None:
        self.timeout_s = timeout_s
        self.switch_delay_s = switch_delay_s
        self.selected: str | None = None

    def choose(self, devices: list[Device], now: float) -> Device | None:
        rank = {d.address: (not d.connected, i) for i, d in enumerate(devices)}
        receiving = [d for d in devices if d.receiving(now, self.timeout_s)]
        if not receiving:
            self.selected = None
            return None
        best = min(receiving, key=lambda d: rank[d.address])
        current = next((d for d in receiving if d.address == self.selected), None)
        if current is None:
            self.selected = best.address                  # 使っていたデバイスが途切れたら、すぐ次へ移る
            return best
        if best is not current and rank[best.address] < rank[current.address] \
                and now - best.receiving_since >= self.switch_delay_s:
            self.selected = best.address                  # 上位が戻ってきたら、安定してから戻す
            return best
        return current


class Backoff:
    """再接続までの待ち時間。first 秒から倍々に増やし、maximum 秒で止める。値を受け取れたら reset() で戻す。

    接続した直後に切れる状態で短い間隔の再試行を繰り返さないよう、接続できた時点ではなく値が届いた時点で戻す。
    """

    def __init__(self, first_s: float = 2.0, maximum_s: float = 30.0) -> None:
        self.first_s = first_s
        self.maximum_s = maximum_s
        self.attempts = 0

    def next(self) -> float:
        delay = min(self.maximum_s, self.first_s * 2 ** self.attempts)
        if delay < self.maximum_s:
            self.attempts += 1
        return delay

    def reset(self) -> None:
        self.attempts = 0


class Health:
    """左ペインの警告(黄)。心拍数を取得できているデバイスが無い状態が grace_s 続いたら警告にする。

    起動直後とデバイスを追加した直後は、接続にかかる時間として grace_s だけ待つ。
    取得できているかは Device.receiving(値が届いてから receive_timeout_s 以内)で判断するので、
    値が途切れてから警告になるまでの時間は receive_timeout_s になる。
    """

    def __init__(self, now: float) -> None:
        self.started = now

    def restart(self, now: float) -> None:
        self.started = now

    def warn(self, any_receiving: bool, now: float, grace_s: float) -> bool:
        return not any_receiving and now - self.started >= grace_s


def clamp_bpm(bpm: int) -> int:
    return max(0, min(HR_MAX, int(bpm)))


def rssi_level(rssi: int | None) -> int:
    """アンテナの本数(0〜4)。0 は受信感度が分からないとき。"""
    if rssi is None:
        return 0
    return 4 - sum(1 for edge in RSSI_BARS if rssi < edge)
