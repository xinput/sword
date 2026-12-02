from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from sword.web.guard import host_allowed, host_name, parse_hosts, same_origin


def test_host_name():
    assert host_name("sword.example.com:8015") == "sword.example.com"
    assert host_name("Sword.Example.com") == "sword.example.com"
    assert host_name("[::1]:8000") == "::1"
    assert host_name("") == ""


def test_host_allowed():
    allowed = parse_hosts(" sword.example.com, 192.168.1.10 ,.lan")
    assert host_allowed("sword.example.com:443", allowed)
    assert host_allowed("192.168.1.10:8000", allowed)
    assert host_allowed("tv.lan", allowed) and host_allowed("lan", allowed)
    assert not host_allowed("evil.example", allowed)
    assert not host_allowed("evillan", allowed)
    assert not host_allowed("", allowed)
    assert host_allowed("anything", parse_hosts("*"))


def test_same_origin():
    def h(**kw):
        return Headers({k.replace("_", "-"): v for k, v in kw.items()})

    assert same_origin(h(host="s:8000"))  # curl: no browser headers
    assert same_origin(h(host="s:8000", sec_fetch_site="same-origin"))
    assert same_origin(h(host="s:8000", sec_fetch_site="none"))  # typed in the address bar
    assert not same_origin(h(host="s:8000", sec_fetch_site="cross-site"))
    assert not same_origin(h(host="s:8000", sec_fetch_site="same-site"))
    assert same_origin(h(host="s:8000", origin="http://s:8000"))
    assert not same_origin(h(host="s:8000", origin="http://evil"))
    assert not same_origin(h(host="s:8000", origin="null"))


def test_cross_site_post_is_refused(make_client) -> None:
    client: TestClient = make_client()
    r = client.post("/runs/all?kind=apply", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403
    r = client.post("/config/import", headers={"Origin": "http://evil.example"}, files={"file": ("c.yaml", b"")})
    assert r.status_code == 403
    # the same request from sword's own page goes through to the route
    r = client.post("/config/ntfy", headers={"Sec-Fetch-Site": "same-origin"}, data={"url": ""})
    assert r.status_code == 303


def test_cross_site_get_still_works_and_gets_headers(make_client) -> None:
    client = make_client()
    r = client.get("/healthz", headers={"Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 200
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_unknown_host_is_refused(make_client, tmp_settings) -> None:
    tmp_settings.allowed_hosts = "sword.example.com"
    client = make_client()
    assert client.get("/healthz", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/healthz", headers={"Host": "sword.example.com:8000"}).status_code == 200
