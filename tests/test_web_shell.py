import re

import pytest

from sword.db import Run


@pytest.fixture
def client(make_client):
    return make_client()


def add_run(client, status="ok", kind="plan", device="Lounge"):
    with client.app.state.sword.sessions() as s:
        run = Run(device=device, kind=kind, trigger="manual", status=status, summary="done")
        s.add(run)
        s.commit()
        return run.id


def test_shell_has_pwa_head_and_no_inline_script(client):
    t = client.get("/devices").text
    assert '<meta name="theme-color" content="#0B0E13">' in t
    assert 'rel="manifest" href="/manifest.webmanifest"' in t
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", t) is None
    assert " onclick=" not in t and " onsubmit=" not in t


def test_nav_links_and_current(client):
    t = client.get("/activity").text
    for href in ["/", "/devices", "/profiles", "/apps", "/activity", "/backups", "/system", "/more"]:
        assert f'href="{href}"' in t
    assert re.search(r'href="/activity"[^>]*aria-current="page"', t)


@pytest.mark.parametrize(
    "old,new",
    [
        ("/runs?device=Deck&status=failed", "/activity?device=Deck&status=failed"),
        ("/logs?level=error&page=2", "/activity/logs?level=error&page=2"),
        ("/config", "/system"),
    ],
)
def test_old_urls_redirect(client, old, new):
    r = client.get(old)
    assert r.status_code == 301 and r.headers["location"] == new


def test_fonts_served_and_no_google_fonts(client):
    assert client.get("/static/fonts/inter-400.woff2").status_code == 200
    assert "fonts.googleapis" not in client.get("/static/sword.css").text


def test_sidebar_footer_next_apply(client):
    assert "Next apply" in client.get("/activity").text


def test_status_pill_has_text_and_icon(client):
    add_run(client, status="failed")
    t = client.get("/activity").text
    assert re.search(r'class="pill pill-error"><svg[^>]*aria-hidden="true"[^>]*>.*?</svg>failed</span>', t, re.DOTALL)


def test_more_page_lists_secondary_sections(client):
    t = client.get("/more").text
    for href in ["/profiles", "/apps", "/backups", "/system"]:
        assert f'href="{href}"' in t
