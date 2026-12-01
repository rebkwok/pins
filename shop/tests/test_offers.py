"""
Offers: a price for a set of items bought together (e.g. a calendar and a pack
of Christmas cards for £16, or 2 T-shirts for £20), applied in the basket as a
discount row; the items are ordinary basket items, so stock is tracked as usual.
"""
import html
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker
from salesman.core.utils import get_salesman_model
from wagtail.images.tests.utils import get_test_image_file
from wagtail.models import Site

from ..models import (
    OFFER_TOO_FEW_ITEMS_MESSAGE,
    Category,
    Offer,
    OfferPart,
    ProductImage,
    ProductVariant,
    SaleProduct,
)
from ..signals import order_items_lines
from .factories import ShopPageFactory

pytestmark = pytest.mark.django_db

Basket = get_salesman_model("Basket")
Order = get_salesman_model("Order")


def make_variant(name, price, variant_name="", **kwargs):
    product = baker.make("shop.Product", name=name, price=price, **kwargs)
    return baker.make(
        "shop.ProductVariant", product=product, variant_name=variant_name, stock=20
    )


@pytest.fixture
def calendar():
    return make_variant("Calendar", 15)


@pytest.fixture
def cards():
    """Christmas cards: singles (£1), and packs of 8 (£5.25)"""
    single = make_variant("Christmas cards", 1, "Single")
    pack = baker.make(
        "shop.ProductVariant",
        product=single.product,
        variant_name="Pack of 8",
        price=Decimal("5.25"),
        stock=20,
    )
    return single, pack


@pytest.fixture
def tshirts():
    """Medium (£12) and XXL (£14) T-shirts"""
    medium = make_variant("T-shirt", 12, "Medium")
    xxl = baker.make(
        "shop.ProductVariant", product=medium.product, variant_name="XXL", price=14, stock=20
    )
    return medium, xxl


def make_offer(name, price, parts, **kwargs):
    """parts: (product, quantity) or (product, variant, quantity)"""
    offer = Offer.objects.create(name=name, price=Decimal(price), **kwargs)
    for part in parts:
        product, variant, quantity = part if len(part) == 3 else (part[0], None, part[1])
        OfferPart.objects.create(offer=offer, product=product, variant=variant, quantity=quantity)
    return offer


@pytest.fixture
def calendar_offer(calendar, cards):
    _, pack = cards
    return make_offer(
        "Calendar + 8 Christmas cards for £16",
        16,
        [(calendar.product, 1), (pack.product, pack, 1)],
    )


@pytest.fixture
def tshirt_offer(tshirts):
    return make_offer("2 T-shirts for £20", 20, [(tshirts[0].product, 2)])


def basket_with(*items):
    """items: variant, or (variant, quantity)"""
    basket = baker.make(Basket, shipping_method="collect")
    for item in items:
        variant, quantity = item if isinstance(item, tuple) else (item, 1)
        basket.add(variant, quantity=quantity)
    basket.update(request=None)
    return basket


def offer_rows(basket):
    return {
        key: (row.data["label"], row.data["amount"])
        for key, row in basket.extra_rows.items()
        if key.startswith("offer")
    }


def test_offer_applied(calendar_offer, calendar, cards):
    basket = basket_with(calendar, cards[1])
    # £15 + £5.25, for £16
    assert offer_rows(basket) == {
        f"offer-{calendar_offer.id}": ("Offer: Calendar + 8 Christmas cards for £16", "-4.25")
    }
    assert basket.total == 16
    assert basket.extra_rows[f"offer-{calendar_offer.id}"].data["extra"] == {
        "offer": calendar_offer.id,
        "times": 1,
    }


def test_offer_needs_all_its_items(calendar_offer, calendar, cards):
    assert offer_rows(basket_with(calendar)) == {}
    # single cards aren't the pack of 8 the offer needs
    assert offer_rows(basket_with(calendar, (cards[0], 8))) == {}


def test_offer_items_stock(calendar_offer, calendar, cards):
    # the offer's items are reserved from stock as usual
    basket_with(calendar, cards[1])
    calendar.refresh_from_db()
    cards[1].refresh_from_db()
    assert (calendar.stock, cards[1].stock) == (19, 19)


