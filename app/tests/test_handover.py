"""ツールの引き継ぎ(doc_v2/core/16_updater.md §4.5)。ダミーのツールで、更新情報を受け取ってから戻すまでを通す。"""
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402
from test_update_ui import Model, app  # noqa: E402, F401

from core import bundled, paths  # noqa: E402
from core.applog import AppLog  # noqa: E402
from core.localization import Localizer  # noqa: E402
from core.state import StateStore  # noqa: E402
from core.ui import update_service, update_window  # noqa: E402
from core.ui.tokens import Tokens  # noqa: E402
from core.update_rules import DAY, held, old_state, read_feed, replaced, with_kept  # noqa: E402
from core.updater import UpdateError, Updater  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import publish_feed  # noqa: E402
import try_handover  # noqa: E402

A, B, C = "try_a", "try_b", "try_c"


class Pc:
    """ダミーのツールが入った PC。start() が、本体の起動時にツールへ行うこと。"""

    def __init__(self, home: Path, case: str, monkeypatch) -> None:
        try_handover.build(home, case, broken=False)
        self.online = True
        self.home, self.keys = home, json.loads((home / "keys.json").read_text())
        roaming = home / "roaming"
        for name, value in (("ROAMING", roaming), ("STATE_FILE", roaming / "state.json"), ("BACKUP_DIR", roaming / "backup"),
                            ("LOCAL", home / "local"), ("PLUGINS_DIR", roaming / "plugins")):
            monkeypatch.setattr(paths, name, value)
        self.i18n = Localizer([paths.CORE_I18N_DIR])
        self.i18n.set_current("ja")
        self.version = json.loads((try_handover.APP / "version.json").read_text(encoding="utf-8"))["version"]
        self.version = max(self.version, "0.2.8")
        self.new()

    def new(self) -> None:
        self.u = Updater(AppLog(None), "stable", root=self.home / "root", work_dir=self.home / "local" / "update", keys=self.keys,
                         feed_url=(self.home / "feed").as_uri() + "/{channel}.json",
                         info={"version": self.version, "base": "try"}, plugins_dir=paths.PLUGINS_DIR)

    def start(self):
        self.new()
        if self.online:
            try_handover.supply(self.home)
        self.state = StateStore(paths.STATE_FILE)
        self.state.load()
        self.out = update_window.trial_stage(self.u, AppLog(None))
        update_window.tool_stage(self.u, self.i18n, Tokens("M", "dark"), AppLog(None), self.out, self.state)
        return self.have()

    def have(self) -> dict:
        return {d.name: bundled.version_text(d) for d in sorted(paths.PLUGINS_DIR.iterdir()) if d.is_dir()}

    def service(self, states=None):
        model = Model()
        model.state, model.i18n = self.state, self.i18n
        model.tr = self.i18n.tr
        rows = {p: {"manifest": SimpleNamespace(version=v), "state": (states or {}).get(p, "idle")} for p, v in self.have().items()}
        model.plugins = lambda: rows
        s = update_service.UpdateService(self.u, model, AppLog(None), enabled=False, can_apply=False, startup=self.out)
        s.enabled = True
        return s


