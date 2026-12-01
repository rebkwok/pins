"""
Draws (e.g. 50/50s): a product whose variants are its numbers, each with a stock
of 1, with its own admin (Shop admin > Draws), left out of the shop stock lists,
sales, offers and discount codes.
"""
import json
from datetime import timedelta
from decimal import Decimal

import pytest
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from model_bakery import baker
from salesman.core.utils import get_salesman_model
from wagtail.images.tests.utils import get_test_image_file
from wagtail.images.models import Image

from ..models import (
    DISCOUNT_CODE_DRAWS_ONLY,
    DRAWS_CATEGORY_SLUG,
    Category,
    DiscountCode,
    Draw,
    OfferPart,
    Product,
    ProductVariant,
    Sale,
    SaleCategory,
    SaleProduct,
)
from ..status import OrderStatus
from .factories import PRODUCT_FORM_DEFAULTS
from .test_offers import basket_with

pytestmark = pytest.mark.django_db

Order = get_salesman_model("Order")


@pytest.fixture
def draw():
    draw = Draw.objects.create(name="Christmas 50/50", price=Decimal(2))
    draw.add_numbers(1, 100)
    return draw


@pytest.fixture
def mug():
    product = baker.make(Product, name="Mug", price=10, category=baker.make(Category, title="Mugs"))
    return baker.make(ProductVariant, product=product, stock=5)


@pytest.fixture
def admin_client(client):
    client.force_login(baker.make("auth.User", is_superuser=True, is_staff=True))
    return client


def numbers(draw):
    return list(draw.variants.values_list("draw_number", flat=True))


# The model


def test_new_draw(draw):
    assert draw.kind == Product.DRAW
    assert Product.objects.get(pk=draw.pk).is_draw
    # in the Draws category, and not shipped
    assert draw.category.slug == DRAWS_CATEGORY_SLUG
    assert draw.category.title == "Draws"
    assert not draw.requires_shipping
    assert draw.shipping_rate is None
    assert draw.dispatcher is None
    assert not draw.shares_stock
    assert not draw.unlimited_stock
    # each number a variant, with a stock of 1, in order
    assert numbers(draw) == list(range(1, 101))
    number = draw.variants.get(draw_number=42)
    assert (number.variant_name, number.stock, number.live, number.sort_order) == ("Number 42", 1, True, 42)
    assert str(number) == "Christmas 50/50 - Number 42"
    assert number.base_price == 2


def test_draws_only_in_draw_manager(draw, mug):
    assert list(Draw.objects.all()) == [draw]
    assert set(Product.objects.all()) == {draw, mug.product}


def test_draws_category_title_taken():
    # (a category the shop made may be called "Draws")
    baker.make(Category, title="Draws", slug="our-draws")
    draw = Draw.objects.create(name="50/50", price=2)
    assert (draw.category.title, draw.category.slug) == ("50/50 draws", DRAWS_CATEGORY_SLUG)
    # the same category for later draws
    assert Draw.objects.create(name="Another", price=2).category == draw.category


def test_add_numbers(draw):
    # only the numbers it doesn't have
    assert draw.add_numbers(90, 120) == 20
    assert numbers(draw) == list(range(1, 121))
    assert draw.number_range() == (1, 120)


def test_draw_settings_kept(draw, mug):
    # (draws aren't shipped, whatever's set)
    draw.requires_shipping = True
    draw.shares_stock = True
    draw.save()
    draw.refresh_from_db()
    assert not draw.requires_shipping
    assert not draw.shares_stock
    assert draw.category.slug == DRAWS_CATEGORY_SLUG


def test_category_slug_reserved():
    with pytest.raises(ValidationError, match="web address for its draws"):
        Category(title="Raffles", slug=DRAWS_CATEGORY_SLUG).full_clean()


def test_products_not_in_draws_category(draw, mug):
    mug.product.category = draw.category
    with pytest.raises(ValidationError, match="Only draws go in the Draws category"):
        mug.product.full_clean()


def test_no_sale_prices(draw, freezer):
    sale = Sale.objects.create(
        name="Sale", start_date=timezone.now() - timedelta(days=1), end_date=timezone.now() + timedelta(days=1)
    )
    SaleCategory.objects.create(sale=sale, category=draw.category, discount=50)
    SaleProduct.objects.create(sale=sale, product=draw, discount=50)
    number = draw.variants.first()
    assert number.get_discounted_price() is None
    assert number.current_price == 2


