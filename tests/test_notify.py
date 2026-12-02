import httpx
import pytest
import respx

from sword.config import Config, Ntfy
from sword.notify import Notifier, notifier_from_config, summarize

URL = "https://ntfy.example.com/sword"


def test_summarize_all_ok_is_none():
    assert summarize({"a": "ok", "b": "ok"}) is None


def test_summarize_changed_is_low():
    title, body, prio = summarize({"a": "changed", "b": "ok"})
    assert prio == "low"
    assert title == "S.W.O.R.D.: 1 changed, 0 failed"
    assert body == "a: changed\nb: ok"


@pytest.mark.parametrize("bad", ["failed", "partial", "unreachable"])
def test_summarize_bad_is_high(bad):
    title, body, prio = summarize({"a": "changed", "b": bad})
    assert prio == "high"
    assert title == "S.W.O.R.D.: 1 changed, 1 failed"
    assert f"b: {bad}" in body


def test_static_summarize_on_notifier():
    assert Notifier.summarize({"a": "ok"}) is None


@respx.mock
def test_send_headers_with_token():
    route = respx.post(URL).mock(return_value=httpx.Response(200))
    with httpx.Client() as c:
        Notifier(URL, "tk_secret", c).send("T", "body", "high")
    req = route.calls.last.request
    assert req.content == b"body"
    assert req.headers["Title"] == "T"
    assert req.headers["Priority"] == "5"
    assert req.headers["Authorization"] == "Bearer tk_secret"


@respx.mock
def test_send_low_without_token_has_no_auth():
    route = respx.post(URL).mock(return_value=httpx.Response(200))
    with httpx.Client() as c:
        Notifier(URL, None, c).send("T", "b", "low")
    h = route.calls.last.request.headers
    assert h["Priority"] == "2" and "Authorization" not in h


@respx.mock
def test_send_swallows_network_errors(caplog):
    respx.post(URL).mock(side_effect=httpx.ConnectError("boom"))
    with httpx.Client() as c:
        Notifier(URL, "tk_secret", c).send("T", "b", "low")
    assert "tk_secret" not in caplog.text and URL not in caplog.text


@respx.mock
def test_send_swallows_http_errors():
    respx.post(URL).mock(return_value=httpx.Response(500))
    with httpx.Client() as c:
        Notifier(URL, None, c).send("T", "b", "low")


def test_notifier_from_config(monkeypatch):
    assert notifier_from_config(Config()) is None
    monkeypatch.setenv("NTFY_MY_TOK", "abc")
    n = notifier_from_config(Config(ntfy=Ntfy(url=URL, token_env="NTFY_MY_TOK")))
    assert n is not None and n.token == "abc" and n.url == URL
    monkeypatch.delenv("NTFY_MY_TOK")
    n = notifier_from_config(Config(ntfy=Ntfy(url=URL, token_env="NTFY_MY_TOK")))
    assert n is not None and n.token is None


def test_notifier_refuses_a_token_env_outside_ntfy(monkeypatch):
    # an imported config must not turn the notifier into a way to send GITHUB_TOKEN to any URL
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    n = notifier_from_config(Config(ntfy=Ntfy(url=URL, token_env="GITHUB_TOKEN")))
    assert n is not None and n.token is None
    n.close()
