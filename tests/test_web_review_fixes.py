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