def test_offer_extra_items_full_price(calendar_offer, calendar, cards):
    basket = basket_with((calendar, 2), cards[1])
    assert basket.total == 16 + 15


@pytest.mark.parametrize("quantity,times,total", [(1, 0, 12), (2, 1, 20), (3, 1, 32), (4, 2, 40)])
def test_offer_multiples(tshirt_offer, tshirts, quantity, times, total):
    basket = basket_with((tshirts[0], quantity))
    rows = offer_rows(basket)
    if times:
        label = "Offer: 2 T-shirts for £20" + (f" (x{times})" if times > 1 else "")
        assert rows == {f"offer-{tshirt_offer.id}": (label, f"-{4 * times:.2f}")}
    else:
        assert rows == {}
    assert basket.total == total


def test_offer_any_variants(tshirt_offer, tshirts):
    basket = basket_with(*tshirts)
    # £12 + £14
    assert basket.total == 20


def test_offer_uses_cheapest_items(tshirt_offer, tshirts):
    medium, xxl = tshirts
    basket = basket_with((medium, 2), (xxl, 1))
    # the 2 mediums (£24) for £20, and the XXL at £14
    assert offer_rows(basket)[f"offer-{tshirt_offer.id}"][1] == "-4.00"
    assert basket.total == 34


def test_offer_max_per_order(tshirt_offer, tshirts):
    tshirt_offer.max_per_order = 1
    tshirt_offer.save()
    basket = basket_with((tshirts[0], 4))
    assert offer_rows(basket)[f"offer-{tshirt_offer.id}"] == ("Offer: 2 T-shirts for £20", "-4.00")
    assert basket.total == 20 + 24


def test_offer_variant_part_chosen_first(tshirts):
    medium, xxl = tshirts
    # a medium and another T-shirt: the medium (the cheapest) isn't taken by the
    # "any T-shirt" part
    offer = make_offer("Medium + any T-shirt", 20, [(medium.product, 1), (medium.product, medium, 1)])
    basket = basket_with(medium, xxl)
    assert offer_rows(basket)[f"offer-{offer.id}"][1] == "-6.00"


def test_offer_not_cheaper(tshirts):
    make_offer("2 T-shirts for £25", 25, [(tshirts[0].product, 2)])
    basket = basket_with((tshirts[0], 2))
    assert offer_rows(basket) == {}
    assert basket.total == 24


@pytest.fixture
def tshirt_sale(tshirts):
    sale = baker.make(
        "shop.Sale",
        name="Sale",
        start_date=timezone.now() - timedelta(days=1),
        end_date=timezone.now() + timedelta(days=1),
    )
    return SaleProduct.objects.create(sale=sale, product=tshirts[0].product, discount=10)


def test_offer_after_sale_prices(tshirt_offer, tshirts, tshirt_sale):
    # 2 x £10.80 in the sale, for £20
    basket = basket_with((tshirts[0], 2))
    assert offer_rows(basket)[f"offer-{tshirt_offer.id}"][1] == "-1.60"
    assert basket.total == 20


def test_offer_not_used_when_sale_cheaper(tshirt_offer, tshirts, tshirt_sale):
    tshirt_sale.discount = 25
    tshirt_sale.save()
    # 2 x £9 in the sale
    basket = basket_with((tshirts[0], 2))
    assert offer_rows(basket) == {}
    assert basket.total == 18


def test_overlapping_offers_smallest_saving_first(tshirt_offer, tshirts):
    # 2 T-shirts for £20 saves £4, 3 for £27 saves £9: with 3 T-shirts, only one
    # offer can apply, and the smaller saving is used
    make_offer("3 T-shirts for £27", 27, [(tshirts[0].product, 3)])
    basket = basket_with((tshirts[0], 3))
    assert offer_rows(basket) == {f"offer-{tshirt_offer.id}": ("Offer: 2 T-shirts for £20", "-4.00")}
    assert basket.total == 32


