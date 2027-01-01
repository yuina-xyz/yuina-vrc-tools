"""起動時の更新と、使っている間の更新(doc_v2/core/16_updater.md §2・§2.1・§5)。画面は出さない。"""
import os
import time
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QLabel  # noqa: E402
from test_update_rules import envelope, feed_dict, public  # noqa: E402
from test_updater import _code_zip, _core_feed, _plugin_zip, _tool_feed, pkg, server, updater  # noqa: E402, F401

from core import paths  # noqa: E402
from core.applog import AppLog  # noqa: E402
from core.update_rules import DAY, DEV_CHANNEL, CorePlan, Expiry, parse_time, read_feed  # noqa: E402
from core.localization import Localizer  # noqa: E402
from core.state import StateStore  # noqa: E402
from core.ui import update_service, update_window  # noqa: E402
from core.ui.tokens import Tokens  # noqa: E402


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    a.setQuitOnLastWindowClosed(False)
    return a


def stage(u, log=None):
    i18n = Localizer([paths.CORE_I18N_DIR])
    i18n.set_current("ja")
    return update_window.core_stage(u, i18n, Tokens("M", "dark"), log or AppLog(None))


@pytest.fixture
def prepared(app, tmp_path, server, monkeypatch):  # noqa: F811
    """0.2.0 が動いていて、フィードに 0.3.0 がある。入れ替え役は起動せず、呼ばれたことだけを見る。"""
    key = Ed25519PrivateKey.generate()
    u = updater(tmp_path, server, keys={"k1": public(key)})
    release = _core_feed(server, _code_zip()).core
    u.finished = []
    monkeypatch.setattr(u, "finish_core", u.finished.append)

    def publish(**kw):
        server.files["/stable.json"] = envelope(feed_dict(**kw), key)
    # http のテスト用サーバーから取れるよう、取得先だけ差し替える(フィードの URL は https に限られる)
    real = u.download
    monkeypatch.setattr(u, "download", lambda p, dest, *a: real(release.code, dest, *a))
    publish()
    u.publish = publish
    return u


def test_small_update_is_applied_at_startup(prepared):
    out = stage(prepared)
    assert out.exit and prepared.finished[0].release.version == "0.3.0"
    assert (prepared.root / "app.new" / "core" / "main.py").exists()


def test_startup_does_not_wait_for_large_downloads(prepared):
    prepared.publish(base="B2")                             # 大きい更新で、まだ取得していない
    out = stage(prepared)
    assert not out.exit and out.fetched and not prepared.finished


def test_startup_continues_when_offline_or_slow(prepared, server, monkeypatch):  # noqa: F811
    server.files.clear()
    out = stage(prepared)
    assert not out.exit and not out.fetched and out.warning is None      # つながらないことを異常にしない
    monkeypatch.setattr(update_window, "FEED_TIMEOUT_SEC", 0.2)
    monkeypatch.setattr(prepared, "fetch_feed", lambda: time.sleep(1.5))
    began = time.monotonic()
    assert not stage(prepared).fetched and time.monotonic() - began < 1


def test_failed_update_starts_the_current_version(prepared, monkeypatch):
    def fail(plan):
        raise update_window.UpdateError("update.backup_failed")
    monkeypatch.setattr(prepared, "finish_core", fail)
    out = stage(prepared)
    assert not out.exit and out.warning.id == "update.backup_failed"


def test_blocked_version_never_starts(prepared, server, monkeypatch):  # noqa: F811
    prepared.publish(blocked=[{"id": "core", "min": "0.2.0", "max": "0.2.0", "reason": {"en-GB": "bad", "ja": "だめ"}}])
    answers = [QDialog.Rejected]
    monkeypatch.setattr(update_window.BlockedWindow, "exec", lambda self: answers.pop(0))
    assert stage(prepared).exit and not prepared.finished
    server.files.pop("/stable.json")                        # つながらなくても、前回のフィードで止める
    answers.append(QDialog.Accepted)
    assert stage(prepared).exit and len(prepared.finished) == 1


def _days_ago(u, days):
    """更新情報の日付 published から days 日たったことにする。"""
    u.now = lambda: parse_time("2027-01-01T00:00:00Z") + days * DAY


