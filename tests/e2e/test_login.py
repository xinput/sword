import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

PASSWORD = "e2e-password-123"


def test_fresh_install_setup_then_login(page, unclaimed_server):
    page.goto(unclaimed_server.url + "/devices")
    expect(page).to_have_url(re.compile(r"/setup$"))
    page.fill("[name=code]", unclaimed_server.setup_code)
    page.fill("[name=username]", "admin")
    page.fill("[name=password]", PASSWORD)
    page.fill("[name=password2]", PASSWORD)
    page.click("button[type=submit]")
    expect(page.get_by_role("heading", name="Overview")).to_be_visible()

    page.click("nav.sidebar form[action='/logout'] button")
    expect(page).to_have_url(re.compile(r"/login"))
    page.goto(unclaimed_server.url + "/devices")
    expect(page).to_have_url(re.compile(r"/login\?next="))

    page.fill("[name=username]", "admin")
    page.fill("[name=password]", "wrong-password-123")
    page.click("button[type=submit]")
    expect(page.get_by_role("alert")).to_be_visible()

    page.fill("[name=username]", "admin")
    page.fill("[name=password]", PASSWORD)
    page.click("button[type=submit]")
    # the login returns to the page that was asked for
    expect(page).to_have_url(re.compile(r"/devices$"))
    expect(page.get_by_role("heading", name="Devices", exact=True)).to_be_visible()
