"""
Draws in the shop: the draw's page and its number grid (tapping a number adds
it to the basket, or removes it), the shop page's "Draw now on" box and draw
cards, and draw numbers in the basket.
"""
import html
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker
from salesman.core.utils import get_salesman_model
from wagtail.models import Site

from ..models import DRAW_RANGE_SIZE, Category, Draw, Product, ProductVariant, collated
from ..signals import customer_order_email, shop_order_email
from ..views import DRAW_CLOSED_MESSAGE, DRAW_HINT, DRAW_NONE_LEFT_MESSAGE, PAYMENT_IN_PROGRESS_MESSAGE
from .factories import ShopPageFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin_client():
    client = Client()
    client.force_login(baker.make("auth.User", is_superuser=True, is_staff=True))
    return client

Basket = get_salesman_model("Basket")


@pytest.fixture
def draw():
    draw = Draw.objects.create(name="Christmas 50/50", price=Decimal(2))
    draw.add_numbers(1, 100)
    return draw


def number(draw, n):
    return draw.variants.get(draw_number=n)


def take(draw, *numbers):
    """Numbers taken (e.g. by other baskets)"""
    draw.variants.filter(draw_number__in=numbers).update(stock=0)


@pytest.fixture(autouse=True)
def shop_url(home_page):
    Site.objects.filter(is_default_site=True).update(root_page=home_page)
    return ShopPageFactory(parent=home_page, title="Shop", slug="shop").url


def page(client, draw, **params):
    return client.get(draw.get_absolute_url(), params)


def post(client, draw, htmx=True, **data):
    data.setdefault("range", "0")
    data.setdefault("show_taken", "1")
    headers = {"HX-Request": "true"} if htmx else {}
    return client.post(reverse("shop:draw_numbers", args=(draw.id,)), data, headers=headers)


def tap(client, draw, n, **data):
    return post(client, draw, number=str(number(draw, n).id), **data)


def basket_numbers(client):
    basket = Basket.objects.get(id=client.session["BASKET_ID"])
    return sorted(item.product.draw_number for item in basket.get_items())


def text(resp):
    return " ".join(html.unescape(resp.content.decode()).split())


# The draw's page


def test_draw_page(client, draw):
    draw.sales_close = timezone.now() + timedelta(days=3)
    draw.save()
    take(draw, 3, 4)
    resp = page(client, draw)
    assert [template.name for template in resp.templates][0] == "shop/draw_page.html"
    grid = resp.context["grid"]
    assert [(n.number, n.status) for n in grid.numbers[:5]] == [
        (1, "available"),
        (2, "available"),
        (3, "taken"),
        (4, "taken"),
        (5, "available"),
    ]
    assert len(grid.numbers) == 100
    content = text(resp)
    assert "£2.00</strong> per number" in content
    assert "<dd>98 of 100</dd>" in content
    assert "Closes" in content
    assert DRAW_HINT in content
    assert "No numbers in your basket yet." in content
    # one range: no range buttons
    assert 'name="show_range"' not in content
    # (taken numbers can't be tapped)
    taken = number(draw, 3)
    assert (
        f'id="draw-number-{taken.id}" class="draw__number draw__number--taken" disabled '
        'aria-pressed="false" aria-label="Number 3, taken">3</button>'
    ) in content


def test_draw_page_ranges(client, draw):
    draw.add_numbers(101, 250)
    resp = page(client, draw, range="1")
    grid = resp.context["grid"]
    assert grid.ranges == [(0, "1–100"), (1, "101–200"), (2, "201–250")]
    assert [n.number for n in grid.numbers] == list(range(101, 201))
    content = text(resp)
    assert 'value="1" id="draw-range-' in content
    assert 'aria-pressed="true">101–200</button>' in content
    # (a range past the last: the last)
    assert page(client, draw, range="9").context["grid"].range_index == 2


def test_draw_page_closed(client, draw):
    draw.sales_close = timezone.now() - timedelta(minutes=1)
    draw.save()
    content = text(page(client, draw))
    assert "Sales for this draw closed on" in content
    assert "Thank you to everyone who took part!" in content
    assert "draw__grid" not in content