def test_not_in_offers(draw, mug):
    with pytest.raises(ValidationError, match="Draws can't be in offers"):
        OfferPart(product=draw, quantity=1).clean()


# Discount codes: not for draw numbers


@pytest.fixture
def code():
    return DiscountCode.objects.create(code="pins5off", amount=Decimal("5.00"))


def with_code(basket, code):
    basket.set_discount_code(code)
    basket.update(request=None)
    return basket


def test_discount_code_only_draws(draw, code):
    basket = with_code(basket_with(*draw.variants.all()[:3]), code)
    assert basket.discount_problem == DISCOUNT_CODE_DRAWS_ONLY
    assert basket.total == 6


def test_discount_code_not_for_draw_numbers(draw, mug, code):
    # £10 mug + £4 of numbers: £5 off the mug
    basket = with_code(basket_with(mug, *draw.variants.all()[:2]), code)
    assert basket.discount_problem is None
    assert basket.total == 9
    # only the mug's £10 off, however much the code's for
    code.amount = 50
    code.save()
    basket = with_code(basket_with(mug, *draw.variants.all()[2:4]), code)
    assert basket.total == 4
    assert basket.discount_unused == 40


# Draws admin


def draw_form_data(**fields):
    return {
        **PRODUCT_FORM_DEFAULTS,
        "name": "Christmas 50/50",
        "description": json.dumps({"blocks": [], "entityMap": {}}),
        "price": "2.00",
        "live": "on",
        "numbers_from": "1",
        "numbers_to": "100",
        "sales_close": "",
        **fields,
    }


def messages_for(resp):
    return [str(message) for message in get_messages(resp.wsgi_request)]


def test_admin_add_form(admin_client):
    resp = admin_client.get(reverse("wagtailsnippets_shop_draw:add"))
    assert resp.status_code == 200
    form = resp.context["form"]
    assert (form.initial["numbers_from"], form.initial["numbers_to"], form.initial["price"]) == (1, 100, 2)
    # only what a draw needs
    for field in ["category", "requires_shipping", "dispatcher", "stock", "shares_stock"]:
        assert field not in form.fields
    content = resp.content.decode()
    assert "Price per number" in content
    assert "variants-TOTAL_FORMS" not in content


def test_admin_create(admin_client):
    image = Image.objects.create(title="Draw", file=get_test_image_file())
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_draw:add"),
        draw_form_data(
            **{
                "product_images-TOTAL_FORMS": "1",
                "product_images-0-image": str(image.pk),
                "product_images-0-alt_text": "Tickets",
                "product_images-0-ORDER": "1",
                "product_images-0-DELETE": "",
                "product_images-0-id": "",
            }
        ),
        follow=True,
    )
    draw = Draw.objects.get()
    assert numbers(draw) == list(range(1, 101))
    assert draw.price == 2
    assert [im.image for im in draw.images] == [image]
    assert "100 numbers added to the draw." in messages_for(resp)


def test_admin_add_numbers(admin_client, draw):
    url = reverse("wagtailsnippets_shop_draw:edit", args=(draw.pk,))
    form = admin_client.get(url).context["form"]
    assert (form.initial["numbers_from"], form.initial["numbers_to"]) == (1, 100)
    resp = admin_client.post(url, draw_form_data(numbers_to="150"), follow=True)
    assert numbers(draw) == list(range(1, 151))
    assert "50 numbers added to the draw." in messages_for(resp)


@pytest.mark.parametrize(
    "first,last,field,error",
    [
        ("5", "4", "numbers_to", "The last number can't be less than the first."),
        ("1", "1001", "numbers_to", "A draw can have at most 1000 numbers."),
        # numbers can't be removed
        ("1", "99", "numbers_to", "The draw already has numbers 1 to 100"),
        ("2", "100", "numbers_from", "The draw already has numbers 1 to 100"),
        ("1", "", "numbers_to", "This field is required."),
    ],
)
def test_admin_numbers_errors(admin_client, draw, first, last, field, error):
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_draw:edit", args=(draw.pk,)),
        draw_form_data(numbers_from=first, numbers_to=last),
    )
    assert resp.status_code == 200
    assert error in resp.context["form"].errors[field][0]
    assert numbers(draw) == list(range(1, 101))


