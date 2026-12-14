import pytest
from playwright.sync_api import Browser, Page, expect

pytestmark = pytest.mark.e2e

PAGES = [
    "/",
    "/devices",
    "/devices/Lounge",
    "/devices/Lounge/live",
    "/devices/Lounge/packages",
    "/devices/Lounge/files",
    "/devices/Lounge/history",
    "/devices/Lounge/settings",
    "/profiles",
    "/profiles/shield/debloat?device=Lounge",
    "/profiles/shield/apps",
    "/profiles/shield/settings",
    "/profiles/shield/keyboard",
    "/apps",
    "/activity",
    "/activity/logs",
    "/backups",
    "/system",
    "/more",
]


@pytest.mark.parametrize("path", PAGES)
def test_phone_layout(page: Page, live_url: str, path: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}{path}")
    page.wait_for_load_state("networkidle")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390, path
    expect(page.locator("nav.bottombar")).to_be_visible()
    expect(page.locator("nav.sidebar")).to_be_hidden()


def test_phone_debloat_is_compact(page: Page, live_url: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}/profiles/shield/debloat?device=Lounge")
    page.wait_for_load_state("networkidle")
    rows = page.locator("form#debloat tbody tr").count()
    height = page.evaluate("document.body.scrollHeight")
    assert height / max(rows, 1) < 140, (height, rows)  # one compact block per package


def test_phone_debloat_filter_hides_rows(page: Page, live_url: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}/profiles/shield/debloat?device=Lounge")
    row = page.locator("form#debloat tbody tr[data-group='disabled']").first
    expect(row).to_be_visible(timeout=10000)
    page.locator(".chip[data-filter='removed']").click()
    expect(row).to_be_hidden()


@pytest.mark.parametrize("path", ["/", "/devices", "/activity", "/devices/Lounge", "/profiles/shield/debloat"])
def test_phone_menus_stay_on_screen(page: Page, live_url: str, path: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}{path}")
    for summary in page.locator(".page-head details.menu > summary").all():
        summary.click()
        box = summary.locator("xpath=..").locator(".menu-body").bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, (path, box)
        summary.click()


def test_phone_allows_pinch_zoom_without_auto_zoom(page: Page, live_url: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}/devices/Lounge/settings")
    viewport = page.locator("meta[name=viewport]").get_attribute("content") or ""
    # pinch zoom stays available (accessibility); only double-tap zoom is off via touch-action
    assert "maximum-scale" not in viewport and "user-scalable" not in viewport and "viewport-fit=cover" in viewport
    assert page.evaluate("getComputedStyle(document.documentElement).touchAction") == "manipulation"
    # iOS zooms into a focused field below 16px
    sizes = page.evaluate(
        "[...document.querySelectorAll('input:not([type=checkbox]):not([type=radio]):not([type=hidden]), select, textarea')]"
        ".map(e => parseFloat(getComputedStyle(e).fontSize))"
    )
    assert sizes and min(sizes) >= 16, sizes


def test_phone_tabs_keep_active_tab_in_view(page: Page, live_url: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}/devices/Lounge/history")
    page.wait_for_load_state("networkidle")
    tabs = page.locator("nav.tabs").first.bounding_box()
    active = page.locator("nav.tabs a[aria-current=page]").first.bounding_box()
    assert tabs and active
    assert active["x"] >= tabs["x"] and active["x"] + active["width"] <= tabs["x"] + tabs["width"], (tabs, active)


PULL = """async (dy) => {
  const t = (y) => new Touch({identifier: 1, target: document.body, clientX: 200, clientY: y});
  const fire = (type, y) => document.body.dispatchEvent(new TouchEvent(type, {
    bubbles: true, cancelable: true, touches: type === 'touchend' ? [] : [t(y)], changedTouches: [t(y)]}));
  fire('touchstart', 100);
  for (let y = 100; y <= 100 + dy; y += 20) { fire('touchmove', y); await new Promise(r => setTimeout(r, 16)); }
  fire('touchend', 100 + dy);
}"""


def test_phone_pull_to_reload(browser: Browser, live_server) -> None:
    live_url, cookie = live_server
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True)
    ctx.add_cookies([cookie])
    page = ctx.new_page()
    page.goto(f"{live_url}/devices")
    page.wait_for_load_state("networkidle")
    page.evaluate("window.__kept = 1")
    page.evaluate(PULL, 40)  # a short pull does nothing
    page.wait_for_timeout(300)
    assert page.evaluate("window.__kept") == 1
    with page.expect_navigation():
        page.evaluate(PULL, 240)
    assert page.evaluate("window.__kept") is None
    ctx.close()


def test_phone_setting_list_filter(page: Page, live_url: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}/profiles/shield/settings")
    page.locator("#available > summary").click()
    page.fill("#setting-search", "window_animation")
    visible = page.locator("#setting-list tbody tr:visible")
    expect(visible).to_have_count(1)
    expect(visible.first).to_contain_text("Scaling factor for normal window animations")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