def test_draw_page_closed_by_hand(client, draw):
    # (not live: not in the shop)
    draw.live = False
    draw.save()
    assert page(client, draw).status_code == 404


def test_draw_page_all_taken(client, draw):
    take(draw, *range(1, 101))
    content = text(page(client, draw))
    assert "All numbers taken; check again later in case some become available" in content
    assert "<dd>0 of 100</dd>" in content


def test_taking_the_last_number(client, draw):
    # (not "all taken" for whoever has just taken the last one)
    take(draw, *range(1, 100))
    content = text(tap(client, draw, 100))
    assert "Number 100 added to your basket." in content
    assert "<dd>0 of 100</dd>" in content
    assert "All numbers taken" not in content
    # (but for everyone else)
    assert "All numbers taken" in text(page(Client(), draw))


def test_prize_so_far(draw):
    assert draw.prize_so_far() == 0
    with patch.object(Draw, "money_taken", return_value=Decimal("37.00")):
        assert draw.prize_so_far() == Decimal("18.50")


# Tapping numbers


def test_tap_adds_number(client, draw):
    resp = tap(client, draw, 23)
    assert resp.status_code == 200
    assert basket_numbers(client) == [23]
    assert number(draw, 23).stock == 0
    content = text(resp)
    # the parts of the grid, the details and the basket icon
    assert f'<span id="draw-message-{draw.id}" class="draw__message draw__message--success" hx-swap-oob="true">Number 23 added to your basket.</span>' in content
    for part in ["controls", "numbers", "summary", "details"]:
        assert f'id="draw-{part}-{draw.id}"' in content
    assert "id='basket-icon'" in content
    assert "In your basket: <strong>23</strong>" in content
    assert "1 × £2.00 = £2.00" in content
    assert "<dd>99 of 100</dd>" in content
    # (not the form)
    assert "<form" not in content
    resp = tap(client, draw, 7)
    assert "In your basket: <strong>7 and 23</strong>" in text(resp)


def test_numbers_listed(client, draw):
    for n in [50, 7, 23]:
        tap(client, draw, n)
    content = text(page(client, draw))
    assert "In your basket: <strong>7, 23 and 50</strong>" in content
    assert "3 × £2.00 = £6.00" in content
    yours = number(draw, 7)
    assert (
        f'id="draw-number-{yours.id}" class="draw__number draw__number--yours" '
        'aria-pressed="true" aria-label="Number 7, in your basket">7</button>'
    ) in content


def test_tap_again_removes(client, draw):
    tap(client, draw, 23)
    resp = tap(client, draw, 23)
    assert "Number 23 removed from your basket." in text(resp)
    assert basket_numbers(client) == []
    assert number(draw, 23).stock == 1


def test_tap_taken(client, draw):
    take(draw, 64)
    resp = tap(client, draw, 64)
    assert "draw__message--problem" in text(resp)
    assert "Sorry, number 64 has just been taken by someone else." in text(resp)
    assert not Basket.objects.exists()


def test_tap_not_live(client, draw):
    resp = post(client, draw, number="999999")
    assert "Sorry, that item is no longer available." in text(resp)


def test_tap_closed(client, draw):
    tap(client, draw, 5)
    draw.sales_close = timezone.now() - timedelta(minutes=1)
    draw.save()
    assert DRAW_CLOSED_MESSAGE in text(tap(client, draw, 6))
    # (numbers can still be removed)
    assert "Number 5 removed" in text(tap(client, draw, 5))


def test_tap_payment_in_progress(client, draw):
    tap(client, draw, 5)
    Basket.objects.get().start_payment("cs_1", "https://stripe", hold_until=None)
    assert PAYMENT_IN_PROGRESS_MESSAGE in text(tap(client, draw, 6))
    assert basket_numbers(client) == [5]