def test_different_offers_together(tshirt_offer, calendar_offer, tshirts, calendar, cards):
    basket = basket_with((tshirts[0], 2), calendar, cards[1])
    assert set(offer_rows(basket)) == {f"offer-{tshirt_offer.id}", f"offer-{calendar_offer.id}"}
    assert basket.total == 36


@pytest.mark.parametrize(
    "fields,applied",
    [
        ({"active": False}, False),
        ({"start_date": datetime(2026, 11, 30, tzinfo=UTC)}, False),
        ({"start_date": datetime(2026, 11, 28, tzinfo=UTC)}, True),
        ({"end_date": datetime(2026, 11, 29, 12, tzinfo=UTC)}, False),
        ({"end_date": datetime(2026, 11, 30, tzinfo=UTC)}, True),
    ],
)
def test_current_offers(tshirt_offer, tshirts, freezer, fields, applied):
    freezer.move_to(datetime(2026, 11, 29, 12, tzinfo=UTC))
    Offer.objects.filter(pk=tshirt_offer.pk).update(**fields)
    assert bool(offer_rows(basket_with((tshirts[0], 2)))) == applied


def test_offer_with_discount_code(tshirt_offer, tshirts):
    basket = basket_with((tshirts[0], 2))
    basket.set_discount_code(baker.make("shop.DiscountCode", code="FIVE", amount=5))
    basket.update(request=None)
    # the code comes off after the offer
    assert basket.total == 15


def test_no_offers_empty_basket(tshirt_offer):
    assert basket_with().extra_rows == {}


# Orders


def test_order_offer_rows(tshirt_offer, tshirts):
    basket = basket_with((tshirts[0], 2))
    order = Order.objects.create_from_basket(basket, request=None)
    assert [(row["label"], row["amount"]) for row in order.offer_rows] == [
        ("Offer: 2 T-shirts for £20", "-4.00")
    ]
    assert order.total == 20
    # each item keeps its own price (e.g. for refunds and dispatch)
    assert [str(item.total) for item in order.items.all()] == ["24.00"]


def test_order_email_lines(tshirt_offer, tshirts):
    basket = basket_with((tshirts[0], 2))
    order = Order.objects.create_from_basket(basket, request=None)
    _, totals = order_items_lines(order, list(order.items.all()))
    assert totals.as_text() == (
        "Offer: 2 T-shirts for £20 (-£4.00)\nTotal: £20.00 (including discount)"
    )


def test_order_email_lines_offer_and_code(tshirt_offer, tshirts):
    basket = basket_with((tshirts[0], 2))
    basket.set_discount_code(baker.make("shop.DiscountCode", code="FIVE", amount=5))
    basket.update(request=None)
    order = Order.objects.create_from_basket(basket, request=None)
    _, totals = order_items_lines(order, list(order.items.all()))
    assert totals.as_text() == (
        "Offer: 2 T-shirts for £20 (-£4.00)\nDiscount code: FIVE (-£5.00)\n"
        "Total: £15.00 (including discount)"
    )


# Deleting an offer's products or variants stops the offer


def test_deleting_product_stops_offer(calendar_offer, tshirt_offer, calendar):
    calendar.product.delete()
    calendar_offer.refresh_from_db()
    tshirt_offer.refresh_from_db()
    assert not calendar_offer.active
    assert calendar_offer.status() == "Stopped"
    assert tshirt_offer.active


def test_deleting_offer_variant_stops_offer(calendar_offer, tshirt_offer, cards, tshirts):
    cards[1].delete()
    calendar_offer.refresh_from_db()
    assert not calendar_offer.active
    # an offer for any of the product's variants carries on
    tshirts[1].delete()
    tshirt_offer.refresh_from_db()
    assert tshirt_offer.active


# The model


def test_offer_str_and_items(calendar_offer):
    assert str(calendar_offer) == "Calendar + 8 Christmas cards for £16"
    assert calendar_offer.items_display() == "1 x Calendar, 1 x Christmas cards - Pack of 8"


