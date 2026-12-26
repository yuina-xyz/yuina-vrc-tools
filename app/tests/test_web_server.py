"""画面用のローカル HTTP サーバーが、自分の画面以外からの要求を断ること(doc_v2/plugin/09_webview_ui/README.md §1.1)。"""

import http.client
import json

import pytest

from plugin_loader import PLUGINS, _load


@pytest.fixture
def server(tmp_path):
    (tmp_path / "index.html").write_text('<html data-theme="dark"></html>', encoding="utf-8")
    calls = []
    web = _load("_shared", "launcher_client").WebServer(
        tmp_path, {"/api/x": lambda _q, body: calls.append(body) or {"ok": True}})
    web.start()
    web.calls = calls
    yield web
    web.stop()


def request(server, method="GET", path="/api/x", host=None, **headers):
    port = server.httpd.server_address[1]
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        body = json.dumps({"a": 1}) if method == "POST" else None
        c.request(method, path, body, {"Host": host or f"127.0.0.1:{port}",
                                       **{k.replace("_", "-"): v for k, v in headers.items()}})
        return c.getresponse().status
    finally:
        c.close()


def test_own_page_is_accepted(server):
    own = server.url.rstrip("/")
    assert request(server, path="/", Sec_Fetch_Site="none") == 200                    # 本体の webview がページを開く
    assert request(server, Sec_Fetch_Site="same-origin") == 200                       # ページの fetch(GET)
    assert request(server, "POST", Origin=own, Sec_Fetch_Site="same-origin") == 200   # ページの fetch(POST)
    assert request(server) == 200                                                     # ブラウザ以外
    assert server.calls == [{}, {"a": 1}, {}]


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("headers", [
    {"Origin": "https://example.com"},
    {"Origin": "null"},
    {"Origin": "http://127.0.0.1:1"},              # 同じ PC の別のポート
    {"Sec_Fetch_Site": "cross-site"},              # <img> やリンク。Origin は付かない
    {"Sec_Fetch_Site": "same-site"},
    {"host": "example.com"},                       # DNS リバインディング
    {"host": "127.0.0.1"},
], ids=str)
def test_other_pages_are_refused(server, method, headers):
    assert request(server, method, **headers) == 403
    assert server.calls == []                      # 断った要求は API まで届かない


def test_every_plugin_uses_the_shared_server():
    """自前のサーバーを立てるプラグインが増えたら、同じ確認が要る。"""
    own = [p.parent.name for p in PLUGINS.glob("*/*.py")
           if p.name != "launcher_client.py" and "HTTPServer" in p.read_text(encoding="utf-8")]
    assert not own