def test_tap_basket_limit(client, draw, settings):
    settings.SHOP_MAX_BASKET_ITEMS = 2
    tap(client, draw, 1)
    tap(client, draw, 2)
    assert "Sorry, your basket can only hold 2 items." in text(tap(client, draw, 3))
    assert basket_numbers(client) == [1, 2]


def test_lucky_dip(client, draw):
    draw.add_numbers(101, 200)
    take(draw, *range(1, 200))
    resp = post(client, draw, lucky_dip="1")
    assert "Lucky Dip: number 200 added to your basket." in text(resp)
    assert basket_numbers(client) == [200]
    # showing its range
    assert 'aria-pressed="true">101–200</button>' in text(resp)


def test_lucky_dip_number_taken_meanwhile(client, draw):
    take(draw, *range(3, 101))

    def shuffle(numbers):
        # (in order; and number 1 is taken by another basket after the
        # numbers left were found)
        numbers.sort()
        take(draw, 1)

    with patch("shop.views.random.shuffle", shuffle):
        resp = post(client, draw, lucky_dip="1")
    assert "Lucky Dip: number 2 added to your basket." in text(resp)


def test_lucky_dip_none_left(client, draw):
    take(draw, *range(1, 101))
    assert DRAW_NONE_LEFT_MESSAGE in text(post(client, draw, lucky_dip="1"))


def test_lucky_dip_closed(client, draw):
    draw.sales_close = timezone.now()
    draw.save()
    assert DRAW_CLOSED_MESSAGE in text(post(client, draw, lucky_dip="1"))


def test_lucky_dip_basket_limit(client, draw, settings):
    settings.SHOP_MAX_BASKET_ITEMS = 1
    tap(client, draw, 1)
    assert "your basket can only hold 1 item" in text(post(client, draw, lucky_dip="1"))


def test_lucky_dip_payment_in_progress(client, draw):
    tap(client, draw, 5)
    Basket.objects.get().start_payment("cs_1", "https://stripe", hold_until=None)
    assert PAYMENT_IN_PROGRESS_MESSAGE in text(post(client, draw, lucky_dip="1"))


def test_show_range(client, draw):
    draw.add_numbers(101, 200)
    resp = post(client, draw, show_range="1")
    assert f'id="draw-number-{number(draw, 150).id}"' in text(resp)
    assert f'id="draw-number-{number(draw, 50).id}"' not in text(resp)
    # (kept when a number's tapped)
    assert 'name="range" value="1"' in text(resp)
    assert f'id="draw-number-{number(draw, 150).id}"' in text(tap(client, draw, 150, range="1"))


def hide_taken(client, draw, **data):
    # (the checkbox isn't sent when it's unticked)
    return client.post(
        reverse("shop:draw_numbers", args=(draw.id,)), {"range": "0", **data}, headers={"HX-Request": "true"}
    )


def test_hide_taken(client, draw):
    take(draw, 3)
    tap(client, draw, 5)
    content = text(hide_taken(client, draw))
    assert f'id="draw-number-{number(draw, 3).id}"' not in content
    # (yours are shown)
    assert f'id="draw-number-{number(draw, 5).id}"' in content
    assert f'id="draw-show-taken-{draw.id}" hx-post' in content
    assert "All numbers taken" not in content


def test_hide_taken_none_left(client, draw):
    take(draw, *range(1, 101))
    resp = hide_taken(client, draw)
    assert resp.status_code == 200
    content = text(resp)
    assert "All numbers taken; check again later in case some become available" in content
    assert "draw-number-" not in content


@pytest.mark.parametrize(
    "shown_range,left,expected_range",
    [
        # the range shown, if it has numbers left
        (1, [150], 1),
        # else the nearest with numbers left (the earlier, if two are as near)
        (1, [50, 250], 0),
        (1, [250], 2),
        (0, [250], 2),
    ],
)
def test_hide_taken_moves_to_nearest_range(client, draw, shown_range, left, expected_range):
    draw.add_numbers(101, 300)
    take(draw, *[n for n in range(1, 301) if n not in left])
    resp = hide_taken(client, draw, range=str(shown_range))
    content = text(resp)
    assert f'name="range" value="{expected_range}"' in content
    for n in left:
        assert (f'id="draw-number-{number(draw, n).id}"' in content) == (
            (n - 1) // 100 == expected_range
        )