def test_offer_status(tshirt_offer, freezer):
    freezer.move_to(datetime(2026, 11, 29, 12, tzinfo=UTC))
    assert tshirt_offer.status() == "On"
    tshirt_offer.start_date = datetime(2026, 11, 30, tzinfo=UTC)
    assert tshirt_offer.status() == "Not started"
    tshirt_offer.start_date = None
    tshirt_offer.end_date = datetime(2026, 11, 29, tzinfo=UTC)
    assert tshirt_offer.status() == "Ended"


def test_part_variant_of_another_product(calendar, tshirts):
    part = OfferPart(product=calendar.product, variant=tshirts[0], quantity=1)
    with pytest.raises(Exception, match="Choose one of the product's variants"):
        part.full_clean(exclude=["offer"])


# Admin


@pytest.fixture
def admin_client(client):
    client.force_login(baker.make("auth.User", is_superuser=True, is_staff=True))
    return client


def offer_form_data(parts, **fields):
    data = {
        "name": "2 T-shirts for £20",
        "price": "20.00",
        "active": "on",
        "start_date": "",
        "end_date": "",
        "max_per_order": "",
        "parts-TOTAL_FORMS": str(len(parts)),
        "parts-INITIAL_FORMS": "0",
        "parts-MIN_NUM_FORMS": "1",
        "parts-MAX_NUM_FORMS": "1000",
        **fields,
    }
    for index, (product, variant, quantity) in enumerate(parts):
        data.update(
            {
                f"parts-{index}-product": str(product.pk),
                f"parts-{index}-variant": str(variant.pk) if variant else "",
                f"parts-{index}-quantity": str(quantity),
                f"parts-{index}-ORDER": str(index + 1),
                f"parts-{index}-DELETE": "",
                f"parts-{index}-id": "",
            }
        )
    return data


def test_admin_list(admin_client, calendar_offer):
    content = admin_client.get(reverse("wagtailsnippets_shop_offer:list")).content.decode()
    assert "Calendar + 8 Christmas cards" in content
    assert "1 x Calendar, 1 x Christmas cards - Pack of 8" in content


def test_admin_variant_chooser_linked_to_product(admin_client, tshirt_offer):
    content = html.unescape(
        admin_client.get(reverse("wagtailsnippets_shop_offer:edit", args=(tshirt_offer.pk,))).content.decode()
    )
    # the item's variant chooser passes its product to the chooser
    assert '"linkedFields": {"product": {"match": "^id_parts-' in content
    assert '"append": "product"}}' in content


def test_variant_chooser_filtered_by_product(admin_client, tshirts, calendar):
    url = reverse("wagtailsnippetchoosers_shop_productvariant:choose")
    content = admin_client.get(url, {"product": tshirts[0].product_id}).content.decode()
    assert "T-shirt - Medium" in content
    assert "T-shirt - XXL" in content
    assert "Calendar" not in content
    # (all variants, without a product)
    assert "Calendar" in admin_client.get(url).content.decode()


def test_admin_create(admin_client, tshirts):
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_offer:add"),
        offer_form_data([(tshirts[0].product, None, 2)]),
    )
    assert resp.status_code == 302
    offer = Offer.objects.get()
    assert offer.items_display() == "2 x T-shirt"


def test_admin_create_too_few_items(admin_client, tshirts):
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_offer:add"),
        offer_form_data([(tshirts[0].product, None, 1)]),
    )
    assert resp.status_code == 200
    assert OFFER_TOO_FEW_ITEMS_MESSAGE in html.unescape(resp.content.decode())
    assert not Offer.objects.exists()


def test_admin_create_wrong_variant(admin_client, calendar, tshirts):
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_offer:add"),
        offer_form_data([(calendar.product, tshirts[0], 2)]),
    )
    assert resp.status_code == 200
    assert "Choose one of the product&#x27;s variants." in resp.content.decode()
    assert not Offer.objects.exists()


def test_admin_create_end_before_start(admin_client, tshirts):
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_offer:add"),
        offer_form_data(
            [(tshirts[0].product, None, 2)],
            start_date="2026-12-02 10:00",
            end_date="2026-12-01 10:00",
        ),
    )
    assert resp.status_code == 200
    assert "The end date must be after the start date." in resp.content.decode()
    assert not Offer.objects.exists()


