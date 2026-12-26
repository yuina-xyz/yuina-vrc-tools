"""設定・プロファイル・OSC割り当ての純粋なロジック(doc_v2/standard_plugins/slimevr_control/behaviour.md §4 / §8 / config.md §1)。

ここには通信を書かない。実サーバーが無くても `_selftest.py` から全部試せるようにするため。
プロファイルの適用が「完全置換」であること(§5.4)と、OSC の暴発対策(§5.8)がこのファイルの肝。
"""

from __future__ import annotations

import json
import time

import mount_math as M

PARAM_PREFIX = "/avatar/parameters/"
TOPIC_PREFIX = "osc.out.vrc" + PARAM_PREFIX
# OSC の番号はプロファイルの並び順そのもの(1番目 = 1)。9番目から先は OSC からは呼べない
MAX_PROFILE_NUMBER = 8

RESET_TYPES = ("yaw", "full", "mounting")
RESET_TARGETS = {
    "all": [],
    "feet": ["LEFT_FOOT", "RIGHT_FOOT"],
    "lower": ["WAIST", "HIP", "LEFT_UPPER_LEG", "RIGHT_UPPER_LEG",
              "LEFT_LOWER_LEG", "RIGHT_LOWER_LEG", "LEFT_FOOT", "RIGHT_FOOT"],
    "upper": ["CHEST", "UPPER_CHEST", "NECK", "LEFT_SHOULDER", "RIGHT_SHOULDER",
              "LEFT_UPPER_ARM", "RIGHT_UPPER_ARM", "LEFT_LOWER_ARM", "RIGHT_LOWER_ARM",
              "LEFT_HAND", "RIGHT_HAND"],
}
# 「ボディ」= 足を除いた全部位(マウントリセットの行。§8.1)。lower/upper から作って二重管理を避ける
RESET_TARGETS["body"] = [part for part in RESET_TARGETS["lower"] + RESET_TARGETS["upper"]
                        if part not in ("LEFT_FOOT", "RIGHT_FOOT")]

DEFAULT_RULES = [
    {"enabled": True, "param": "SlimeVR/Profile", "type": "int", "trigger": "changed",
     "op": "apply_profile", "args": {"number": "$value"}},
    {"enabled": True, "param": "SlimeVR/ResetYaw", "type": "bool", "trigger": "rise",
     "op": "reset", "args": {"type": "yaw", "target": "all"}},
    {"enabled": True, "param": "SlimeVR/ResetFull", "type": "bool", "trigger": "rise",
     "op": "reset", "args": {"type": "full", "target": "all"}},
    {"enabled": True, "param": "SlimeVR/ResetMounting", "type": "bool", "trigger": "rise",
     "op": "reset", "args": {"type": "mounting", "target": "all"}},
    {"enabled": True, "param": "SlimeVR/ResetFeet", "type": "bool", "trigger": "rise",
     "op": "reset", "args": {"type": "mounting", "target": "feet"}},
    {"enabled": True, "param": "SlimeVR/Pause", "type": "bool", "trigger": "value",
     "op": "pause_tracking", "args": {"paused": "$value"}},
]

DEFAULT_CONFIG = {
    "schema_version": 1,
    "server_url": "ws://127.0.0.1:21110",
    "verify_after_apply": True,
    "reset_delay_s": {"yaw": 0.0, "full": 3.0, "mounting": 3.0},
    "reset_response_timeout_s": 10.0,
    "osc": {"enabled": True, "cooldown_s": 1.5, "startup_ignore_s": 1.0, "rules": DEFAULT_RULES},
}
LIMITS = {
    "reset_response_timeout_s": (3.0, 60.0),
    "osc.cooldown_s": (0.0, 10.0),
    "osc.startup_ignore_s": (0.0, 10.0),
}


def _clamp(value, lo, hi, fallback):
    try:
        return max(lo, min(hi, float(value)))
    except (TypeError, ValueError):
        return fallback


