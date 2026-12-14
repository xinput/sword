"""Regression tests for review findings in the web layer (catalog cache, device edits, form errors, limiter)."""

from sword import config as cfg


def state(client):
    return client.app.state.sword


# -- catalog cache follows config changes ------------------------------------------------


def test_update_config_clears_catalog_cache_only_when_apps_change(make_client) -> None:
    client = make_client()
    st = state(client)
    st.catalog_cache.put(("smarttube", "src", "arm64-v8a"), "1.0", None)

    def touch_device(c):
        c.devices[0].room = "attic"
        return c

    st.update_config(touch_device)
    assert st.catalog_cache.entries  # unrelated edit: cached versions still hold

    def rename_app(c):
        c.apps["smarttube"].name = "SmartTube Beta"
        return c

    st.update_config(rename_app)
    assert st.catalog_cache.entries == {}


def test_replace_config_clears_catalog_cache(make_client) -> None:
    client = make_client()
    st = state(client)
    st.catalog_cache.put(("smarttube", "src", "arm64-v8a"), "1.0", None)
    st.replace_config(cfg.load(st.settings.config_path))
    assert st.catalog_cache.entries == {}


# -- plain form POSTs answer errors with a redirect and a flash --------------------------

BROWSER = {"accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


def test_form_post_error_redirects_back_with_flash(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    page = f"http://testserver/devices/{name}/packages/a.b"
    url = f"/devices/{name}/packages/a.b/profile"
    r = client.post(url, data={"choice": "bogus"}, headers={**BROWSER, "referer": page})
    assert r.status_code == 303
    assert r.headers["location"] == f"/devices/{name}/packages/a.b"
    assert "choice" in r.cookies.get("flash", "")
    # an API client (and htmx) still gets the status code
    assert client.post(url, data={"choice": "bogus"}).status_code == 400
    assert client.post(url, data={"choice": "bogus"}, headers={**BROWSER, "HX-Request": "true"}).status_code == 400


def test_form_post_error_ignores_foreign_referer(make_client) -> None:
    client = make_client()
    name = state(client).config.devices[0].name
    r = client.post(
        f"/devices/{name}/packages/a.b/profile",
        data={"choice": "bogus"},
        headers={**BROWSER, "referer": "https://evil.example/x"},
    )
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_file_write_on_busy_device_redirects_with_flash(make_client) -> None:
    client = make_client()
    st = state(client)
    name = st.config.devices[0].name
    page = f"http://testserver/devices/{name}/files?path=%2Fsdcard"
    with st.manager.device_lock(name) as held:
        assert held
        r = client.post(
            f"/devices/{name}/files/delete", data={"path": "/sdcard/a.txt"}, headers={**BROWSER, "referer": page}
        )
    assert r.status_code == 303 and r.headers["location"] == f"/devices/{name}/files?path=%2Fsdcard"
    assert "run" in r.cookies.get("flash", "")


def test_upload_refused_before_body_while_run_active(make_client, monkeypatch) -> None:
    client = make_client()
    st = state(client)
    name = st.config.devices[0].name
    monkeypatch.setattr(st.manager, "active", lambda: {name: 1})

    def boom(*a, **k):
        raise AssertionError("the body must not be read")

    monkeypatch.setattr("sword.devtools.files.receive_upload", boom)
    r = client.post(f"/devices/{name}/files/upload", data={"path": "/sdcard"}, files={"file": ("a.txt", b"x")})
    assert r.status_code == 409
