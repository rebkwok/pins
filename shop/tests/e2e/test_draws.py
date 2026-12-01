"""Draws: choosing numbers in the grid (htmx), on desktop and phones"""

from decimal import Decimal

import pytest
from playwright.sync_api import expect

from ...models import Draw
from .conftest import E2E, PHONE
from .test_accessibility import serious_issues

pytestmark = E2E


@pytest.fixture
def draw(shop):
    draw = Draw.objects.create(name="Christmas 50/50", price=Decimal(2))
    draw.add_numbers(1, 150)
    draw.variants.filter(draw_number__in=[3, 4]).update(stock=0)
    return draw


def open_draw(page, live_server, draw):
    page.goto(f"{live_server.url}{draw.get_absolute_url()}")
    # (once htmx has loaded)
    page.wait_for_load_state()


def page_top(page, selector):
    """The element's top, from the top of the page (not the window, which scrolls)"""
    return page.locator(selector).evaluate("el => el.getBoundingClientRect().top + window.scrollY")


def number(page, n):
    return page.locator(".draw__grid").get_by_role("button", name=f"Number {n}", exact=False).filter(
        has_text=str(n)
    ).first


@pytest.mark.parametrize("browser_context_args", [None, PHONE], indirect=True, ids=["desktop", "phone"])
def test_choose_numbers(page, live_server, draw):
    open_draw(page, live_server, draw)
    status = page.get_by_role("status")
    expect(status).to_have_text("Tap a number to add it to your basket, tap again to remove it.")
    grid_top = page_top(page, ".draw__grid")

    # tapping adds the number: it's yours, the basket counts it, and focus stays
    number(page, 23).click()
    expect(status).to_have_text("Number 23 added to your basket.")
    expect(number(page, 23)).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#basket-icon")).to_contain_text("1")
    expect(page.locator(".draw__summary")).to_contain_text("In your basket: 23")
    expect(page.locator(".draw-details")).to_contain_text("147 of 150")
    expect(number(page, 23)).to_be_focused()
    # (the grid didn't move when the message appeared)
    assert page_top(page, ".draw__grid") == grid_top

    # taken numbers can't be tapped
    expect(number(page, 3)).to_be_disabled()

    # tapping again removes it
    number(page, 23).click()
    expect(status).to_have_text("Number 23 removed from your basket.")
    expect(number(page, 23)).to_have_attribute("aria-pressed", "false")
    expect(page.locator(".draw__summary")).to_contain_text("No numbers in your basket yet.")

    # the next range, and a lucky dip
    page.get_by_role("button", name="101–150").click()
    expect(number(page, 120)).to_be_visible()
    page.get_by_role("button", name="Lucky Dip").click()
    expect(page.get_by_role("button", name="Lucky Dip")).to_have_attribute("title", "Add a random number")
    expect(status).to_contain_text("Lucky Dip: number")
    expect(page.locator(".draw__number--yours")).to_have_count(1)

    # hiding taken numbers
    page.get_by_role("button", name="1–100").click()
    expect(number(page, 3)).to_be_visible()
    page.get_by_label("Show taken numbers").uncheck()
    expect(page.locator(".draw__number--taken")).to_have_count(0)
    expect(number(page, 5)).to_be_visible()


def test_grid_columns_on_phone(page, live_server, draw):
    page.set_viewport_size(PHONE["viewport"])
    open_draw(page, live_server, draw)
    tops = [box["y"] for box in (b.bounding_box() for b in page.locator(".draw__number").all()[:7])]
    # 6 numbers a row
    assert tops[:6] == [tops[0]] * 6
    assert tops[6] > tops[0]


@pytest.mark.parametrize("browser_context_args", [None, PHONE], indirect=True, ids=["desktop", "phone"])
def test_draw_page_accessibility(page, live_server, draw):
    open_draw(page, live_server, draw)
    number(page, 7).click()
    expect(page.get_by_role("status")).to_have_text("Number 7 added to your basket.")
    assert serious_issues(page) == []
