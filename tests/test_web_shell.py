import re
from pathlib import Path

import pytest

from sword.db import Run, StepRow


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


def _lum(hex_color: str) -> float:
    rgb = [int(hex_color.lstrip("#")[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_lum(a), _lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_token_contrast():
    css = (Path(__file__).parent.parent / "src/sword/web/static/sword.css").read_text()
    root = css.split(":root {", 1)[1].split("}", 1)[0]
    tokens = dict(re.findall(r"(--[\w-]+):\s*(#[0-9A-Fa-f]{6})", root))
    pairs = [
        ("--text", "--ground"),
        ("--text-2", "--surface"),
        ("--muted", "--surface"),
        ("--muted", "--raised"),
        ("--accent", "--surface"),
        ("--ok", "--ok-bg"),
        ("--warn", "--warn-bg"),
        ("--error", "--error-bg"),
        ("--info", "--info-bg"),
    ]
    for fg, bg in pairs:
        assert contrast(tokens[fg], tokens[bg]) >= 4.5, (fg, bg)
    assert contrast("#FFFFFF", tokens["--primary"]) >= 4.5


def test_run_detail_plain_labels_and_no_inline_script(client):
    with client.app.state.sword.sessions() as s:
        run = Run(device="Lounge", kind="plan", trigger="manual", status="running", summary="")
        s.add(run)
        s.flush()
        s.add(
            StepRow(
                run_id=run.id,
                seq=0,
                action="set_ime",
                target="leankey",
                before="com.google.android.tv.remote.service/.ImeBridgeService",
                after="org.liskovsoft.androidtv.rukeyboard",
                status="planned",
            )
        )
        s.commit()
        run_id = run.id
    t = client.get(f"/runs/{run_id}").text
    assert "Set keyboard to LeanKey" in t and '<code class="mono muted">set_ime</code>' in t
    assert f'data-events="/runs/{run_id}/events"' in t
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", t) is None
