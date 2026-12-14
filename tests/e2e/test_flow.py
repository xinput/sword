import re

import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def test_add_device_plan_apply(page: Page, live_url: str) -> None:
    page.goto(f"{live_url}/devices")
    page.get_by_text("Add a device", exact=True).click()  # the form is folded once devices exist
    page.get_by_label("Name").fill("Test")
    page.get_by_label("Host").fill("test.lan")
    page.get_by_label("Profile").select_option("shield")
    page.get_by_role("button", name="Add device").click()
    expect(page.get_by_role("link", name="Test", exact=True)).to_be_visible()

    page.get_by_role("link", name="Test", exact=True).click()
    page.get_by_role("button", name="Plan", exact=True).click()
    expect(page).to_have_url(re.compile(r"/runs/\d+$"))
    expect(page.locator("#run-status")).to_contain_text("ok", timeout=10000)
    expect(page.get_by_text("put_setting", exact=True).first).to_be_visible()

    page.go_back()
    # authenticated pages are no-store, so Back re-fetches the device page: it now knows the plan
    page.get_by_role("button", name=re.compile(r"^Apply \d+ changes?$")).click()
    expect(page.locator("#run-status")).to_contain_text("changed", timeout=10000)

    page.goto(f"{live_url}/devices")
    expect(page.get_by_role("row", name="Test").get_by_role("link", name="changed")).to_be_visible()


def test_child_profile_and_check(page: Page, live_url: str) -> None:
    page.goto(f"{live_url}/profiles/shield/apps")
    page.get_by_text("Copy profile", exact=True).click()
    page.get_by_label("New name").fill("kid")
    page.get_by_label("Mode").select_option("extends")
    page.get_by_role("button", name="Copy", exact=True).click()
    expect(page).to_have_url(re.compile(r"/profiles/kid/debloat$"))

    page.goto(f"{live_url}/devices")
    page.get_by_text("Add a device", exact=True).click()  # the form is folded once devices exist
    page.get_by_label("Name").fill("Kid")
    page.get_by_label("Host").fill("kid.lan")
    page.get_by_label("Profile").select_option("kid")
    page.get_by_role("button", name="Add device").click()
    page.get_by_role("link", name="Kid", exact=True).click()
    page.get_by_role("button", name="Check", exact=True).click()
    expect(page).to_have_url(re.compile(r"/runs/\d+$"))
    expect(page.locator("#run-status")).to_contain_text("ok", timeout=10000)

    page.goto(f"{live_url}/devices")
    badge = page.get_by_role("row", name="Kid").get_by_role(
        "link", name=re.compile(r"changes?|drifted|in sync|updates?")
    )
    expect(badge).to_be_visible()


def test_devtools_tabs(page: Page, live_url: str, tmp_path) -> None:
    page.goto(f"{live_url}/devices")
    page.get_by_text("Add a device", exact=True).click()  # the form is folded once devices exist
    page.get_by_label("Name").fill("Tools")
    page.get_by_label("Host").fill("tools.lan")
    page.get_by_label("Profile").select_option("shield")
    page.get_by_role("button", name="Add device").click()

    page.goto(f"{live_url}/devices/Tools/live")
    expect(page.get_by_text("52.0 °C")).to_be_visible(timeout=10000)

    page.goto(f"{live_url}/devices/Tools/packages")
    expect(page.get_by_role("link", name="com.google.android.tvrecommendations")).to_be_visible(timeout=10000)

    page.goto(f"{live_url}/devices/Tools/files")
    expect(page.get_by_text("Empty folder.")).to_be_visible(timeout=10000)
    hello = tmp_path / "hello.txt"
    hello.write_text("hi\n")
    page.get_by_label("Upload (up to 2 GiB)").set_input_files(hello)
    page.get_by_role("button", name="Upload", exact=True).click()
    expect(page.locator(".flash")).to_contain_text("upload /sdcard/hello.txt: ok")
    expect(page.get_by_role("link", name="hello.txt", exact=True)).to_be_visible(timeout=10000)

    page.get_by_text("Rename or move").click()
    page.get_by_label("New name").fill("hi.txt")
    page.get_by_role("button", name="Rename", exact=True).click()
    expect(page.locator(".flash")).to_contain_text("ok")
    expect(page.get_by_role("link", name="hi.txt", exact=True)).to_be_visible(timeout=10000)
    expect(page.get_by_role("link", name="hello.txt", exact=True)).to_have_count(0)

    page.once("dialog", lambda d: d.accept())
    page.get_by_role("button", name="Delete", exact=True).click()
    expect(page.locator(".flash")).to_contain_text("delete /sdcard/hi.txt: ok")
    expect(page.get_by_text("Empty folder.")).to_be_visible(timeout=10000)


def test_debloat_filters_and_unsaved_bar(page: Page, live_url: str) -> None:
    page.goto(f"{live_url}/profiles/shield/debloat?device=Lounge")
    row = page.locator(
        "tr", has=page.locator("code", has_text=re.compile(r"^com\.google\.android\.tvrecommendations$"))
    )
    expect(row).to_be_visible(timeout=10000)
    page.get_by_role("button", name=re.compile(r"^Removed \d+$")).click()
    expect(row).to_be_hidden()
    page.get_by_role("button", name=re.compile(r"^All \d+$")).click()
    page.get_by_label("Search packages").fill("tvrecommendations")
    expect(row).to_be_visible()
    row.get_by_text("Remove", exact=True).click()
    expect(page.locator("#unsaved")).to_have_text("1 unsaved change")
    page.get_by_role("button", name="Discard").click()
    expect(page.locator("#unsaved")).to_have_text("0 unsaved changes")


def test_app_form_shows_only_fields_of_the_source(page: Page, live_url: str) -> None:
    page.goto(f"{live_url}/apps/new")
    repo, url = page.get_by_label("GitHub repository", exact=True), page.get_by_label("Direct URL", exact=True)
    advanced = page.get_by_text("Advanced", exact=True)
    expect(repo).to_be_visible()
    expect(url).to_be_hidden()
    page.get_by_label("Source").select_option("url")
    expect(repo).to_be_hidden()
    expect(url).to_be_visible()
    page.get_by_label("Source").select_option("playstore")
    expect(url).to_be_hidden()
    expect(advanced).to_be_hidden()
    expect(page.get_by_label("Package")).to_be_visible()


def test_debloat_controls_fit_and_save_bar_waits_for_a_change(page: Page, live_url: str) -> None:
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{live_url}/profiles/shield/debloat")
    labels = page.locator("fieldset.seg label")
    heights = labels.evaluate_all("els => els.map(e => e.getBoundingClientRect().height)")
    assert heights and max(heights) <= 44, max(heights)  # a wrapped "Kee/p" doubles the height
    bar = page.locator("#savebar")
    expect(bar).to_be_hidden()
    page.locator("fieldset.seg").first.locator("label", has_text="Keep").click()
    expect(bar).to_be_visible()
    expect(page.locator("#unsaved")).to_have_text("1 unsaved change")