def test_expired_app_stops_until_new_information_arrives(prepared, server, monkeypatch):  # noqa: F811
    prepared.version = "0.3.0"
    prepared.publish(published_at="2027-01-01T00:00:00Z")
    _days_ago(prepared, 239)
    assert not stage(prepared).exit                         # 警告だけ
    _days_ago(prepared, 240)
    answers, shown = [QDialog.Rejected], []

    def answer(self):
        shown.append((self.windowTitle(), self.go.isVisibleTo(self), self.again.isVisibleTo(self)))
        a = answers.pop(0)
        if a == update_window.RETRY and not answers:
            prepared.publish(published_at="2027-08-01T00:00:00Z")
        return a
    monkeypatch.setattr(update_window.BlockedWindow, "exec", answer)
    assert stage(prepared).exit and shown[0][1:] == (False, True)
    server.files.pop("/stable.json")                        # つながらなくても、前回の日付で止める
    answers[:] = [update_window.RETRY, QDialog.Rejected]
    assert stage(prepared).exit and not answers
    answers[:] = [update_window.RETRY]                      # 確かめ直して新しい日付が届けば、そのまま起動する
    out = stage(prepared)
    assert not out.exit and out.fetched


@pytest.mark.parametrize("language", ["ja", "en-GB"])
@pytest.mark.parametrize("size", ["S", "M", "L"])
def test_stopped_window_shows_all_text(app, language, size):
    """文の高さだけを見る。ボタンの幅は、テスト用の描画ではフォントが違うので確かめられない。"""
    i18n, tokens = Localizer([paths.CORE_I18N_DIR]), Tokens(size, "dark")
    i18n.set_current(language)
    app.setStyleSheet(tokens.qss())
    try:
        ex = Expiry("stop", "stale", 240, 0, parse_time("2027-01-01"))
        win = update_window.BlockedWindow(i18n, tokens, *update_window.expiry_texts(i18n, ex, CorePlan("none", False)),
                                          True, retry=True)
        win.show_error(i18n.tr("update.check_failed"))
        win.show()
        app.processEvents()
        for text in win.findChildren(QLabel):
            assert text.height() >= text.heightForWidth(text.width()), text.text()
        win.hide()
    finally:
        app.setStyleSheet("")


def test_expired_app_updates_first(prepared, monkeypatch):
    prepared.publish(published_at="2027-01-01T00:00:00Z")
    _days_ago(prepared, 300)
    monkeypatch.setattr(update_window.BlockedWindow, "exec", lambda self: pytest.fail("止める前に更新する"))
    assert stage(prepared).exit and len(prepared.finished) == 1


def test_dev_app_asks_for_an_installer_and_stops_after_two_weeks(prepared, server, monkeypatch, app):  # noqa: F811
    prepared.channel = DEV_CHANNEL
    key = Ed25519PrivateKey.generate()
    prepared.keys = {"k1": public(key)}
    data = feed_dict(base="B2", published_at="2027-01-01T00:00:00Z", channel=DEV_CHANNEL,
                     releases=[{"version": "0.3.0", "released_at": "2027-01-01T00:00:00Z"}])
    del data["core"]["installer"]
    server.files[f"/{DEV_CHANNEL}.json"] = envelope(data, key)
    _days_ago(prepared, 13)
    out = stage(prepared)
    assert not out.exit and not prepared.finished
    model = Model()
    s = update_service.UpdateService(prepared, model, AppLog(None), enabled=True, can_apply=True, startup=out)
    spin(app, lambda: s.plan.kind == "manual")
    s.start()                                               # 自分では入れ替えられない
    assert s.busy is None and s.has_offer and s.offer_size() == 0
    assert [n.id for n in s.notices()] == ["update.behind"] and s.expiry.left == 1
    _days_ago(prepared, 14)
    monkeypatch.setattr(update_window.BlockedWindow, "exec", lambda self: QDialog.Rejected)
    assert stage(prepared).exit


class Model(QObject):
    changed = Signal()

    def __init__(self):
        super().__init__()
        self.ops = []
        self.state = StateStore(paths.STATE_FILE.with_name("unused.json"))
        self.state.changed = lambda: None                   # 書き込まない
        self.pm = SimpleNamespace(guard=None)

    def core_op(self, msg):
        self.ops.append(msg.id)

    def plugins(self):
        return {}


def spin(app, until, seconds=10):
    end = time.monotonic() + seconds
    while not until() and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)
    assert until()


def test_large_update_is_downloaded_in_the_background(prepared, app, server, monkeypatch):  # noqa: F811
    data = os.urandom(200_000)
    server.files["/setup"] = data
    base = _core_feed(server, _code_zip(), base="B2")
    core = base.core.__class__("0.3.0", "B2", base.core.code, pkg(server.url + "/setup", data))
    feed = base.__class__("stable", 5, core, {}, (), ())
    monkeypatch.undo()                                      # 取得は本物を使う
    model = Model()
    s = update_service.UpdateService(prepared, model, AppLog(None), enabled=True, can_apply=True,
                                     startup=update_window.Startup(feed=feed, fetched=True))
    spin(app, lambda: "update.ready" in model.ops)
    assert prepared.file_for(s.plan).read_bytes() == data and s.has_offer and s.offer_size() == 0