def test_admin_price_minimum(admin_client, tshirts):
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_offer:add"),
        offer_form_data([(tshirts[0].product, None, 2)], price="0.20"),
    )
    assert resp.status_code == 200
    assert not Offer.objects.exists()


# Showing offers to customers: the shop page's cards, the offer's page, the note
# on its products' pages, and the basket's "Add ... to get ..."


@pytest.fixture
def shop_url(home_page):
    Site.objects.filter(is_default_site=True).update(root_page=home_page)
    return ShopPageFactory(parent=home_page, title="Shop", slug="shop").url


def test_shop_page_offers(shop_url, calendar_offer, tshirt_offer, calendar):
    tshirt_offer.description = "Mix and match"
    tshirt_offer.save()
    resp = Client().get(shop_url)
    # (in name order)
    assert resp.context["offers"] == [tshirt_offer, calendar_offer]
    content = resp.content.decode()
    assert "Special offers" in content
    assert "discount applied at checkout" in content
    assert "<p>Mix and match</p>" in content
    assert "(unavailable)" not in content
    # each item, linking to its product's page (with a photo, or the logo)
    assert f'<a href="{calendar.product.get_absolute_url()}" class="shop-offer__item">' in content
    # (an item that's one variant: with the variant chosen on the product's page)
    assert (
        f'<a href="{calendar_offer.parts.get(variant__isnull=False).url()}" class="shop-offer__item">'
    ) in content
    assert "<span>1 x Christmas cards - Pack of 8</span>" in content
    assert 'class="shop-offer__no-photo"' in content
    # what the items usually cost (at their cheapest): £15 + £5.25
    assert '<s aria-label="Usually £20.25">£20.25</s>' in content
    assert "<strong>£16.00</strong>" in content



def test_shop_page_offer_item_sold_out(shop_url, calendar_offer, calendar, cards):
    # the offer is still shown, with its sold out item marked
    ProductVariant.objects.filter(pk=cards[1].pk).update(stock=0)
    resp = Client().get(shop_url)
    assert resp.context["offers"] == [calendar_offer]
    content = resp.content.decode()
    assert (
        '<h3 class="shop-offer__name">Calendar + 8 Christmas cards for £16 '
        '<span class="shop-offer__unavailable">(unavailable)</span></h3>'
    ) in content
    assert f'<a href="{calendar.product.get_absolute_url()}" class="shop-offer__item">' in content
    assert (
        f'<a href="{cards[1].product.get_absolute_url()}?variant={cards[1].id}" '
        'class="shop-offer__item shop-offer__item--sold-out">'
    ) in content
    assert content.count('<span class="shop-offer__sold-out" aria-hidden="true">Sold out</span>') == 1
    assert (
        '<span>1 x Christmas cards - Pack of 8<span class="visually-hidden"> (sold out)</span></span>'
    ) in content



def client_with_basket(basket):
    client = Client()
    session = client.session
    session["BASKET_ID"] = basket.id
    session.save()
    return client


def test_shop_page_offer_last_item_in_basket(shop_url, calendar_offer, tshirt_offer, cards, tshirts):
    # the visitor has the last pack of cards (and the last T-shirt, for the
    # offer for any T-shirt): they can still get the offers
    ProductVariant.objects.filter(pk=cards[1].pk).update(stock=1)
    ProductVariant.objects.filter(pk=tshirts[0].pk).update(stock=1)
    ProductVariant.objects.filter(pk=tshirts[1].pk).update(stock=0)
    client = client_with_basket(basket_with(cards[1], tshirts[0]))
    content = client.get(shop_url).content.decode()
    assert "(unavailable)" not in content
    assert "Sold out" not in content
    # (but not for other visitors)
    content = Client().get(shop_url).content.decode()
    assert content.count("(unavailable)") == 2
    assert content.count("Sold out</span>") == 2


@pytest.mark.parametrize("query", ["?q=calendar", "?category=x"])
def test_shop_page_offers_not_in_search_or_category(shop_url, calendar_offer, query):
    assert Client().get(shop_url + query).context["offers"] == []