def test_without_javascript(client, draw):
    draw.add_numbers(101, 200)
    resp = tap(client, draw, 150, htmx=False, range="1")
    assert resp.status_code == 302
    assert resp.url == f"{draw.get_absolute_url()}?range=1"
    assert [str(m) for m in get_messages(resp.wsgi_request)] == ["Number 150 added to your basket."]
    resp = post(client, draw, htmx=False, show_range="0")
    assert resp.url == f"{draw.get_absolute_url()}?range=0"


def test_not_live_draw(client, draw):
    draw.live = False
    draw.save()
    assert tap(client, draw, 1).status_code == 404


def test_get_not_allowed(client, draw):
    assert client.get(reverse("shop:draw_numbers", args=(draw.id,))).status_code == 405


def test_range_of(draw):
    draw.add_numbers(101, 250)
    assert [draw.range_of(number(draw, n)) for n in [1, 100, 101, 200, 201, 250]] == [0, 0, 1, 1, 2, 2]
    assert DRAW_RANGE_SIZE == 100


# The shop page


def test_draw_now_on_box(client, shop_url, draw):
    draw.sales_close = timezone.now() + timedelta(days=3)
    draw.save()
    mug = baker.make(Product, name="Mug", category=baker.make(Category, title="Mugs"))
    baker.make(ProductVariant, product=mug, stock=5)
    closed = Draw.objects.create(name="Summer 50/50", price=2, sales_close=timezone.now())
    closed.add_numbers(1, 10)
    resp = client.get(shop_url)
    assert resp.context["draws"] == [draw]
    content = text(resp)
    assert ">Draw now on</h2>" in content
    assert "£2.00</strong> per number · 100 numbers left · Closes" in content
    # not with the products
    assert [category.title for category, _ in resp.context["product_groups"]] == ["Mugs"]
    # the Draws category button first
    assert [category.title for category in resp.context["filter_categories"]] == ["Draws", "Mugs"]
    # (with an icon, like Special offers, as it isn't a product category)
    assert (
        '<a href="?category=draws" class="shop-categories__special">'
        '<i class="fa-solid fa-ticket" aria-hidden="true"></i>Draws</a>'
    ) in content


def test_two_draws_on(client, shop_url, draw):
    other = Draw.objects.create(name="Easter 50/50", price=2)
    other.add_numbers(1, 10)
    take(other, *range(1, 11))
    content = text(client.get(shop_url))
    assert ">Draws now on</h2>" in content
    assert "All numbers taken" in content


def test_draws_category(client, shop_url, draw):
    closed = Draw.objects.create(name="Summer 50/50", price=2, sales_close=timezone.now())
    closed.add_numbers(1, 10)
    sold_out = Draw.objects.create(name="Easter 50/50", price=2)
    sold_out.add_numbers(1, 2)
    take(sold_out, 1, 2)
    take(draw, 1)
    resp = client.get(shop_url, {"category": "draws"})
    assert resp.context["draws"] == []
    content = text(resp)
    assert "99 numbers left" in content
    assert "Choose numbers</a>" in content
    assert "Sales closed" in content
    assert "All numbers taken" in content
    assert content.count("See the draw</a>") == 2


def test_draws_in_search(client, shop_url, draw):
    resp = client.get(shop_url, {"q": "50/50"})
    assert resp.context["draws"] == []
    assert "shop-card--draw" in text(resp)


# The basket


def basket_page(client):
    return text(client.get(reverse("shop:basket")))


def test_basket_draw_numbers(client, draw):
    mug = baker.make(ProductVariant, product=baker.make(Product, name="Mug"), stock=5, price=10)
    tap(client, draw, 7)
    basket = Basket.objects.get()
    basket.add(mug)
    content = basket_page(client)
    assert "Number 7" in content
    # no quantity buttons for the number, only the mug
    assert content.count('aria-label="More"') == 1
    assert "Sales for this draw have closed" not in content