@pytest.fixture
def pc(app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(QApplication, "quit", lambda *a: None)
    return lambda case: Pc(tmp_path / case, case, monkeypatch)


def given(pid) -> list[str]:
    d = paths.data_dir(pid) / "_handover"
    return sorted(x.name for x in d.iterdir()) if d.exists() else []


@pytest.mark.parametrize(("case", "before", "after", "passed"), [
    ("merge", {A: "0.1.0", B: "0.1.0"}, {C: "0.1.0"}, {C: [A, B]}),
    ("split", {A: "0.1.0"}, {B: "0.1.0", C: "0.1.0"}, {B: [A], C: [A]}),
    ("rename", {A: "0.1.0"}, {B: "0.1.0"}, {B: [A]}),
    ("absorb", {A: "0.1.0", B: "0.1.0"}, {B: "0.2.0"}, {B: [A]}),
    ("extract", {A: "0.1.0"}, {A: "0.2.0", B: "0.1.0"}, {A: [], B: [A]}),
])
def test_every_case_goes_forward_and_back(pc, case, before, after, passed):
    p = pc(case)
    assert p.have() == before
    assert p.start() == after and [h.news for h in p.out.handed] == ["try"] and p.out.warning is None
    assert {t: given(t) for t in after} == passed
    for t in after:                                         # 自動起動を引き継ぐ。元の設定はそのまま残る
        assert p.state.tool(t)["autostart"] is True
    for t in before:
        assert json.loads((paths.data_dir(t) / "settings.json").read_text())["from"] == [t]
    s = p.service()
    assert [n["id"] for n in s.unread_news(important=True)] == ["try"] and "入れ替えました" in s.news_done(s.feed.news[0])
    assert s.additions() == []                              # 元のツールを足して、二重にすることはできない
    assert p.start() == after and not p.out.handed          # もう一度は起きない

    p.u.set_allow_old(True)
    s = p.service()
    target = next(t for t in after if t not in before or after[t] != before[t])
    h = s.back(target)
    assert sorted(s.back_ids(h)) == sorted(before)
    s.hand(h, back=True)
    assert s.restarting and p.start() == before
    assert p.u.pins == before and not p.u.handed and "hand_back" not in p.u.status
    assert p.u.old_pins(p.out.feed) and not given(target)
    assert p.start() == before                              # 固定しているので、引き継がない
    s = p.service()
    assert s.additions() == [] and s.forward(A).key == h.key and s.tool_note(A, "0.1.0")
    s.hand(s.forward(A), back=False)
    assert p.start() == after


def test_order_visibility_and_the_state_follow(tmp_path):
    s = StateStore(tmp_path / "state.json")
    s.data.update(tools={"x": {}, A: {"autostart": False, "hidden": True}, B: {"autostart": True, "hidden": True}},
                  tools_order=["x", A, "y", B])
    undo = s.take_over([A, B], [C], {A, B})
    assert s.data["tools_order"] == ["x", C, A, "y", B] and s.tool(C) == {"autostart": True, "hidden": True}
    s.undo_take_over(undo)
    assert s.data["tools_order"] == ["x", A, "y", B] and C not in s.data["tools"]
    s.data["tools"][C] = {"autostart": False}
    s.take_over([A], [C], {A, C})                           # 前からあったツールは、並び順を変えない
    assert C not in s.data["tools_order"] and s.tool(C) == {"autostart": False, "hidden": False}


def test_nothing_changes_when_it_cannot_be_completed(pc, monkeypatch):
    p = pc("split")
    place, calls = bundled.place, []

    def fail(src, dst, source):
        calls.append(dst.name)
        if len(calls) == 2:                                 # 2つ目を置くところで失敗する
            raise OSError("in use")
        place(src, dst, source)
    monkeypatch.setattr(bundled, "place", fail)
    assert p.start() == {A: "0.1.0"} and p.out.warning.id == "update.apply_failed" and not p.u.handed
    assert not given(B) and not given(C) and B not in p.state.data["tools"] and bundled.untouched(paths.PLUGINS_DIR / A)
    monkeypatch.setattr(bundled, "place", place)
    assert p.start() == {B: "0.1.0", C: "0.1.0"}            # 次の起動でやり直す


def test_changed_or_pinned_tools_wait(pc):
    p = pc("merge")
    p.u.set_pin(B, "0.1.0")
    assert p.start() == {A: "0.1.0", B: "0.1.0"}            # 1つでも固定していれば、全体を待つ
    assert held(p.out.feed, p.have()) == {C} and p.service().excluded() == {C}
    p.u.set_pin(B, None)
    (paths.PLUGINS_DIR / A / "main.py").write_text("changed")
    assert p.start() == {A: "0.1.0", B: "0.1.0"}
    shutil.rmtree(paths.PLUGINS_DIR / A)
    assert p.start() == {C: "0.1.0"} and given(C) == [B]    # 片方だけを使っていても引き継ぐ


def test_bundled_copy_is_not_added_before_the_handover(pc, tmp_path):
    p = pc("merge")
    p.u.set_pin(A, "0.1.0")
    p.start()
    src = tmp_path / "bundle" / C
    src.mkdir(parents=True)
    (src / "plugin.toml").write_text(f'[plugin]\nid = "{C}"\nname = "x"\nversion = "0.1.0"\n')
    skip = held(p.out.feed, p.u.installed_tools(p.out.feed))
    assert bundled.deploy_bundled(AppLog(None), src.parent, paths.PLUGINS_DIR, by_content=False, skip=skip) == 0
    assert C not in p.have() and C not in bundled._given(paths.PLUGINS_DIR)


def test_offline_start_keeps_or_restores_the_old_tools(pc, monkeypatch):
    p = pc("merge")
    p.online = False
    for f in p.u.dir.glob("tool-*"):
        f.unlink()
    monkeypatch.setattr(Updater, "_open", lambda self, url, *a: (_ for _ in ()).throw(OSError("offline"))
                        if url.startswith("https") else __import__("urllib.request").request.urlopen(url))
    assert p.start() == {A: "0.1.0", B: "0.1.0"} and p.out.warning.id == "update.download_failed"
    p.online = True
    assert p.start() == {C: "0.1.0"}
    p.online = False
    monkeypatch.setattr(Updater, "_open", lambda *a: (_ for _ in ()).throw(OSError("offline")))
    p.u.save_status(hand_back=p.out.feed.handovers[0].key)
    assert p.start() == {A: "0.1.0", B: "0.1.0"}            # 手元に残してあるので、つながらなくても戻せる


def test_old_folders_are_kept_until_the_new_tools_ran(pc):
    p = pc("split")
    p.start()
    aside, venv = p.u.dir / "handed" / f"{A}={B},{C}" / A, paths.venv_dir(A)
    venv.mkdir(parents=True)
    s = p.service({B: "error"})
    assert s.back(B) is not None and s.back(C) is None      # 起動できなければ、古い版を使わない人も戻せる
    assert p.u.tools_ran({B}) == [] and aside.exists()
    p.u.clean_handed(old := p.u.tools_ran({C}))
    assert old == [A] and not aside.exists() and not venv.exists() and paths.data_dir(A).exists()
    assert p.service({B: "error"}).back(B) is None
    p.u.set_allow_old(True)
    assert p.service().back(B) is not None                  # 手元に無くても、更新情報にある版を取って戻せる


def test_pins_that_went_back_together_end_together(pc, monkeypatch):
    p = pc("merge")
    p.start()
    p.u.save_status(hand_back=p.out.feed.handovers[0].key)
    assert p.start() == {A: "0.1.0", B: "0.1.0"}
    feed = p.out.feed
    assert old_state(feed, A, "0.1.0", feed.published + 170 * DAY).state == "warn"
    monkeypatch.setattr(Updater, "now", lambda self: feed.published + 180 * DAY)
    assert p.u.tool_block(feed, A, "0.1.0")[0] == "update.tool_expired"
    assert p.start() == {C: "0.1.0"} and not p.u.pins
    p.u.set_allow_old(True)
    assert p.service().back(C) is None                      # 期限が過ぎたら戻せない
    p.u.save_status(hand_back=feed.handovers[0].key)
    assert p.start() == {C: "0.1.0"} and p.out.warning.id == "handover.back_failed" and "hand_back" not in p.u.status


def test_handover_follows_the_channel_it_came_from():
    new, _ = try_handover.feeds("merge")
    preview = read_feed({**new, "channel": "preview"}, "preview")
    empty = read_feed({**new, "tools": [], "handovers": [], "past": {}, "ended": {}}, "stable")
    kept = with_kept(empty, preview, {A})                   # 先行版だけのツールを残していたら、引き継いだ先も先行版から
    assert C in kept.tools and kept.kept == {C: "preview"} and kept.gone == {A, B}
    kept = with_kept(read_feed({**new, "handovers": [], "tools": []}, "stable"), preview, {C})
    assert replaced(kept, {C: "0.1.0"}) == {A, B} and with_kept(empty, preview, {"x"}) is empty
    bad = [{"from": [A], "to": {"custom_x": "0.1.0"}}, {"from": [], "to": {A: "0.1.0"}}, {"from": [A], "to": {B: "1"}}, 1]
    assert read_feed({**new, "handovers": bad}, "stable").handovers == ()


def test_publishing_a_handover():
    def feed(tools, day, **kw):
        return {"format": 1, "channel": "stable", "serial": 1, "published_at": f"2027-01-{day:02}T00:00:00Z", "blocked": [],
                "hashes": {p: {"0.1.0": ["0" * 64]} for p in (A, B, C)},
                "core": {**try_handover.feeds("merge")[0]["core"], "notes": {"en-GB": "x", "ja": "x"}}, "news": [], "handovers": [],
                "tools": [publish_feed.tool_entry(f"https://example.com/{p}-{v}.zip", try_handover.tool_zip(p, v)) for p, v in tools], **kw}

    def spec(*x, tool=()):
        return SimpleNamespace(hand_over=list(x), tool=list(tool))
    old = feed([(A, "0.1.0"), (B, "0.1.0")], 1)
    publish_feed.history(old, None)
    text = {"en-GB": "x", "ja": "x"}
    new = feed([(A, "0.1.0"), (B, "0.1.0"), (C, "0.1.0")], 2, news=[{"id": "n", "date": "2027-01-02", "title": text, "body": text}])
    for bad in (f"{A}={C}", f"{A}:n", f"{A}=nope:n"):
        with pytest.raises(publish_feed.PublishError):
            publish_feed._hand_over(new, spec(bad), None)
    publish_feed._hand_over(new, spec(f"{A},{B}={C}:n"), None)
    publish_feed.history(new, old)
    dist = {"standard": [A, B, C], "additional": {}}
    assert publish_feed.problems(new, old, {}, dist) == []
    assert [t["id"] for t in new["tools"]] == [C] and new["ended"][A] == {"0.1.0": "2027-01-02T00:00:00Z"}
    assert [d["version"] for d in new["past"][A]] == ["0.1.0"] and "a" not in new["retired"]

    def found(**kw):
        return " ".join(publish_feed.problems({**new, **kw}, old, {}, dist))
    low = [{**new["tools"][0], "min_core": "0.2.7"}]
    assert "min_core" in found(tools=low) and "お知らせ" in found(news=[]) and "配っていない" in found(tools=[])
    assert "消えている" in " ".join(publish_feed.problems({**new, "handovers": []}, new, {}, dist))
    with pytest.raises(publish_feed.PublishError, match="もう使えない"):
        publish_feed._hand_over({**new, "tools": old["tools"]}, spec(), None)

    later = {**new, "published_at": "2027-12-01T00:00:00Z"}
    publish_feed.history(later, new)
    assert [d["version"] for d in later["past"][A]] == ["0.1.0"]        # 期限が過ぎても、最後の版は残す

    # 先行版で先に引き継ぎ、あとから安定版へ移す
    preview = {**new, "channel": "preview"}
    publish_feed.history(preview, old, old)
    assert preview["steady"][A] == "0.1.0" and A not in preview["ended"]
    stable = feed([(A, "0.1.0"), (B, "0.1.0"), (C, "0.1.0")], 9)
    publish_feed._hand_over(stable, spec(), preview)
    publish_feed.history(stable, old)
    assert publish_feed.problems(stable, old, {}, dist) == [] and stable["handovers"][0]["at"] == "2027-01-09T00:00:00Z"
    after = {**preview, "published_at": "2027-01-09T00:00:00Z"}
    publish_feed.history(after, preview, stable)
    assert A not in after["steady"] and after["ended"][A] == {"0.1.0": "2027-01-09T00:00:00Z"}


def test_two_handovers_are_followed_in_order(pc):
    p = pc("rename")                                        # a → b の後に b → c。長く起動していなかった人
    new, zips = try_handover.feeds("rename")
    zips["try_c-0.1.0.zip"] = try_handover.tool_zip(C, "0.1.0")
    last = publish_feed.tool_entry("https://example.com/try_c-0.1.0.zip", zips["try_c-0.1.0.zip"])
    after = {**new, "serial": 3, "tools": [last],
             "handovers": [*new["handovers"], {"from": [B], "to": {C: "0.1.0"}, "at": new["published_at"], "news": "try"}]}
    publish_feed.history(after, new)
    p.out = update_window.Startup(feed=read_feed(after, "stable"), fetched=True, deadline=1e18)
    import hashlib
    for name, data in zips.items():
        pid, _, v = name[:-4].rpartition("-")
        (p.u.dir / f"tool-{pid}-{v}-{hashlib.sha256(data).hexdigest()[:12]}.zip").write_bytes(data)
    state = StateStore(paths.STATE_FILE)
    state.load()
    update_window.tool_stage(p.u, p.i18n, Tokens("M", "dark"), AppLog(None), p.out, state)
    assert p.have() == {C: "0.1.0"} and given(C) == [B] and len(p.out.handed) == 2
    assert (paths.data_dir(C) / "_handover" / B / "_handover" / A / "settings.json").exists()


def test_failed_restore_of_files_is_reported(pc, monkeypatch):
    p = pc("merge")
    p.start()
    key = p.out.feed.handovers[0].key
    p.u.save_status(hand_back=key)
    monkeypatch.setattr(Updater, "hand_back", lambda *a: (_ for _ in ()).throw(UpdateError("update.apply_failed")))
    assert p.start() == {C: "0.1.0"} and p.out.warning.id == "handover.back_failed" and key in p.u.handed