def test_shop_page_no_offers(shop_url):
    resp = Client().get(shop_url)
    assert "Special offers" not in resp.content.decode()
    assert resp.context["offers_category_slug"] is None


# The "Special offers" category button: just the offers


def test_offers_category(shop_url, calendar_offer, calendar):
    resp = Client().get(shop_url)
    content = html.unescape(resp.content.decode())
    assert (
        '<a href="?category=special-offers" class="shop-categories__special">'
        '<i class="fa-solid fa-tag" aria-hidden="true"></i>Special offers</a>'
    ) in content
    resp = Client().get(shop_url + "?category=special-offers")
    assert resp.context["offers"] == [calendar_offer]
    assert resp.context["products"] == []
    content = html.unescape(resp.content.decode())
    assert (
        '<a href="?category=special-offers" class="shop-categories__special" aria-current="true">'
        '<i class="fa-solid fa-tag" aria-hidden="true"></i>Special offers</a>'
    ) in content
    assert "There's nothing in this category" not in content


def test_offers_category_no_offers(shop_url, calendar_offer):
    calendar_offer.active = False
    calendar_offer.save()
    content = html.unescape(Client().get(shop_url + "?category=special-offers").content.decode())
    assert "There's nothing in this category at the moment." in content


def test_offers_category_search(shop_url, calendar_offer, calendar):
    resp = Client().get(shop_url + "?category=special-offers&q=calendar")
    assert resp.context["offers"] == []


def test_category_slug_reserved_for_offers():
    category = Category(title="Special offers")
    with pytest.raises(Exception, match="the shop's web address for its special offers"):
        category.full_clean()


def test_offers_with_items_not_in_shop_not_shown(calendar_offer, tshirt_offer, calendar, cards):
    calendar.product.live = False
    calendar.product.save()
    assert Offer.shown_offers() == [tshirt_offer]
    calendar.product.live = True
    calendar.product.save()
    # the offer's variant isn't live
    cards[1].live = False
    cards[1].save()
    assert Offer.shown_offers() == [tshirt_offer]


def test_offer_without_live_variants_not_shown(tshirt_offer, tshirts):
    ProductVariant.objects.filter(product=tshirts[0].product).update(live=False)
    assert Offer.shown_offers() == []


def test_part_image(calendar_offer, calendar, cards):
    calendar_part, cards_part = calendar_offer.parts.order_by("sort_order", "id")
    assert cards_part.image is None
    image = baker.make("wagtailimages.Image", file=get_test_image_file())
    ProductImage.objects.create(product=cards[0].product, image=image)
    assert cards_part.image == image
    # the variant's own image
    variant_image = baker.make("wagtailimages.Image", file=get_test_image_file())
    cards[1].image = variant_image
    cards[1].save()
    cards_part.refresh_from_db()
    assert cards_part.image == variant_image
    # (its product's image, for a variant without one)
    ProductImage.objects.create(product=calendar.product, image=image)
    assert calendar_part.image == image


def test_usual_price_not_more(tshirts):
    offer = make_offer("2 T-shirts for £24", 24, [(tshirts[0].product, 2)])
    assert offer.usual_price() is None


def test_usual_price_variant_with_sale(calendar_offer, cards, calendar):
    SaleProduct.objects.create(
        sale=baker.make(
            "shop.Sale",
            name="Sale",
            start_date=timezone.now() - timedelta(days=1),
            end_date=timezone.now() + timedelta(days=1),
        ),
        product=calendar.product,
        discount=10,
    )
    # £13.50 + £5.25
    assert calendar_offer.usual_price() == Decimal("18.75")


def test_product_page_offer_note(client, shop_url, calendar_offer, tshirt_offer, calendar):
    resp = client.get(calendar.product.get_absolute_url())
    assert resp.context["offers"] == [calendar_offer]
    # (linking to the shop page's "Special offers" category)
    assert 'Special offer: <a href="/shop/?category=special-offers">' in resp.content.decode()


def test_product_page_offer_note_last_item_in_basket(shop_url, calendar_offer, calendar, cards):
    ProductVariant.objects.filter(pk=cards[1].pk).update(stock=1)
    client = client_with_basket(basket_with(cards[1]))
    assert client.get(calendar.product.get_absolute_url()).context["offers"] == [calendar_offer]


