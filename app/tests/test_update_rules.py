"""更新の判定(doc_v2/core/16_updater.md、doc_v2/build/06_update_feed.md)。"""
import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from core.update_rules import (DAY, DEV_CHANNEL, FeedError, blocked_reason, expiry, newer, on_start, parse_time, plan_core,
                               plan_tools, read_feed, verify)

PKG = {"url": "https://example.com/x", "size": 10, "sha256": "0" * 64}


def feed_dict(version="0.3.0", base="B1", **kw):
    return {"format": 1, "channel": "stable", "serial": 5,
            "core": {"version": version, "base": base, "code": PKG, "installer": PKG}, **kw}


def tool(pid="heart_rate", version="0.2.0", **kw):
    return {"id": pid, "version": version, "api_version": 1, "min_core": "0.1.0", **PKG, **kw}


def envelope(data, private, name="k1"):
    payload = json.dumps(data).encode()
    return json.dumps({"key": name, "payload": base64.b64encode(payload).decode(),
                       "sig": base64.b64encode(private.sign(payload)).decode()}).encode()


def public(private):
    return base64.b64encode(private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()


def test_versions_are_compared_as_numbers():
    assert newer("0.10.0", "0.9.0")
    assert not newer("0.9.0", "0.9.0")
    assert not newer("1.0.0-beta", "0.9.0")                 # 読めない版では動かない
    assert not newer("1.0.0", None)


def test_signature():
    k1, k2 = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    keys = {"k1": public(k1), "k2": public(k2)}
    assert verify(envelope(feed_dict(), k1), keys)["serial"] == 5
    assert verify(envelope(feed_dict(), k2, "k2"), keys)["serial"] == 5
    outer = json.loads(envelope(feed_dict(), k1))
    forged = {**outer, "payload": base64.b64encode(json.dumps(feed_dict("9.9.9")).encode()).decode()}
    for bad in (json.dumps(forged).encode(), envelope(feed_dict(), k2, "k1"), envelope(feed_dict(), k1, "k3"),
                b"{}", b"not json", b"[]", b"\xff\xfe"):
        with pytest.raises(FeedError):
            verify(bad, keys)


def test_dev_key_is_only_for_the_dev_app():
    d1 = Ed25519PrivateKey.generate()
    keys = {"d1": public(d1)}
    assert verify(envelope(feed_dict(channel=DEV_CHANNEL), d1, "d1"), keys)["serial"] == 5
    for channel in ("stable", "preview", "dev", None):      # 漏れても、通常版には何も配れない
        with pytest.raises(FeedError):
            verify(envelope(feed_dict(channel=channel), d1, "d1"), keys)
    with pytest.raises(FeedError):                          # 開発版の更新情報だと偽っても、通常版は読まない
        read_feed(verify(envelope(feed_dict(channel=DEV_CHANNEL), d1, "d1"), keys), "stable")


def test_read_feed_rejects_unusable_content():
    assert read_feed(feed_dict(future="ignored"), "stable", 5).serial == 5
    with pytest.raises(FeedError) as e:
        read_feed({**feed_dict(), "format": 2}, "stable")
    assert e.value.unsupported                              # 「新しいインストーラーを入れて」と案内する
    http = {**feed_dict()["core"], "code": {**PKG, "url": "http://example.com/x"}}
    for data, last in ((feed_dict(channel="dev"), 0), (feed_dict(), 6), ({**feed_dict(), "core": {}}, 0),
                       ({**feed_dict(), "core": http}, 0), ({**feed_dict(), "serial": True}, 0)):
        with pytest.raises(FeedError) as e:
            read_feed(data, "stable", last)
        assert not e.value.unsupported


def test_bad_tools_are_skipped():
    f = read_feed(feed_dict(tools=[tool(), tool("../evil"), tool("a", api_version=2), tool("b", version="1"), "x",
                                   tool("c", sha256="zz")]), "stable")
    assert list(f.tools) == ["heart_rate"]


def test_plan_core_small_or_large():
    f = read_feed(feed_dict(), "stable")
    assert plan_core(f, "0.2.0", "B1", {}).kind == "small"
    assert plan_core(f, "0.2.0", "B0", {}).kind == "large"
    assert plan_core(f, "0.2.0", "", {}).kind == "large"
    assert plan_core(f, "0.3.0", "B1", {}).kind == "none"
    assert plan_core(f, "0.4.0", "B1", {}).kind == "none"   # 系統を変えても版は下げない
    assert plan_core(None, "0.2.0", "B1", {}).kind == "none"


def test_automatic_update_is_held_after_rollback_and_failure():
    f = read_feed(feed_dict(), "stable")
    assert plan_core(f, "0.2.0", "B1", {}).automatic
    held = plan_core(f, "0.2.0", "B1", {"hold": "0.3.0"})
    assert held.kind == "small" and not held.automatic      # 印は出し続ける
    assert plan_core(f, "0.2.0", "B1", {"hold": "0.2.5"}).automatic
    assert not plan_core(f, "0.2.0", "B1", {"attempted": "0.3.0"}).automatic
    assert plan_core(f, "0.2.0", "B1", {"attempted": "0.2.9"}).automatic


def test_blocked_versions():
    f = read_feed(feed_dict(blocked=[{"id": "core", "min": "0.2.0", "max": "0.2.3", "reason": {"en-GB": "bad"}},
                                     {"id": "heart_rate", "min": "0.1.0", "max": "0.1.0"}, {"id": "x"}]), "stable")
    assert blocked_reason(f, "core", "0.2.0") == blocked_reason(f, "core", "0.2.3") == {"en-GB": "bad"}
    assert blocked_reason(f, "core", "0.2.4") is None
    assert blocked_reason(f, "heart_rate", "0.1.0") == {}   # 理由が無くても使用停止
    assert blocked_reason(None, "core", "0.2.0") is None


def test_on_start_records():
    s, found = on_start({}, "0.2.0")
    assert s == {"last_run": "0.2.0"} and not found
    s, found = on_start({"last_run": "0.2.0", "attempted": "0.3.0"}, "0.3.0")
    assert found == {"updated_from": "0.2.0"} and s == {"last_run": "0.3.0"}
    s, found = on_start({"last_run": "0.2.0", "attempted": "0.3.0"}, "0.2.0")
    assert found == {"failed": "0.3.0"} and s["attempted"] == "0.3.0"
    s, found = on_start(s, "0.2.0")
    assert not found and s["attempted"] == "0.3.0"          # 知らせるのは1回だけ。自動の更新は止めたまま
    s, found = on_start({"last_run": "0.3.0", "serial": {"stable": 4}}, "0.2.0")
    assert s == {"last_run": "0.2.0", "hold": "0.3.0", "serial": {"stable": 4}} and not found
    s, _ = on_start(s, "0.2.0")
    assert s["hold"] == "0.3.0"
    s, _ = on_start(s, "0.3.0")
    assert "hold" not in s


def test_plan_tools():
    f = read_feed(feed_dict(tools=[tool(), tool("mixer", "0.1.0"), tool("key_output", min_core="0.9.0"),
                                   tool("osc_monitor")],
                            blocked=[{"id": "osc_monitor", "min": "0.2.0", "max": "0.2.0"}]), "stable")
    have = dict.fromkeys(("heart_rate", "mixer", "key_output", "osc_monitor"), "0.1.0")
    assert [t.id for t in plan_tools(f, have, "0.2.0")] == ["heart_rate"]
    assert plan_tools(f, {}, "0.2.0") == []


# ---- 期限(16_updater.md §5.1) ----
T0 = parse_time("2027-01-01T00:00:00Z")


def dev_feed(version="0.2.2", base="B1", releases=(), **kw):
    data = feed_dict(version, base, published_at="2027-01-01T00:00:00Z",
                     releases=[{"version": v, "released_at": d} for v, d in releases], **kw)
    data["core"] = {k: v for k, v in data["core"].items() if k != "installer"}
    return read_feed({**data, "channel": DEV_CHANNEL}, DEV_CHANNEL)


def test_old_update_information_warns_then_stops():
    f = read_feed(feed_dict(published_at="2027-01-01T00:00:00Z"), "stable")
    assert f.published == T0
    states = [expiry(f, T0, "0.3.0", T0 + d * DAY).state for d in (-5, 0, 119, 120, 239, 240, 999)]
    assert states == ["ok", "ok", "ok", "warn", "warn", "stop", "stop"]
    e = expiry(f, T0, "0.3.0", T0 + 130 * DAY)
    assert (e.reason, e.days, e.left) == ("stale", 130, 110)
    assert expiry(None, T0, "0.3.0", T0 + 240 * DAY).state == "stop"    # 一度も受け取れていなくても数える
    assert expiry(None, None, "0.3.0", T0).state == "ok"


def test_days_can_be_changed_by_the_feed_but_not_too_short():
    def days(value):
        return read_feed(feed_dict(expiry=value), "stable").expiry
    assert days({"warn_days": 200, "stop_days": 400}) == (200, 400)
    for bad in ({"warn_days": 1, "stop_days": 2}, {"warn_days": 90, "stop_days": 80}, {"warn_days": 0, "stop_days": 90},
                {"stop_days": 300}, {"warn_days": "1", "stop_days": 300}, {"warn_days": True, "stop_days": 300}, 5, None):
        assert days(bad) == (120, 240)


def test_dev_app_counts_from_the_first_version_not_installed():
    f = dev_feed(releases=[("0.2.0", "2026-12-01T00:00:00Z"), ("0.2.1", "2027-01-01T00:00:00Z"),
                           ("0.2.2", "2027-01-13T00:00:00Z")])
    def at(d, version="0.2.0"):
        return expiry(f, T0, version, T0 + d * DAY)
    assert [at(d).state for d in (6, 7, 13, 14)] == ["ok", "warn", "warn", "stop"]      # 0.2.2 が出ても延びない
    assert at(14).reason == "behind" and at(14, "0.2.1").state == "ok"
    assert at(99, "0.2.2").state == "ok"                    # 最新を入れていれば数えない
    stable = read_feed(feed_dict("0.2.2", releases=[{"version": "0.2.2", "released_at": "2027-01-01T00:00:00Z"}]), "stable")
    assert expiry(stable, T0, "0.2.0", T0 + 50 * DAY).state == "ok"    # 通常版では数えない


def test_dev_app_needs_a_new_installer_when_the_base_changes():
    f = dev_feed(base="B2")
    plan = plan_core(f, "0.2.0", "B1", {})
    assert plan.kind == "manual" and not plan.automatic and not plan.appliable and plan.package is None
    assert plan_core(f, "0.2.0", "B2", {}).kind == "small"
    without = feed_dict()
    del without["core"]["installer"]
    with pytest.raises(FeedError):                          # 通常版では、インストーラーが無いフィードを受け付けない
        read_feed(without, "stable")


def test_news_without_a_usable_id_is_skipped():
    title = {"en-GB": "x"}
    rows = [{"id": "a", "title": title, "important": True}, {"id": "a", "title": title}, {"title": title},
            {"id": "B c", "title": title}, {"id": "b", "title": {}}, {"id": "c", "title": title, "important": "yes"}]
    news = read_feed(feed_dict(news=rows), "stable").news
    assert [(n["id"], n["important"]) for n in news] == [("a", False), ("c", False)]