def test_basket_closed_draw(client, draw):
    tap(client, draw, 7)
    draw.sales_close = timezone.now()
    draw.save()
    assert "Sales for this draw have closed: remove this number to check out." in basket_page(client)
    resp = client.get(reverse("shop:checkout") + "?payment-method=stripe")
    assert resp.status_code == 302
    assert resp.url == reverse("shop:basket")
    assert [str(m) for m in get_messages(resp.wsgi_request)] == [
        "Sales for Christmas 50/50 have closed: remove its numbers from your basket to check out."
    ]


def test_basket_two_closed_draws(client, draw):
    other = Draw.objects.create(name="Easter 50/50", price=2)
    other.add_numbers(1, 10)
    tap(client, draw, 7)
    tap(client, draw, 8)
    tap(client, other, 1)
    Draw.objects.update(sales_close=timezone.now())
    resp = client.get(reverse("shop:checkout") + "?payment-method=stripe")
    assert [str(m) for m in get_messages(resp.wsgi_request)] == [
        "Sales for Christmas 50/50 and Easter 50/50 have closed: remove their numbers "
        "from your basket to check out."
    ]


def test_checkout_open_draw(client, draw):
    tap(client, draw, 7)
    resp = client.get(reverse("shop:checkout") + "?payment-method=stripe")
    assert resp.status_code == 200


# A draw's numbers together, in order (other items in the order they were added)


@pytest.fixture
def mixed_basket_client(client, draw):
    """Number 50, a mug, then numbers 7 and 23"""
    mug = baker.make(ProductVariant, product=baker.make(Product, name="Mug"), stock=5, price=10)
    tap(client, draw, 50)
    Basket.objects.get().add(mug)
    tap(client, draw, 7)
    tap(client, draw, 23)
    return client


def positions(content, *texts):
    return [content.index(text) for text in texts]


def test_basket_numbers_in_order(mixed_basket_client):
    content = basket_page(mixed_basket_client)
    numbers = positions(content, "Number 7", "Number 23", "Number 50", "Mug")
    assert numbers == sorted(numbers)


def mixed_order(client):
    basket = Basket.objects.get(id=client.session["BASKET_ID"])
    basket.extra.update({"email": "c@test.com", "name": "Cat"})
    basket.save()
    Order = get_salesman_model("Order")
    return Order.objects.create_from_basket(basket, None, status=Order.Status.PROCESSING)


def test_collated(mixed_basket_client):
    order = mixed_order(mixed_basket_client)
    # (as added)
    assert [item.name for item in order.items.all()] == [
        "Christmas 50/50 - Number 50", "Mug", "Christmas 50/50 - Number 7", "Christmas 50/50 - Number 23"
    ]
    assert [item.name for item in collated(order.items.all())] == [
        "Christmas 50/50 - Number 7",
        "Christmas 50/50 - Number 23",
        "Christmas 50/50 - Number 50",
        "Mug",
    ]


def test_emails_numbers_in_order(mixed_basket_client):
    order = mixed_order(mixed_basket_client)
    for email in [customer_order_email(order), shop_order_email(order)]:
        text = email.text
        numbers = positions(text, "Number 7", "Number 23", "Number 50", "Mug")
        assert numbers == sorted(numbers)


def test_order_pages_numbers_in_order(mixed_basket_client, admin_client):
    order = mixed_order(mixed_basket_client)
    content = text(mixed_basket_client.get(reverse("shop:order_status", args=(order.token,))))
    numbers = positions(content, "Number 7", "Number 23", "Number 50", "Mug")
    assert numbers == sorted(numbers)
    items = admin_client.get(reverse("shop_orders:edit", args=(order.pk,))).context["items"]
    assert [item.name for item in items][:3] == [
        "Christmas 50/50 - Number 7",
        "Christmas 50/50 - Number 23",
        "Christmas 50/50 - Number 50",
    ]
