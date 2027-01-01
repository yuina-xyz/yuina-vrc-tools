"""更新の判定(doc_v2/core/16_updater.md、doc_v2/build/06_update_feed.md)。"""
import base64
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from core.update_rules import (DAY, DEV_CHANNEL, FeedError, best_tool, blocked_reason, expiry, is_old, newer, old_state,
                               on_start, parse_time, plan_core, plan_switch, plan_tools, read_feed, verify, with_kept)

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
    held = plan_core(f, "0.2.0", "B1", {"pins": {"core": "0.2.0"}})
    assert held.kind == "small" and not held.automatic      # 印は出し続ける
    assert plan_core(f, "0.2.0", "B1", {"pins": {"mixer": "0.2.0"}}).automatic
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
    assert s == {"last_run": "0.2.0", "pins": {"core": "0.2.0"}, "serial": {"stable": 4}} and not found      # 手で戻した
    s, _ = on_start(s, "0.2.0")
    assert s["pins"] == {"core": "0.2.0"}
    s, _ = on_start(s, "0.3.0")
    assert "pins" not in s
    s, _ = on_start({"last_run": "0.2.0", "hold": "0.3.0"}, "0.2.0")        # 0.2.6 までの記録
    assert s == {"last_run": "0.2.0", "pins": {"core": "0.2.0"}}


def test_on_start_after_choosing_an_old_version():
    chosen = {"last_run": "0.3.0", "attempted": "0.2.0", "attempt_from": "0.3.0", "pins": {"core": "0.2.0", "mixer": "0.1.0"}}
    s, found = on_start(chosen, "0.2.0")
    assert found == {"switched_from": "0.3.0"} and s == {"last_run": "0.2.0", "pins": chosen["pins"]}
    s, found = on_start(chosen, "0.3.0")                    # 替わらなかった。固定も外し、次の版への更新は止めない
    assert found == {"failed": "0.2.0"} and s == {"last_run": "0.3.0", "pins": {"mixer": "0.1.0"}}


def test_plan_tools():
    f = read_feed(feed_dict(tools=[tool(), tool("mixer", "0.1.0"), tool("key_output", min_core="0.9.0"),
                                   tool("osc_monitor")],
                            blocked=[{"id": "osc_monitor", "min": "0.2.0", "max": "0.2.0"}]), "stable")
    have = dict.fromkeys(("heart_rate", "mixer", "key_output", "osc_monitor"), "0.1.0")
    assert [t.id for t in plan_tools(f, have, "0.2.0")] == ["heart_rate"]
    assert plan_tools(f, {}, "0.2.0") == []


# ---- 期限(16_updater.md §5.1) ----
T0 = parse_time("2027-01-01T00:00:00Z")


def dev_feed(version="0.2.2", base="B1", **kw):
    data = feed_dict(version, base, published_at="2027-01-01T00:00:00Z", **kw)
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


def test_old_versions_stop_after_180_days_from_the_next_version():
    data = dict(tools=[tool(version="0.3.0")], ended={"core": {"0.2.0": "2027-01-01T00:00:00Z", "0.2.1": "2027-03-01T00:00:00Z"},
                                                      "heart_rate": {"0.1.0": "2027-01-01T00:00:00Z"}, "bad": 5})
    for f in (dev_feed(**data), read_feed(feed_dict("0.2.2", **data), "stable")):        # 系統によらない
        def at(d, version="0.2.0", f=f):
            return expiry(f, T0 + d * DAY, version, T0 + d * DAY)
        assert [at(d).state for d in (165, 166, 179, 180)] == ["ok", "warn", "warn", "stop"]
        assert (at(170).reason, at(170).left) == ("behind", 10)
        assert at(180, "0.2.1").state == "ok" and at(999, "0.2.2").state == "ok"
        assert at(180, "0.1.9").state == "stop"             # 載っていない古い版は、次に新しい版の日付で数える
        assert old_state(f, "heart_rate", "0.1.0", T0 + 180 * DAY).state == "stop"
        assert old_state(f, "heart_rate", "0.2.0", T0 + 999 * DAY).state == "ok"         # 日付が分からなければ止めない
    assert old_state(None, "core", "0.2.0", T0 + 999 * DAY).state == "ok"
    for value, days in ((90, 90), (30, 180), ("90", 180), (True, 180)):
        assert dev_feed(old_days=value).old_days == days


def test_the_current_stable_version_is_not_old_in_preview():
    f = read_feed({**feed_dict(steady={"core": "0.2.0"}, ended={"core": {"0.2.0": "2020-01-01T00:00:00Z"}}), "channel": "preview"}, "preview")
    assert not is_old(f, "core", "0.2.0") and is_old(f, "core", "0.1.0") and not is_old(f, "core", "0.3.0")
    assert old_state(f, "core", "0.2.0", T0 + 999 * DAY).state == "ok"


def test_ended_tools_stop_with_a_reason():
    f = read_feed(feed_dict(retired={"heart_rate": {"ended_at": "2027-01-01T00:00:00Z", "reason": {"en-GB": "merged"}}, "x": {}}), "stable")
    assert [old_state(f, "heart_rate", "0.1.0", T0 + d * DAY).state for d in (0, 166, 180)] == ["ok", "warn", "stop"]
    assert old_state(f, "heart_rate", "0.1.0", T0).reason == "retired" and f.retired["heart_rate"][1] == {"en-GB": "merged"}


def test_tools_use_the_newest_version_that_runs_on_this_core():
    f = read_feed(feed_dict(tools=[tool(version="0.4.0", min_core="0.3.0")],
                            past={"heart_rate": [tool(version="0.3.0"), tool(version="0.2.0"), {"id": "heart_rate"}],
                                  "core": [{"version": "0.2.8", "base": "B0", "code": PKG, "installer": PKG}]},
                            blocked=[{"id": "heart_rate", "min": "0.3.0", "max": "0.3.0"}]), "stable")
    assert best_tool(f, "heart_rate", "0.3.0").version == "0.4.0" and best_tool(f, "heart_rate", "0.2.0").version == "0.2.0"
    assert best_tool(f, "heart_rate", "0.0.1") is None
    assert [t.version for t in plan_tools(f, {"heart_rate": "0.1.0"}, "0.2.0")] == ["0.2.0"]
    assert plan_tools(f, {"heart_rate": "0.3.0"}, "0.2.0") == []         # 自動では下げない
    old = f.past["core"][0]
    assert plan_switch(old, "B0").kind == "small" and plan_switch(old, "B1").kind == "large"
    assert not plan_switch(old, "B0").automatic


def test_kept_tools_follow_the_other_channel():
    date = {"heart_rate": {"0.1.0": "2027-01-01T00:00:00Z"}, "mixer": {"0.1.0": "2027-01-01T00:00:00Z"}}
    other = read_feed({**feed_dict("0.9.0", tools=[tool(), tool("mixer")], ended=date), "channel": "preview"}, "preview")
    f = with_kept(read_feed(feed_dict(tools=[tool("mixer", "0.1.0")]), "stable"), other, {"heart_rate", "mixer"})
    assert f.kept == {"heart_rate": "preview"} and f.core.version == "0.3.0"
    assert f.tools["heart_rate"].version == "0.2.0" and f.tools["mixer"].version == "0.1.0" and set(f.ended) == {"heart_rate"}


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