def validate_config(data) -> dict:
    """保存された設定を既定値で埋め、範囲外を丸める。未知のキーは捨てる。"""
    src = data if isinstance(data, dict) else {}
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))

    url = str(src.get("server_url") or "").strip()
    if url.startswith("ws://") or url.startswith("wss://"):
        cfg["server_url"] = url
    cfg["verify_after_apply"] = bool(src.get("verify_after_apply", True))
    cfg["reset_response_timeout_s"] = _clamp(src.get("reset_response_timeout_s"), 3.0, 60.0,
                                             DEFAULT_CONFIG["reset_response_timeout_s"])
    delays = src.get("reset_delay_s") if isinstance(src.get("reset_delay_s"), dict) else {}
    for key in RESET_TYPES:
        cfg["reset_delay_s"][key] = _clamp(delays.get(key), 0.0, 10.0, DEFAULT_CONFIG["reset_delay_s"][key])

    osc = src.get("osc") if isinstance(src.get("osc"), dict) else {}
    cfg["osc"]["enabled"] = bool(osc.get("enabled", True))
    cfg["osc"]["cooldown_s"] = _clamp(osc.get("cooldown_s"), 0.0, 10.0, DEFAULT_CONFIG["osc"]["cooldown_s"])
    cfg["osc"]["startup_ignore_s"] = _clamp(osc.get("startup_ignore_s"), 0.0, 10.0,
                                            DEFAULT_CONFIG["osc"]["startup_ignore_s"])
    if isinstance(osc.get("rules"), list):
        cfg["osc"]["rules"] = [r for r in (clean_rule(x) for x in osc["rules"]) if r]
    return cfg


def clean_rule(rule):
    """OSC割り当ての1行を正す。使えない行は None(捨てる)。"""
    if not isinstance(rule, dict):
        return None
    param = str(rule.get("param") or "").strip().lstrip("/")
    if param.startswith("avatar/parameters/"):
        param = param[len("avatar/parameters/"):]
    op = rule.get("op")
    if not param or op not in OPS:
        return None
    kind = rule.get("type") if rule.get("type") in ("bool", "int", "float") else "bool"
    trigger = rule.get("trigger") if rule.get("trigger") in ("rise", "changed", "value") else "rise"
    args = rule.get("args") if isinstance(rule.get("args"), dict) else {}
    return {"enabled": bool(rule.get("enabled", True)), "param": param, "type": kind,
            "trigger": trigger, "op": op, "args": args}


OPS = ("apply_profile", "reset", "clear_mounting", "pause_tracking", "clear_drift", "reload")


# ---------------------------------------------------------------------------
# プロファイル
# ---------------------------------------------------------------------------
def clean_slot(entry) -> dict:
    src = entry if isinstance(entry, dict) else {}
    return {"body_part": str(src.get("body_part") or "NONE"),
            "mount": M.clean_mount(src.get("mount")),
            "custom_name": str(src.get("custom_name") or "")[:64],
            "auto_name": str(src.get("auto_name") or "")[:64]}


def clean_profiles(data) -> dict:
    """保存ファイルを正す。OSC の番号は持たない(並び順がそのまま番号になる)。"""
    src = data if isinstance(data, dict) else {}
    out = []
    for item in (src.get("profiles") or []):
        if not isinstance(item, dict):
            continue
        slots = item.get("slots") if isinstance(item.get("slots"), dict) else {}
        out.append({"name": str(item.get("name") or "")[:64] or "profile",
                    "slots": {str(k): clean_slot(v) for k, v in slots.items()}})
    return {"schema_version": 1, "profiles": out}


def profile_number(index: int):
    """並び順から OSC の番号を出す。9番目から先は OSC から呼べないので None。"""
    return index + 1 if 0 <= index < MAX_PROFILE_NUMBER else None


def find_profile(store: dict, number=None, name=None):
    """番号(並び順)か名前でプロファイルを探す。返り値は (profile, index)。"""
    profiles = store.get("profiles", [])
    if number is not None:
        try:
            index = int(number) - 1
        except (TypeError, ValueError):
            index = -1
        if 0 <= index < min(len(profiles), MAX_PROFILE_NUMBER):
            return profiles[index], index
    if name is not None:
        for index, profile in enumerate(profiles):
            if profile.get("name") == name:
                return profile, index
    return None, -1


def slots_from_snapshot(snapshot: dict) -> dict:
    """いまの割り当てをプロファイルの `slots` の形にする。

    物理トラッカー(`is_imu`)だけを対象にし、**割り当てが NONE のものも残す**。
    「未割り当てであること」自体が意味のある情報だから(behaviour.md §4)。
    """
    slots = {}
    for key, entry in snapshot.items():
        if not entry.get("is_imu"):
            continue
        slots[key] = {"body_part": entry.get("body_part") or "NONE",
                      "mount": M.from_quat(entry.get("mounting_orientation")),
                      "custom_name": entry.get("custom_name") or "",
                      "auto_name": entry.get("display_name") or ""}
    return slots