def paid_numbers(draw, numbers, status=OrderStatus.PROCESSING):
    order = baker.make(Order, status=status)
    for number in numbers:
        variant = draw.variants.get(draw_number=number)
        variant.stock = 0
        variant.save()
        baker.make(
            "shop.OrderItem",
            order=order,
            product=variant,
            unit_price=2,
            subtotal=2,
            total=2,
            quantity=1,
        )
    return order


def test_admin_list(admin_client, draw, freezer):
    paid_numbers(draw, [1, 2, 3])
    # not: unpaid or refunded orders
    paid_numbers(draw, [4], status=OrderStatus.HOLD)
    paid_numbers(draw, [5], status=OrderStatus.REFUNDED)
    older = Draw.objects.create(name="Summer 50/50", price=2, live=False)
    closed = Draw.objects.create(name="Spring 50/50", price=2, sales_close=timezone.now())
    later = Draw.objects.create(
        name="Easter 50/50", price=2, sales_close=timezone.now() + timedelta(days=1)
    )
    resp = admin_client.get(reverse("wagtailsnippets_shop_draw:list"))
    assert resp.status_code == 200
    # newest first
    assert list(resp.context["object_list"]) == [later, closed, older, draw]
    content = resp.content.decode()
    assert "3 sold, 95 left (of 100)" in content
    assert "£6.00" in content
    assert draw.status_display() == "On sale"
    assert older.status_display() == "Not live"
    assert closed.status_display() == "Closed"
    assert later.status_display() == "On sale"

    def listed(when):
        resp = admin_client.get(reverse("wagtailsnippets_shop_draw:list"), {"when": when})
        return list(resp.context["object_list"])

    assert listed("current") == [later, draw]
    assert listed("past") == [closed, older]


# Left out of the shop stock admin


def test_not_in_products_list(admin_client, draw, mug):
    resp = admin_client.get(reverse("wagtailsnippets_shop_product:list"))
    assert list(resp.context["object_list"]) == [mug.product]
    # (or its category filter)
    categories = resp.context["filters"].filters["category"].queryset
    assert draw.category not in categories
    assert mug.product.category in categories


def test_not_in_products_search(admin_client, draw, mug):
    resp = admin_client.get(reverse("wagtailsnippets_shop_product:list"), {"q": "50/50"})
    assert list(resp.context["object_list"]) == []


def test_not_in_variants_list(admin_client, draw, mug):
    resp = admin_client.get(reverse("wagtailsnippets_shop_productvariant:list"))
    assert list(resp.context["object_list"]) == [mug]
    assert list(resp.context["filters"].filters["product"].queryset) == [mug.product]


def test_not_in_categories(admin_client, draw, mug):
    resp = admin_client.get(reverse("wagtailsnippets_shop_category:list"))
    assert list(resp.context["object_list"]) == [mug.product.category]
    resp = admin_client.get(reverse("wagtailsnippetchoosers_shop_category:choose"))
    assert draw.category.title not in resp.content.decode()


def test_not_in_choosers(admin_client, draw, mug):
    content = admin_client.get(reverse("wagtailsnippetchoosers_shop_product:choose")).content.decode()
    assert "Mug" in content
    assert "Christmas 50/50" not in content
    content = admin_client.get(reverse("wagtailsnippetchoosers_shop_productvariant:choose")).content.decode()
    assert "Mug" in content
    assert "Number 42" not in content


def test_product_edit_redirects_to_draw(admin_client, draw):
    draw_url = reverse("wagtailsnippets_shop_draw:edit", args=(draw.pk,))
    resp = admin_client.get(reverse("wagtailsnippets_shop_product:edit", args=(draw.pk,)))
    assert resp.status_code == 302
    assert resp.url == draw_url
    number = draw.variants.first()
    resp = admin_client.get(reverse("wagtailsnippets_shop_productvariant:edit", args=(number.pk,)))
    assert resp.url == draw_url


def test_draw_with_orders_not_deleted(admin_client, draw):
    paid_numbers(draw, [7])
    resp = admin_client.post(reverse("wagtailsnippets_shop_draw:delete", args=(draw.pk,)))
    assert resp.status_code == 302
    assert Draw.objects.filter(pk=draw.pk).exists()