def test_product_page_no_offer_note_sold_out_item(client, shop_url, calendar_offer, calendar, cards):
    ProductVariant.objects.filter(pk=cards[1].pk).update(stock=0)
    resp = client.get(calendar.product.get_absolute_url())
    assert resp.context["offers"] == []
    assert "Special offer:" not in resp.content.decode()


# The basket's nudges


def nudges(basket):
    return [
        (nudge.offer, [f"{item.count} x {item.part.name}" for item in nudge.missing])
        for nudge in basket.offer_nudges
    ]


def test_nudge(calendar_offer, tshirt_offer, calendar, tshirts):
    basket = basket_with(calendar, tshirts[0])
    assert nudges(basket) == [
        (tshirt_offer, ["1 x T-shirt"]),
        (calendar_offer, ["1 x Christmas cards - Pack of 8"]),
    ]


def test_nudge_after_offer_used(tshirt_offer, tshirts):
    # 3 T-shirts: the offer once, and 1 more gets it again
    assert nudges(basket_with((tshirts[0], 3))) == [(tshirt_offer, ["1 x T-shirt"])]
    assert nudges(basket_with((tshirts[0], 4))) == []


def test_no_nudge_at_max_per_order(tshirt_offer, tshirts):
    tshirt_offer.max_per_order = 1
    tshirt_offer.save()
    assert nudges(basket_with((tshirts[0], 3))) == []


def test_no_nudge_without_offer_items(tshirt_offer, calendar):
    assert nudges(basket_with(calendar)) == []


def test_no_nudge_offer_not_shown(tshirt_offer, calendar_offer, calendar, cards):
    cards[1].live = False
    cards[1].save()
    assert nudges(basket_with(calendar)) == []


@pytest.mark.parametrize("unlimited", [False, True])
def test_no_nudge_missing_items_out_of_stock(calendar_offer, calendar, cards, unlimited):
    if unlimited:
        cards[1].product.unlimited_stock = True
        cards[1].product.save()
        assert nudges(basket_with(calendar)) != []
    else:
        ProductVariant.objects.filter(pk=cards[1].pk).update(stock=0)
        assert nudges(basket_with(calendar)) == []


def test_no_nudge_missing_product_out_of_stock(tshirt_offer, calendar_offer, calendar, tshirts):
    offer = make_offer("Calendar + T-shirt", 25, [(calendar.product, 1), (tshirts[0].product, 1)])
    ProductVariant.objects.filter(product=tshirts[0].product).update(stock=0)
    assert offer not in [nudge.offer for nudge in basket_with(calendar).offer_nudges]



@pytest.mark.parametrize("stock,nudged", [(1, False), (2, True)])
def test_no_nudge_not_enough_variant_stock(calendar, cards, stock, nudged):
    # the offer needs 2 packs of cards, so 1 left isn't enough
    offer = make_offer("Calendar + 2 packs", 20, [(calendar.product, 1), (cards[1].product, cards[1], 2)])
    ProductVariant.objects.filter(pk=cards[1].pk).update(stock=stock)
    assert (offer in [nudge.offer for nudge in basket_with(calendar).offer_nudges]) == nudged


@pytest.mark.parametrize("xxl_stock,nudged", [(0, False), (1, True)])
def test_no_nudge_not_enough_product_stock(calendar, tshirts, xxl_stock, nudged):
    # the offer needs 2 T-shirts, of any size: 1 medium and 1 XXL is enough
    offer = make_offer("Calendar + 2 T-shirts", 30, [(calendar.product, 1), (tshirts[0].product, 2)])
    ProductVariant.objects.filter(pk=tshirts[0].pk).update(stock=1)
    ProductVariant.objects.filter(pk=tshirts[1].pk).update(stock=xxl_stock)
    assert (offer in [nudge.offer for nudge in basket_with(calendar).offer_nudges]) == nudged