def plan_apply(profile: dict, snapshot: dict):
    """プロファイルを「唯一の正解の組み合わせ」として適用する計画を作る(§5.4)。

    1. プロファイルに載っているトラッカー → その割り当て(NONE も含む)にする
    2. プロファイルに**載っていない**物理トラッカーでも、いま何かの部位に割り当たっていれば NONE にする

    差分更新にすると「8個のプロファイルの後に6個のプロファイルを適用しても2個外れない」
    という不具合が起きる(behaviour.md §4)。載っていないトラッカーの名前・向きは
    そのプロファイルが何も言っていないので、現在の値をそのまま送り返して変えない。
    ドリフト補正はプロファイルが持たないので、載っているトラッカーでも現在の値を送り返す。

    返り値: (assigns, missing, cleared)
      assigns: サーバーへ送る割り当て [{key, device_id, tracker_num, body_part, quat, custom_name, drift}]
      missing: プロファイルに載っているが、いま接続されていないトラッカーのキー
      cleared: プロファイルに載っていないので NONE にしたトラッカーの [(キー, 元の部位)]
    """
    assigns, missing, cleared = [], [], []
    slots = profile.get("slots") or {}

    for key, entry in slots.items():
        current = snapshot.get(key)
        if current is None:
            missing.append(key)
            continue
        assigns.append({"key": key,
                        "device_id": current["device_id"],
                        "tracker_num": current["tracker_num"],
                        "body_part": entry.get("body_part") or "NONE",
                        "quat": M.to_quat(entry.get("mount")),
                        # 書き込み用の display_name は customName になる。読み取った自動生成名は
                        # 絶対に送り返さない(README.md §2)。空だったことも空文字で明示的に復元する。
                        "custom_name": entry.get("custom_name") or "",
                        # ドリフト補正はプロファイルが持たない。サーバーの現在値をそのまま送り返す
                        "drift": bool(current.get("allow_drift_compensation"))})

    for key, current in snapshot.items():
        if key in slots or not current.get("is_imu") or (current.get("body_part") or "NONE") == "NONE":
            continue
        assigns.append({"key": key,
                        "device_id": current["device_id"],
                        "tracker_num": current["tracker_num"],
                        "body_part": "NONE",
                        "quat": current.get("mounting_orientation"),
                        "custom_name": current.get("custom_name") or "",
                        "drift": bool(current.get("allow_drift_compensation"))})
        cleared.append((key, current.get("body_part")))

    return assigns, missing, cleared


def compare(profile: dict, snapshot: dict) -> str:
    """いまの割り当てがプロファイルと一致しているか。`exact` / `partial` / `none`。"""
    slots = profile.get("slots") or {}
    if not slots:
        return "none"
    hit = miss = 0
    for key, entry in slots.items():
        current = snapshot.get(key)
        if current is None:
            continue                     # 未接続は判定に入れない(繋がっていないだけで食い違いではない)
        # 向きが読めないトラッカー(サーバーが mounting_orientation を出さない場合)は、
        # 向きでの食い違いを主張できないので部位と名前だけで判定する
        mount_ok = (current.get("mounting_orientation") is None
                    or M.same_quat(current.get("mounting_orientation"), M.to_quat(entry.get("mount"))))
        same = ((current.get("body_part") or "NONE") == (entry.get("body_part") or "NONE")
                and mount_ok
                and (current.get("custom_name") or "") == (entry.get("custom_name") or ""))
        hit, miss = (hit + 1, miss) if same else (hit, miss + 1)
    for key, current in snapshot.items():
        if key not in slots and current.get("is_imu") and (current.get("body_part") or "NONE") != "NONE":
            miss += 1                    # プロファイルが知らないトラッカーが割り当たっている
    if hit and not miss:
        return "exact"
    if hit:
        return "partial"
    return "none"


