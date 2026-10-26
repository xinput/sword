import pytest
from playwright.sync_api import Page, expect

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


@pytest.mark.parametrize("path", ["/devices/Lounge", "/profiles/shield/debloat"])
def test_phone_menus_stay_on_screen(page: Page, live_url: str, path: str) -> None:
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{live_url}{path}")
    for summary in page.locator(".page-head details.menu > summary").all():
        summary.click()
        box = summary.locator("xpath=..").locator(".menu-body").bounding_box()
        assert box is not None and box["x"] >= 0 and box["x"] + box["width"] <= 390, (path, box)
        summary.click()