@pytest.mark.parametrize(
    "shared_stock,count,expected",
    [
        # singles from the shared stock (packs of 8 take 8 each)
        (3, 3, True),
        (3, 4, False),
        (0, 1, False),
    ],
)
def test_offer_part_has_stock_for_shared_stock(cards, shared_stock, count, expected):
    product = cards[0].product
    product.shares_stock = True
    product.stock = shared_stock
    product.save()
    ProductVariant.objects.filter(pk=cards[1].pk).update(pack_size=8)
    part = OfferPart(product=product, quantity=count)
    assert part.has_stock_for(count) == expected


@pytest.mark.parametrize("live", [True, False])
def test_offer_part_has_stock_for_unlimited(tshirts, live):
    product = tshirts[0].product
    product.unlimited_stock = True
    product.save()
    ProductVariant.objects.filter(product=product).update(stock=0, live=live)
    assert OfferPart(product=product, quantity=5).has_stock_for(5) == live


@pytest.fixture
def nudge_client(client, shop_url, calendar_offer, calendar):
    basket = basket_with((calendar, 2))
    session = client.session
    session["BASKET_ID"] = basket.id
    session.save()
    client.basket = basket
    return client


NUDGE = "Add 1 x <a href=\"{}\">Christmas cards - Pack of 8</a>\n            to get Calendar + 8 Christmas cards for £16"


def nudge(cards):
    # (linking to the pack of 8, chosen on the product's page)
    return NUDGE.format(f"{cards[1].product.get_absolute_url()}?variant={cards[1].id}")


def test_basket_page_offer_row(nudge_client, cards):
    nudge_client.basket.add(cards[1])
    content = nudge_client.get(reverse("shop:basket")).content.decode()
    assert '<div class="basket-line basket-line--offer">' in content
    assert '<i class="fa-solid fa-tag" aria-hidden="true"></i> Offer: Calendar' in content


def test_basket_page_nudge(nudge_client, cards):
    content = html.unescape(nudge_client.get(reverse("shop:basket")).content.decode())
    assert nudge(cards) in content


def test_nudge_two_missing_items(client, shop_url, calendar, cards):
    offer = make_offer("Calendar + 2 cards", 20, [(calendar.product, 2), (cards[0].product, cards[0], 2)])
    session = client.session
    session["BASKET_ID"] = basket_with(cards[0]).id
    session.save()
    content = html.unescape(client.get(reverse("shop:basket")).content.decode())
    assert (
        # (items limited to a variant first)
        f'Add 1 x <a href="{cards[0].product.get_absolute_url()}?variant={cards[0].id}">Christmas cards - Single</a> and '
        f'2 x <a href="{calendar.product.get_absolute_url()}">Calendar</a>'
        f"\n            to get {offer.name}"
    ) in content


def test_basket_page_no_basket(client, shop_url):
    assert client.get(reverse("shop:basket")).context["offer_nudges"] == []


def test_htmx_updates_include_nudges(nudge_client, calendar, cards):
    item = nudge_client.basket.items.get()
    resp = nudge_client.post(
        reverse("shop:update_quantity", args=(item.ref,)),
        {"variant_id": item.product_id, "quantity": 1},
    )
    assert nudge(cards) in html.unescape(resp.content.decode())
    resp = nudge_client.post(reverse("shop:update_shipping_method"), {"shipping-method": "deliver"})
    assert nudge(cards) in html.unescape(resp.content.decode())
    resp = nudge_client.post(reverse("shop:apply_discount_code"), {"code": "NONE"}, HTTP_HX_REQUEST="true")
    assert nudge(cards) in html.unescape(resp.content.decode())


def test_htmx_delete_includes_nudges(nudge_client, tshirts, cards):
    nudge_client.basket.add(tshirts[0])
    item = nudge_client.basket.items.get(product_id=tshirts[0].id)
    resp = nudge_client.post(
        reverse("shop:delete_basket_item", args=(item.ref,)), {"variant_id": tshirts[0].id}
    )
    assert nudge(cards) in html.unescape(resp.content.decode())


def test_checkout_no_nudges(nudge_client, cards):
    content = html.unescape(nudge_client.get(reverse("shop:checkout")).content.decode())
    assert "to get Calendar" not in content