def test_small_and_tool_updates_are_downloaded_in_the_background(prepared, app, server, monkeypatch):  # noqa: F811
    base, good = _core_feed(server, _code_zip()), _tool_feed(server, _plugin_zip()).tools["heart_rate"]
    lost = good.__class__("lost", good.version, good.min_core, pkg(server.url + "/lost", b"x"))
    monkeypatch.undo()                                      # 取得は本物を使う
    monkeypatch.setattr(prepared, "plan_tools", lambda feed: [lost, good])
    model = Model()
    s = update_service.UpdateService(prepared, model, AppLog(None), enabled=True, can_apply=True,
                                     startup=update_window.Startup(feed=base, fetched=True))
    spin(app, lambda: s._background is not None and not s._background.is_alive() and s._background_failed)
    assert s.plan.kind == "small" and prepared.is_ready(s.plan) and "update.ready" in model.ops
    assert prepared.tool_ready(good) and not prepared.tool_ready(lost)      # 1つ失敗しても、残りは取る
    assert not (prepared.root / "app.new").exists()         # 入れ替えの準備は、押すまでしない
    server.seen.clear()                                     # 押したときは、取得済みのものを使う
    prepared.fetch_tool(good)
    prepared.fetch_core(s.plan)
    assert not server.seen


def test_held_version_is_not_downloaded_in_the_background(prepared, app, server):  # noqa: F811
    prepared.status["hold"] = "0.3.0"                       # 前の版へ戻した直後
    s = update_service.UpdateService(prepared, Model(), AppLog(None), enabled=True, can_apply=True,
                                     startup=update_window.Startup(feed=_core_feed(server, _code_zip()), fetched=True))
    spin(app, lambda: s.plan.kind == "small")
    assert s._background is None and s.has_offer and s.offer_size() > 0


def test_redeploy_goes_through_replace_and_reports_failures(app, monkeypatch):
    """動いているものを止めずに置き換えると、Windows がフォルダの名前を変えさせない。"""
    from core import bundled
    from core.ui.model import AppModel
    done, seen = [], []

    def redeploy(pid):
        if pid == "b":
            raise OSError("locked")

    class Pm:
        def replace_plugin(self, pid, work, on_done):
            seen.append(pid)
            try:
                work()
                on_done(None)
            except OSError as e:
                on_done(e)
    monkeypatch.setattr(bundled, "bundled_ids", lambda: ["a", "b", "c"])
    monkeypatch.setattr(bundled, "redeploy", redeploy)
    emit = type("S", (), {"emit": lambda self, *a: done.append(a)})()
    m = type("M", (), {"_redeploying": False, "pm": Pm(), "log": AppLog(None), "_redeployed": emit,
                       "core_op": lambda self, msg: None})()
    AppModel.redeploy_bundled(m)
    AppModel.redeploy_bundled(m)                             # 続けて押しても1回だけ
    end = time.monotonic() + 10
    while not done and time.monotonic() < end:
        time.sleep(0.01)
    assert done == [(2, ["b"])] and seen == ["a", "b", "c"]


def test_button_shows_an_ampersand(app):
    from core.ui.widgets import button
    assert button("Statistics & Log").text() == "Statistics && Log"      # Qt の書き方。画面では & が1つ出る


def _news(*rows):
    return read_feed(feed_dict(news=[{"id": i, "date": d, "important": imp, "title": {"en-GB": i}} for i, d, imp in rows]), "stable")


def test_unread_news_comes_first_and_new_users_start_with_everything_read(prepared, app):
    first = _news(("old", "2027-01-01", True))

    def service(model, feed):
        return update_service.UpdateService(prepared, model, AppLog(None), enabled=False, can_apply=False,
                                            startup=update_window.Startup(feed=feed, fetched=True))
    model = Model()
    s = service(model, None)
    assert model.state.news_read is None and not s.news()   # まだ受け取っていない
    s.feed = first
    s._feed_changed()
    assert model.state.news_read == ["old"] and not s.unread_news()
    s.feed = _news(("old", "2027-01-01", True), ("a", "2027-01-02", False), ("b", "2027-01-03", True), ("c", "2027-01-04", False))
    s._feed_changed()                                       # 後から届いたものは未読
    assert [(n["id"], new) for n, new in s.news()] == [("c", True), ("b", True), ("a", True), ("old", False)]
    assert [n["id"] for n in s.unread_news(important=True)] == ["b"]
    told = []
    s.changed.connect(lambda: told.append(1))
    s.mark_read(["b"])
    assert told and not s.unread_news(important=True)
    assert [n["id"] for n, _ in s.news()] == ["c", "a", "b", "old"]

    model = Model()
    model.state.data["news"]["read"] = []                   # この項目ができる前からの利用者
    assert [n["id"] for n in service(model, first).unread_news(important=True)] == ["old"]