def verify(assigns: list, snapshot: dict) -> list:
    """適用後の再取得と突き合わせ、反映されていないものを返す(§5.4)。

    `AssignTrackerRequest` には応答が無く、半分切れた接続でも送信自体は成功しうるため、
    送れたことは反映された証拠にならない(README.md §2)。
    """
    bad = []
    for want in assigns:
        current = snapshot.get(want["key"])
        if current is None:
            bad.append(want["key"])
            continue
        if (current.get("body_part") or "NONE") != want["body_part"]:
            bad.append(want["key"])
        elif (want.get("quat") is not None and current.get("mounting_orientation") is not None
              and not M.same_quat(current.get("mounting_orientation"), want["quat"])):
            bad.append(want["key"])     # 向きが読めない場合は、反映されていないとは言えない
    return bad


# ---------------------------------------------------------------------------
# OSC 割り当て(§5.8)
# ---------------------------------------------------------------------------
class RuleEngine:
    """受信したOSCの値を、実行すべき命令へ変える。暴発対策もここに集める。

    - 立ち上がり(0→1)でのみ実行する。Float は 0.5 以上を 1 とみなす
    - 動作ごとのクールダウン。同じ動作を続けて受けても無視する
    - 起動直後はアバターの初期値が一斉に届くので、しばらく無視する(値は覚える)
    """

    def __init__(self, config: dict, now=None):
        self.started_at = now if now is not None else time.monotonic()
        self.prev = {}
        self.fired_at = {}
        self.last_run = {}               # param -> 実行した時刻(画面の「最後に実行」)
        self.set_config(config)

    def set_config(self, config: dict) -> None:
        osc = config.get("osc", {})
        self.enabled = bool(osc.get("enabled", True))
        self.cooldown = float(osc.get("cooldown_s", 1.5))
        self.startup_ignore = float(osc.get("startup_ignore_s", 1.0))
        self.rules = [r for r in (clean_rule(x) for x in osc.get("rules", [])) if r]

    def topics(self) -> list:
        """実際に購読するトピック(`ports` で本体へ知らせる分だけに絞る)。"""
        if not self.enabled:
            return []
        seen, out = set(), []
        for rule in self.rules:
            if rule["enabled"] and rule["param"] not in seen:
                seen.add(rule["param"])
                out.append(TOPIC_PREFIX + rule["param"])
        return out

    def feed(self, param: str, value, now=None) -> list:
        """1つのパラメータの受信を処理し、実行する命令 [{op, args}] を返す。"""
        now = now if now is not None else time.monotonic()
        if not self.enabled:
            return []
        prev = self.prev.get(param)
        self.prev[param] = value
        if now - self.started_at < self.startup_ignore:
            return []                    # 起動直後: 値は覚えるだけで実行しない

        commands = []
        for rule in self.rules:
            if not rule["enabled"] or rule["param"] != param:
                continue
            if not self._fires(rule, prev, value):
                continue
            args = self._resolve(rule, value)
            if args is None:
                continue
            key = (rule["op"], json.dumps(args, sort_keys=True, ensure_ascii=False))
            if now - self.fired_at.get(key, -1e9) < self.cooldown:
                continue                 # クールダウン中
            self.fired_at[key] = now
            self.last_run[param] = time.time()
            commands.append({"op": rule["op"], "args": args})
        return commands

    @staticmethod
    def _truthy(kind, value) -> bool:
        if kind == "float":
            try:
                return float(value) >= 0.5
            except (TypeError, ValueError):
                return False
        return bool(value)

    def _fires(self, rule, prev, value) -> bool:
        if rule["trigger"] == "changed":
            return prev is None or prev != value
        if rule["trigger"] == "value":
            return prev is None or prev != value
        # rise: 前が偽で今が真のときだけ
        return self._truthy(rule["type"], value) and not (prev is not None and self._truthy(rule["type"], prev))

    def _resolve(self, rule, value):
        """`$value` に受信値を入れる。実行してはいけない値なら None。"""
        args = {}
        for key, arg in rule["args"].items():
            if arg == "$value":
                if rule["type"] == "int":
                    try:
                        arg = int(value)
                    except (TypeError, ValueError):
                        return None
                elif rule["type"] == "bool":
                    arg = self._truthy(rule["type"], value)
                else:
                    try:
                        arg = float(value)
                    except (TypeError, ValueError):
                        return None
            args[key] = arg
        # プロファイル番号の 0 は「何もしない」に予約する(アバターの初期値が 0 のため)
        if rule["op"] == "apply_profile":
            number = args.get("number")
            if isinstance(number, int) and not (1 <= number <= MAX_PROFILE_NUMBER):
                return None
        return args
