import logging
import math
import random

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import BadRequest
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django.views.generic import DetailView
import stripe
from salesman.checkout.payment import PaymentError, payment_methods_pool
from salesman.checkout.serializers import CheckoutSerializer
from salesman.conf import app_settings as salesman_settings
from salesman.core.utils import get_salesman_model

from .forms import CONTACT_URL, UK_ONLY_NOTE, CheckoutForm
from .basket_serializers import BasketSerializer
from .models import (
    DISCOUNT_CODE_IN_USE,
    DISCOUNT_CODE_INVALID,
    DISCOUNT_CODE_USED,
    SHIPPING_COLLECT,
    SHIPPING_DELIVER,
    SHIPPING_METHOD_BASKET_LABELS,
    SHIPPING_METHOD_CHOICES,
    SHIPPING_METHOD_NOTES,
    SHIPPING_METHODS,
    SHIPPING_NONE,
    DiscountCode,
    Draw,
    Offer,
    OrderItem,
    Product,
    ProductVariant,
    ShopFAQ,
    basket_variants,
)
from .payment import PAYMENT_METHOD_DESCRIPTIONS, PayByStripe


logger = logging.getLogger(__name__)

Basket = get_salesman_model("Basket")
BasketItem = get_salesman_model("BasketItem")
Order = get_salesman_model("Order")


# HELPER FUNCTIONS


def _get_int(data, key, default=None, min_value=None):
    """
    Get an integer from request data (GET or POST). Raises BadRequest (400) if
    it's missing (with no default), not an integer, or less than min_value.
    """
    value = data.get(key, default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise BadRequest(f"Invalid {key}")
    if min_value is not None and value < min_value:
        raise BadRequest(f"Invalid {key}")
    return value


def get_or_create_basket(request):
    """The request's basket, created if it doesn't exist yet"""
    basket, _ = Basket.objects.get_or_create_from_request(request)
    return basket


def serialize_basket(request, basket):
    """
    Serialized basket data (a dict, with items as a list of dicts) for templates
    and htmx responses. Serializing updates the basket instance (calculating
    totals and extra rows, and resetting its timeout).
    """
    serializer = BasketSerializer(
        basket, context={"request": request, "basket": basket}
    )
    data = dict(serializer.data)
    # serializer.data updates the basket instance in place (see docstring), so this
    # is the timeout after it's been reset; it must come after serializer.data
    data["timeout"] = basket.timeout
    return data


def get_existing_basket(request):
    return Basket.get_existing(request)


ITEM_UNAVAILABLE_MESSAGE = "Sorry, that item is no longer available."


def _is_available(variant):
    """Can this variant be added to the basket from the shop page?"""
    return variant is not None and variant.live and variant.product.live


def _item_unavailable_html(request, product_id):
    """
    Out-of-band htmx updates for a product card on the shop page when the selected
    variant is no longer available (e.g. it was made not live after the page was
    loaded): show a message below the product, and update the variant options,
    hiding the quantity and add to basket controls if none are available.
    """
    html = (
        f"<div id='added_{product_id}' class='alert-danger mt-2' hx-swap-oob='true'>"
        f"{ITEM_UNAVAILABLE_MESSAGE}</div>"
    )
    product = Product.objects.filter(id=product_id, live=True).first()
    if product is not None and not product.out_of_stock():
        variant_html = render_to_string(
            "shop/includes/select_variant_field.html", {"product": product}, request
        )
        html += (
            f"<div id='id_select_variant_wrapper_{product_id}' hx-swap-oob='true'>"
            f"{variant_html}</div>"
        )
    else:
        html += (
            f"<div id='id_select_variant_wrapper_{product_id}' hx-swap-oob='true'></div>"
            f"<div id='change_quantity_wrapper_{product_id}' hx-swap-oob='true'></div>"
        )
    return html


def _quantity_unavailable_response(request, product_id):
    """Response to the shop page +/- buttons when the item is no longer available"""
    quantity_html = render_to_string(
        "shop/includes/quantity_field.html",
        {"form_id": product_id, "value": 1},
        request,
    )
    return HttpResponse(quantity_html + _item_unavailable_html(request, product_id))


def _payment_in_progress(request):
    basket = get_existing_basket(request)
    return basket is not None and basket.payment_in_progress


PAYMENT_IN_PROGRESS_MESSAGE = (
    "Your basket can't be changed while a payment is in progress."
)


def get_existing_basket_quantity(request):
    basket = get_existing_basket(request)
    return basket.quantity if basket is not None else 0


def get_basket_item_data(basket_data, ref):
    """
    The serialized item with this ref from serialized basket data, or {}
    """
    return next(
        (item_data for item_data in basket_data["items"] if item_data["ref"] == ref),
        {},
    )


def get_basket_context(basket_data):
    """
    Template context for serialized basket data (or serialized order data).
    Groups the items by product (keyed by product identifier), adding the product
    name, category, variant name and a thumbnail image to each item. Note this modifies basket_data.
    """
    basket_quantity = sum(
        int(item_data["quantity"]) for item_data in basket_data.get("items", [])
    )
    items_by_product = {}
    for item_data in basket_data.get("items", []):
        variant = ProductVariant.objects.get(id=item_data["product_id"])
        product = variant.product
        item_data["product_type"] = product.name
        item_data["category"] = product.category.title
        item_data["variant_name"] = variant.variant_full_name()
        # A draw's number: no quantity to change; it can't be bought once its
        # draw is closed
        item_data["is_draw"] = product.is_draw
        item_data["draw_closed"] = product.is_draw and not Draw.from_product(product).is_on_sale()
        item_data["draw_number"] = variant.draw_number
        # the most it can be changed to (its stock was taken when added); None
        # if there's no stock limit
        available = variant.available
        item_data["max_quantity"] = (
            available + int(item_data["quantity"]) if available is not None else None
        )
        # a thumbnail: the variant's image, or the product's first
        item_data["image"] = variant.image or next(
            (carousel_image.image for carousel_image in product.images), None
        )
        items_by_product.setdefault(product.identifier, []).append(item_data)
    # A draw's numbers in number order (other products' variants in the order
    # they were added)
    for product_items in items_by_product.values():
        if product_items[0]["is_draw"]:
            product_items.sort(key=lambda item_data: item_data["draw_number"])
    basket_data["items"] = items_by_product
    return {"basket": basket_data, "basket_quantity": basket_quantity}


def _can_increase_quantity(request, variant, value, in_basket=False):
    # value is the amount we want to change TO (may actually be a decrease if we're in the basket)
    if in_basket:
        # increasing a value from the basket; current basket quantity
        # is already incorporated into stock numbers
        # we need to check the actual basket quantity because user may have increase/decreased
        # value in the form field without actually updating
        basket = get_existing_basket(request)
        item = (
            basket.find(BasketItem.get_product_ref(variant))
            if basket is not None
            else None
        )
        current_quantity = item.quantity if item is not None else 0
        logger.debug(
            "%s: %s in basket, %s available, new quantity %s",
            variant, current_quantity, variant.available, value,
        )
        return variant.has_stock_for(value, in_basket=current_quantity)
    else:
        logger.debug("%s: %s available, new quantity %s", variant, variant.available, value)
        return variant.has_stock_for(value)


# VIEWS


class ProductDetailView(DetailView):
    # (by its slug, e.g. /shop/product/pins-hoodie/)
    queryset = Product.objects.filter(live=True)
    template_name = "shop/shop_product_page.html"
    context_object_name = "product"

    def get_template_names(self):
        if self.object.is_draw:
            return ["shop/draw_page.html"]
        return super().get_template_names()

    def get_context_data(self, **kwargs):
        context_data = super().get_context_data(**kwargs)
        context_data["detail_page"] = True
        if self.object.is_draw:
            # (a range of numbers, e.g. ?range=1 for 101-200, after changing
            # the basket without JavaScript)
            range_index = _get_int(self.request.GET, "range", default=0, min_value=0)
            context_data.update(
                draw_context(self.request, Draw.from_product(self.object), range_index)
            )
            return context_data
        context_data["offers"] = Offer.offers_for(self.object, basket_variants(self.request))
        # A variant to start with (e.g. from an offer's link, ?variant=<id>): chosen
        # in the options (if it has stock), with its image shown first
        variant = self._requested_variant()
        if variant is not None:
            context_data["selected_variant_id"] = _selectable_id(variant)
            context_data["carousel_image_id"] = variant.image_id
        return context_data

    def _requested_variant(self):
        variant_id = self.request.GET.get("variant", "")
        if not variant_id.isdigit():
            return None
        return self.object.live_variants.filter(pk=variant_id).first()


# Draws: the shop's number grid (see Draw.grid). Each change (tapping a number,
# a lucky dip, another range of numbers, showing taken numbers or not) posts the
# grid's form, and the grid's parts are replaced (htmx), with a message in its
# status line.

DRAW_HINT = "Tap a number to add it to your basket, tap again to remove it."
DRAW_CLOSED_MESSAGE = "Sorry, sales for this draw have closed."
DRAW_NONE_LEFT_MESSAGE = "Sorry, there are no numbers left."


def _basket_variant_ids(request):
    """The variants in the visitor's basket (from the database, as it may have changed)"""
    basket = get_existing_basket(request)
    if basket is None:
        return set()
    return set(basket.items.values_list("product_id", flat=True))


def draw_context(request, draw, range_index=0, show_taken=True, message=None, kind="hint"):
    """
    The draw's grid for this visitor, with a message for its status line (kind:
    "hint", "success" or "problem")
    """
    grid = draw.grid(_basket_variant_ids(request), range_index, show_taken)
    yours = [str(number) for number in grid.yours]
    return {
        "draw": draw,
        "grid": grid,
        # e.g. "7, 23 and 42"
        "yours_text": " and ".join([", ".join(yours[:-1]), yours[-1]]) if len(yours) > 1 else "".join(yours),
        "yours_total": draw.price * len(grid.yours),
        "numbers_left": draw.numbers_left(),
        "numbers_total": draw.variants.filter(live=True).count(),
        "message": message or DRAW_HINT,
        "message_kind": kind if message else "hint",
    }


def _add_draw_number(request, draw, variant_id):
    """
    Add the number (variant) to the visitor's basket: (message, kind, the
    variant if it was added); kind "taken" if someone else has it
    """
    number = draw.variants.filter(pk=variant_id).values_list("draw_number", flat=True).first()
    if number is None:
        return ITEM_UNAVAILABLE_MESSAGE, "problem", None
    with transaction.atomic():
        # Locked until it's in the basket, so two baskets can't both take it
        variant = (
            ProductVariant.objects.select_related("product")
            .select_for_update()
            .filter(pk=variant_id, live=True)
            .first()
        )
        if variant is None or variant.stock <= 0:
            return f"Sorry, number {number} has just been taken by someone else.", "taken", None
        basket = get_existing_basket(request)
        problem = basket_limit_problem(basket, variant, 1)
        if problem:
            log_basket_limit(request, basket, variant, 1, problem)
            return basket_limit_html(problem), "problem", None
        basket = get_or_create_basket(request)
        basket.add(variant, quantity=1)
        # (totals, and the basket's timeout)
        basket.update(request)
    return f"Number {number} added to your basket.", "success", variant


def _toggle_draw_number(request, draw, variant_id):
    """Remove the number from the visitor's basket if it's there, else add it"""
    basket = get_existing_basket(request)
    variant = draw.variants.filter(pk=variant_id).first()
    item = basket.find(BasketItem.get_product_ref(variant)) if basket and variant else None
    if item is not None:
        basket.remove(item.ref)
        basket.update(request)
        return f"Number {variant.draw_number} removed from your basket.", "success", None
    if not draw.is_on_sale():
        return DRAW_CLOSED_MESSAGE, "problem", None
    return _add_draw_number(request, draw, variant_id)


def _lucky_dip(request, draw):
    """Add a random number that's left"""
    if not draw.is_on_sale():
        return DRAW_CLOSED_MESSAGE, "problem", None
    left = list(draw.variants.filter(live=True, stock__gt=0).values_list("id", flat=True))
    random.shuffle(left)
    # (another basket may take a number meanwhile: try another)
    for variant_id in left[:10]:
        message, kind, variant = _add_draw_number(request, draw, variant_id)
        if variant is not None:
            return f"Lucky Dip: number {variant.draw_number} added to your basket.", kind, variant
        if kind != "taken":
            return message, kind, None
    return DRAW_NONE_LEFT_MESSAGE, "problem", None


def closed_draws_in(basket):
    """The names of draws whose numbers are in the basket, but whose sales have closed"""
    names = []
    for item in basket.get_items():
        product = item.product.product if item.product is not None else None
        if (
            product is not None
            and product.is_draw
            and not Draw.from_product(product).is_on_sale()
            and product.name not in names
        ):
            names.append(product.name)
    return names


@require_POST
def draw_numbers(request, draw_id):
    draw = get_object_or_404(Draw, pk=draw_id, live=True)
    range_index = _get_int(request.POST, "range", default=0, min_value=0)
    show_taken = "show_taken" in request.POST
    message, kind = None, "hint"
    changes_basket = "number" in request.POST or "lucky_dip" in request.POST
    if changes_basket and _payment_in_progress(request):
        message, kind = PAYMENT_IN_PROGRESS_MESSAGE, "problem"
    elif "number" in request.POST:
        message, kind, _ = _toggle_draw_number(
            request, draw, _get_int(request.POST, "number", min_value=1)
        )
    elif "lucky_dip" in request.POST:
        message, kind, variant = _lucky_dip(request, draw)
        if variant is not None:
            # (showing the number)
            range_index = draw.range_of(variant)
    elif "show_range" in request.POST:
        range_index = _get_int(request.POST, "show_range", min_value=0)
    if kind == "taken":
        kind = "problem"

    if not request.headers.get("HX-Request"):
        # (without JavaScript: back to the draw's page, with the message)
        if message:
            level = messages.SUCCESS if kind == "success" else messages.ERROR
            messages.add_message(request, level, message)
        return redirect(f"{draw.get_absolute_url()}?range={range_index}")
    context = draw_context(request, draw, range_index, show_taken, message, kind)
    html = render_to_string("shop/includes/draw_grid.html", {**context, "oob": True}, request)
    html += render_to_string("shop/includes/draw_details.html", {**context, "oob": True}, request)
    html += (
        "<div id='basket-icon' class='navigation__basket' hx-swap-oob='true'>"
        f"{_basket_icon_html(request, get_existing_basket_quantity(request))}</div>"
    )
    return HttpResponse(html)


@require_GET
def decrease_quantity(request, form_id):
    # form_id: the id the form's elements are named with (e.g. the quantity
    # field to replace): the product's id on the shop and product pages, the
    # variant's id in the basket
    variant_id = _get_int(request.GET, "variant_id")
    value = _get_int(request.GET, "quantity", default=1, min_value=1)
    in_basket = request.GET.get("ref") == "basket"
    # Items that are already in the basket can still be changed if they're no
    # longer live, but they can't be added from the shop page
    if not in_basket and not _is_available(
        ProductVariant.objects.filter(id=variant_id).first()
    ):
        # (on the shop and product pages, the form is the product's)
        return _quantity_unavailable_response(request, form_id)
    if value > 1:
        value -= 1
    variant = ProductVariant.objects.filter(id=variant_id).first()
    return _change_quantity(
        request,
        form_id,
        value,
        max_value=_max_quantity(request, variant, in_basket),
        in_basket=in_basket,
    )


@require_GET
def increase_quantity(request, form_id):
    # form_id: the id the form's elements are named with (see decrease_quantity)
    variant_id = _get_int(request.GET, "variant_id")
    variant = ProductVariant.objects.filter(id=variant_id).first()
    # value represents the CURRENT value of the quantity field (pre-increase)
    value = _get_int(request.GET, "quantity", default=1, min_value=1)
    in_basket = request.GET.get("ref") == "basket"
    # Items that are already in the basket can still be changed if they're no
    # longer live, but they can't be added from the shop page
    if not in_basket and not _is_available(variant):
        # (on the shop and product pages, the form is the product's)
        return _quantity_unavailable_response(request, form_id)
    if variant is None:
        raise Http404
    # We click on this button to increase the quantity from its current value
    # check that we can increase to this value plus 1
    can_increase = _can_increase_quantity(request, variant, value + 1, in_basket)
    max_value = _max_quantity(request, variant, in_basket)
    message = None
    if can_increase and max_value is not None and value + 1 > max_value:
        # In stock, but over the basket's limits
        basket = get_existing_basket(request)
        in_item = 0 if in_basket else _basket_quantities(basket, variant)[0]
        message = basket_limit_html(basket_limit_problem(basket, variant, in_item + value + 1))
        can_increase = False
    if can_increase:
        value += 1
    return _change_quantity(
        request,
        form_id,
        value,
        can_increase=can_increase,
        max_value=max_value,
        in_basket=in_basket,
        variant=variant,
        message=message,
    )


def _selectable_id(variant):
    """
    The variant's id, to keep it selected in the variant options; None if none
    are left (its option is disabled, so the first available one is selected)
    """
    available = variant.available
    return variant.id if available is None or available > 0 else None


def _variant_options_oob_html(request, variant):
    """
    The product's variant options with up-to-date stock (e.g. "Only 1 left"),
    keeping this variant selected, to replace them on the shop and product
    pages; if the product is now out of stock, its quantity and add to basket
    buttons are removed.
    """
    product = variant.product
    variant_html = render_to_string(
        "shop/includes/select_variant_field.html",
        {"product": product, "selected_variant_id": _selectable_id(variant)},
        request,
    )
    html = (
        f"<div id='id_select_variant_wrapper_{product.id}' hx-swap-oob='true'>"
        f"{variant_html}</div>"
    )
    if product.out_of_stock():
        html += f"<div id='change_quantity_wrapper_{product.id}' hx-swap-oob='true'></div>"
    return html


def client_ip(request):
    """
    The visitor's address, for logs: nginx's X-Real-IP (which nginx sets, so a
    visitor can't fake it), or REMOTE_ADDR
    """
    return request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR", "")


def _basket_quantities(basket, variant):
    """
    (how many of the variant are in the basket, how many items in all that
    hold stock: not those of products with no stock limit)
    """
    if basket is None:
        return 0, 0
    # (from the database, not basket.get_items(), which keeps the items for the
    # rest of the request: e.g. the basket's total after an update would use
    # the item's old quantity)
    items = list(basket.items.all().prefetch_related("product"))
    ref = BasketItem.get_product_ref(variant)
    in_item = next((item.quantity for item in items if item.ref == ref), 0)
    held = sum(
        item.quantity
        for item in items
        if item.product is not None and not item.product.product.unlimited_stock
    )
    return in_item, held


def basket_limit_problem(basket, variant, new_quantity):
    """
    Why the basket can't have new_quantity of the variant, as it's over the
    basket's limits (SHOP_MAX_ITEM_QUANTITY of each item, SHOP_MAX_BASKET_ITEMS
    in all, so one basket can't hold a lot of the shop's stock), or None.
    Products with no stock limit (e.g. raffle tickets) hold no stock, so
    aren't limited (or counted).
    """
    if variant.product.unlimited_stock:
        return None
    max_item, max_basket = settings.SHOP_MAX_ITEM_QUANTITY, settings.SHOP_MAX_BASKET_ITEMS
    if new_quantity > max_item:
        return f"Sorry, you can only have {max_item} of each item in your basket."
    in_item, in_basket = _basket_quantities(basket, variant)
    if in_basket - in_item + new_quantity > max_basket:
        return f"Sorry, your basket can only hold {max_basket} items."
    return None


def basket_limit_html(problem):
    """The basket limit problem for the customer, saying how to order more"""
    return format_html(
        '{} Please <a href="{}">contact us</a> if you\'d like to order more.',
        problem,
        CONTACT_URL,
    )


def log_basket_limit(request, basket, variant, new_quantity, problem):
    """Log a basket that reached its limits (e.g. a bot taking stock)"""
    logger.warning(
        "Basket limit reached: %s x %s for basket %s (%s items), from %s: %s",
        new_quantity,
        variant,
        basket.id if basket is not None else None,
        basket.quantity if basket is not None else 0,
        client_ip(request),
        problem,
    )


def _max_quantity(request, variant, in_basket):
    """
    The most of the variant that can be chosen: what's available (plus, in the
    basket, what's already in it, where its stock has been taken), within the
    basket's limits (see basket_limit_problem); None if there's no limit (or
    no variant). (Used to disable the + button, see quantity_buttons.js.)
    """
    if variant is None or variant.product.unlimited_stock:
        return None
    in_item, in_basket_total = _basket_quantities(get_existing_basket(request), variant)
    max_item, max_basket = settings.SHOP_MAX_ITEM_QUANTITY, settings.SHOP_MAX_BASKET_ITEMS
    if in_basket:
        limit = min(max_item, max_basket - (in_basket_total - in_item))
        stock = None if variant.available is None else variant.available + in_item
    else:
        limit = min(max_item - in_item, max_basket - in_basket_total)
        stock = variant.available
    limit = max(limit, 0)
    return limit if stock is None else min(stock, limit)


def _change_quantity(
    request,
    form_id,
    new_value,
    can_increase=True,
    max_value=None,
    in_basket=False,
    variant=None,
    message=None,
):
    context = {"form_id": form_id, "value": new_value}
    if in_basket or not can_increase:
        # On the shop and product pages, the variant gives the max (which
        # changes with the variant chosen), unless it couldn't be increased: the
        # stock has changed since the page loaded
        context["max_value"] = max_value
    resp_str = render_to_string("shop/includes/quantity_field.html", context, request)
    resp_str += f"""
        <div id='added_{form_id}' hx-swap-oob='true'></div>
        <div id='updated_{form_id}' hx-swap-oob='true'></div>
    """
    if not can_increase:
        # Where the page shows messages: under the item in the basket, by the
        # product's form on the shop and product pages
        message_id = "updated" if in_basket else "added"
        if message is None:
            message = f"{'None' if not max_value else f'Only {max_value}'} available"
        resp_str += (
            f"<div id='{message_id}_{form_id}' class='alert-danger' hx-swap-oob='true'>"
            f"{message}</div>"
        )
        if not in_basket and variant is not None:
            resp_str += _variant_options_oob_html(request, variant)
        resp = HttpResponse(resp_str)
        return resp
    resp = HttpResponse(resp_str)
    # In the basket, this item's update forms post the new quantity: after the
    # swap, so the quantity field has its new value (an HX-Trigger event fires
    # before the swap, so they could post the old quantity)
    resp.headers["HX-Trigger-After-Swap"] = f"quantity-changed-{form_id}"
    return resp


@require_POST
def add_to_basket(request, product_id):
    # product_id: the product's id (its form's elements are named with it)
    variant_id = _get_int(request.POST, "variant_id")
    quantity = _get_int(request.POST, "quantity", min_value=1)
    if _payment_in_progress(request):
        resp_str = f"<div>{_basket_icon_html(request, get_existing_basket_quantity(request))}</div>"
        resp_str += (
            f"<div id='added_{product_id}' class='alert-danger mt-2' hx-swap-oob='true'>"
            f"{PAYMENT_IN_PROGRESS_MESSAGE} <a href='{reverse('shop:basket')}'>View basket</a></div>"
        )
        return HttpResponse(resp_str)

    with transaction.atomic():
        # Lock the variant and its product (whose stock it may share) until the
        # item has been added, so that concurrent requests can't both reserve
        # the last items in stock
        variant = (
            ProductVariant.objects.select_related("product")
            .select_for_update()
            .filter(id=variant_id, live=True, product__live=True)
            .first()
        )
        if variant is None:
            resp_str = f"<div>{_basket_icon_html(request, get_existing_basket_quantity(request))}</div>"
            return HttpResponse(resp_str + _item_unavailable_html(request, product_id))
        # The basket's limits
        basket = get_existing_basket(request)
        in_item = _basket_quantities(basket, variant)[0]
        problem = basket_limit_problem(basket, variant, in_item + quantity)
        if problem:
            log_basket_limit(request, basket, variant, in_item + quantity, problem)
            resp_str = f"<div>{_basket_icon_html(request, get_existing_basket_quantity(request))}</div>"
            resp_str += (
                f"<div id='added_{product_id}' class='alert-danger mt-2' hx-swap-oob='true'>"
                f"{basket_limit_html(problem)} <a href='{reverse('shop:basket')}'>View basket</a></div>"
            )
            return HttpResponse(resp_str)
        # add_to_basket is called from the shop page, not the basket page; we're
        # adding this entire quantity to the basket, but we're not incrementing
        # it, so just check we can add the current quantity
        can_increase = _can_increase_quantity(
            request, variant, quantity, in_basket=False
        )
        if can_increase:
            basket = get_or_create_basket(request)
            basket.add(variant, quantity=quantity)
            # Calculate totals and reset the basket timeout
            basket.update(request)

    if can_increase:
        # refresh the variant and product to ensure stock is up to date
        variant.refresh_from_db()
        variant.product.refresh_from_db()
        resp_str = f"<div>{_basket_icon_html(request, basket.quantity)}</div>"
        resp_str += f"""
            <div id='added_{product_id}' class='alert-success mt-2' hx-swap-oob='true'>
                Added! <a href='{reverse("shop:basket")}'>Go to basket</a>
            </div>
        """
        # update variant dropdown, including out of stock message, keeping
        # the variant selected (if there are any left)
        variant_html = render_to_string(
            "shop/includes/select_variant_field.html",
            {"product": variant.product, "selected_variant_id": _selectable_id(variant)},
            request,
        )
        resp_str += f"<div id='id_select_variant_wrapper_{ product_id }' hx-swap-oob='true'>{variant_html}</div>"

        if variant.product.out_of_stock():
            # hide quantity change and add-to-basket button
            resp_str += f"<div id='change_quantity_wrapper_{ product_id }' hx-swap-oob='true'></div>"
        else:
            # set quantity back to 1
            quantity_to_add_html = render_to_string(
                "shop/includes/quantity_field.html",
                {"form_id": product_id, "value": 1},
                request,
            )
            resp_str += f"""
                <div id='id_quantity_wrapper_{ product_id }' hx-swap-oob='true'>{quantity_to_add_html}</div>
            """
    else:
        logger.info(
            "Can't add %s x %s to basket: %s available", quantity, variant, variant.available
        )
        # e.g. taken by another basket since the page loaded: say how many are
        # available, with the stock and the quantity (its max) up to date
        available = max(variant.available, 0)
        resp_str = f"<div>{_basket_icon_html(request, get_existing_basket_quantity(request))}</div>"
        resp_str += (
            f"<div id='added_{product_id}' class='alert-danger mt-2' hx-swap-oob='true'>"
            f"{f'Only {available}' if available else 'None'} available</div>"
        )
        resp_str += _variant_options_oob_html(request, variant)
        if available:
            quantity_html = render_to_string(
                "shop/includes/quantity_field.html",
                {"form_id": product_id, "value": min(quantity, available), "max_value": available},
                request,
            )
            resp_str += (
                f"<span id='id_quantity_wrapper_{product_id}' hx-swap-oob='true'>"
                f"{quantity_html}</span>"
            )

    return HttpResponse(resp_str)


@require_POST
def update_quantity(request, ref):
    # Called from basket
    variant_id = _get_int(request.POST, "variant_id")
    new_quantity = _get_int(request.POST, "quantity", min_value=1)
    if _payment_in_progress(request):
        return _payment_in_progress_item_response(variant_id)
    basket, item = _find_basket_item(request, ref, variant_id)
    current_quantity = item.quantity

    if current_quantity == new_quantity:
        # nothing to do, and the page is left as it is: each of the item's
        # update inputs posts (see basket_item.html), so this may be the second
        # post of one change, which would otherwise clear "Basket updated"
        result_html = ""
    else:
        with transaction.atomic():
            # Lock the variant and its product (whose stock it may share) until
            # the item has been updated, so that concurrent requests can't both
            # reserve the last items in stock.
            variant = (
                ProductVariant.objects.select_related("product")
                .select_for_update()
                .get(id=item.product_id)
            )
            # Decreasing is always allowed; stock already excludes the current
            # basket quantity. Increasing is within the basket's limits.
            problem = None
            if new_quantity > current_quantity:
                problem = basket_limit_problem(basket, variant, new_quantity)
                if problem:
                    log_basket_limit(request, basket, variant, new_quantity, problem)
            can_update = not problem and (
                new_quantity < current_quantity
                or variant.has_stock_for(new_quantity, in_basket=current_quantity)
            )
            if can_update:
                item.quantity = new_quantity
                item.save(update_fields=["quantity", "date_updated"])

        if not can_update:
            # (and the quantity field back to the item's quantity, e.g. when
            # one was typed)
            quantity_html = render_to_string(
                "shop/includes/quantity_field.html",
                {
                    "form_id": variant_id,
                    "value": current_quantity,
                    "max_value": _max_quantity(request, variant, in_basket=True),
                },
                request,
            )
            result_html = (
                f"<div id='updated_{variant_id}' class='alert-danger' hx-swap-oob='true'>"
                f"{basket_limit_html(problem) if problem else 'Quantity requested is not available'}</div>"
                f"<span id='id_quantity_wrapper_{variant_id}' hx-swap-oob='true'>{quantity_html}</span>"
            )
        else:
            basket_data = serialize_basket(request, basket)
            basket_extra_html = _basket_extra_html(request, basket, basket_data)
            item_data = get_basket_item_data(basket_data, ref)
            subtotal = item_data.get("subtotal", 0)
            total = item_data.get("total", 0)
            result_html = f"""
                <span id='subtotal_{variant_id}' hx-swap-oob='true'>{subtotal}</span>
                <span id='total_{variant_id}' hx-swap-oob='true'>{total}</span>
                <span id='quantity_{variant_id}' hx-swap-oob='true'>{item.quantity}</span>
                <span id='total' hx-swap-oob='true'>{basket_data['total']}</span>
                <div id='updated_{variant_id}' class='alert-success' hx-swap-oob='true'>Basket updated</div>
                <div id='basket-extra' hx-swap-oob='true'>{basket_extra_html}</div>
            """ + _discount_oob_html(request, basket)
    return HttpResponse(result_html)


@require_POST
def delete_basket_item(request, ref):
    variant_id = _get_int(request.POST, "variant_id")
    if _payment_in_progress(request):
        return _payment_in_progress_item_response(variant_id)

    basket, _ = _find_basket_item(request, ref, variant_id)
    # The serialised basket identifies products (NOT variants) with their identifier
    variant = ProductVariant.objects.filter(id=variant_id).first()
    product_identifier = variant.product.identifier if variant else None
    basket.remove(ref)
    basket_data = serialize_basket(request, basket)

    # Does the basket still have any items (variants) for this product?
    any_product_items = any(
        other_item.product is not None
        and other_item.product.product.identifier == product_identifier
        for other_item in basket.get_items()
    )
    if product_identifier is not None and not any_product_items:
        # No items for this product, hide the entire product row
        resp_str = f"<div id='row-{product_identifier}' hx-swap-oob='true'></div>"
    else:
        # Some items for this product, just hide the single variant row
        resp_str = f"<div id='row-{variant_id}' hx-swap-oob='true'></div>"

    if basket.quantity == 0:
        # No items in the basket: reload the page, which shows the empty basket
        # (without the countdown and discount code)
        resp = HttpResponse()
        resp.headers["HX-Refresh"] = "true"
        return resp
    else:
        # Still items left, update the total, and the shipping options (e.g. if
        # nothing left needs shipping)
        resp_str += f"<span id='total' hx-swap-oob='true'>{basket_data['total']}</span>"
        resp_str += render_to_string(
            "shop/includes/basket_checkout_options.html",
            {**get_checkout_options_context(request, basket), "oob": True},
            request,
        )
        resp_str += _discount_oob_html(request, basket)

    basket_extra_html = _basket_extra_html(request, basket, basket_data)
    resp_str += f"<div id='basket-extra' hx-swap-oob='true'>{basket_extra_html}</div>"
    return HttpResponse(resp_str)


def _find_basket_item(request, ref, variant_id):
    """
    The request's basket and its item with this ref. Raises 404 if there isn't
    one, or if it isn't for the posted variant id (salesman's item.product_id),
    which is used to identify the elements to update in the response.
    """
    basket = get_existing_basket(request)
    item = basket.find(ref) if basket is not None else None
    if item is None or item.product_id != variant_id:
        raise Http404
    return basket, item


def _basket_icon_html(request, quantity):
    return render_to_string(
        "shop/includes/basket_icon.html", {"basket_quantity": quantity}, request
    )


def _payment_in_progress_item_response(variant_id):
    return HttpResponse(
        f"<div id='updated_{variant_id}' class='alert-danger' hx-swap-oob='true'>"
        f"{PAYMENT_IN_PROGRESS_MESSAGE}</div>"
    )


@require_GET
def basket_view(request):
    existing_basket = get_existing_basket(request)
    if existing_basket is not None and existing_basket.payment_in_progress:
        # The customer has come back to their basket during checkout; check
        # whether the payment has completed or expired
        order = PayByStripe.check_basket_payment(request, existing_basket)
        if order is not None:
            return HttpResponseRedirect(
                reverse("shop:new_order_status", args=(order.token,))
            )
        existing_basket.refresh_from_db()
        if existing_basket.payment_in_progress:
            return TemplateResponse(
                request,
                "shop/basket_payment_in_progress.html",
                {
                    "stripe_session_url": existing_basket.stripe_session_url,
                    "hide_basket": True,
                },
            )

    if (
        existing_basket is not None
        and existing_basket.shipping_method not in SHIPPING_METHODS
    ):
        # The basket page shows the basket's shipping method (delivery or
        # collection, kept e.g. when a discount code is applied or the customer
        # comes back from the checkout). "No shipping needed" (set at the
        # checkout) becomes delivery, which is selected (and the total includes
        # its cost) if something now needs shipping.
        existing_basket.shipping_method = SHIPPING_DELIVER
        existing_basket.save(update_fields=["shipping_method"])
    # Viewing the basket page doesn't create a basket
    basket_data = (
        serialize_basket(request, existing_basket)
        if existing_basket is not None
        else {"items": []}
    )
    return TemplateResponse(
        request,
        "shop/basket.html",
        {
            **get_basket_context(basket_data),
            **get_checkout_options_context(request, existing_basket),
            **get_discount_context(existing_basket),
            **get_offer_context(existing_basket),
            **get_countdown_context(existing_basket),
            "hide_basket": True,
        },
    )


def get_countdown_context(basket):
    """
    Context for the basket page's countdown (shop/includes/basket_countdown.html),
    if the basket has items (and a timeout)
    """
    if basket is None or basket.timeout is None or not basket.items.exists():
        return {"seconds_left": None}
    seconds_left = max(0, math.ceil((basket.timeout - timezone.now()).total_seconds()))
    return {
        "seconds_left": seconds_left,
        "time_left": f"{seconds_left // 60}m {seconds_left % 60}s",
        "countdown_url": reverse("shop:basket_timeout", args=(basket.id,)),
    }


def get_discount_context(basket):
    """
    Context for the basket's discount code (shop/includes/basket_discount.html).
    The basket must have been updated (e.g. serialized), which applies the code.
    """
    code = basket.extra.get(basket.DISCOUNT_CODE_KEY) if basket is not None else None
    if not code:
        return {"discount_code": None}
    return {
        "discount_code": code,
        "discount_problem": basket.discount_problem,
        "discount_covers_order": basket.total == 0,
        "discount_unused": basket.discount_unused,
    }


def _discount_problem_redirect(request, basket):
    """
    Back to the basket, as its discount code doesn't apply. A code that isn't
    valid (invalid, disabled, used, or being paid for in another basket) is
    removed, saying why; one that would leave too little to pay is kept, as it
    applies if the basket changes, and the basket shows why by the code (so
    there's no message).
    """
    problem = basket.discount_problem
    if problem in (DISCOUNT_CODE_INVALID, DISCOUNT_CODE_USED, DISCOUNT_CODE_IN_USE):
        code = basket.extra.get(basket.DISCOUNT_CODE_KEY)
        basket.set_discount_code(None)
        messages.error(request, f"Discount code {code} removed: {problem}")
    return HttpResponseRedirect(reverse("shop:basket"))


def get_offer_context(basket):
    """
    Context for the basket's offer nudges (what to add to get an offer, see
    shop.modifiers.offer_nudges). The basket must have been updated.
    """
    return {"offer_nudges": getattr(basket, "offer_nudges", [])}


def _basket_extra_html(request, basket, basket_data):
    """The basket's extra rows (shipping, offers, discounts) and offer nudges"""
    return render_to_string(
        "shop/includes/basket_extra.html",
        {"extra_rows": basket_data["extra_rows"], **get_offer_context(basket)},
        request,
    )


def _discount_oob_html(request, basket):
    """The basket's discount code section, to replace it (htmx)"""
    return render_to_string(
        "shop/includes/basket_discount.html",
        {**get_discount_context(basket), "oob": True},
        request,
    )


def _discount_code_response(request, basket, level, message):
    """
    After applying or removing a discount code: with htmx, the basket page's
    summary (totals, code and options), with the message under the code, so the
    page isn't reloaded (and keeps its scroll position); otherwise back to the
    basket page, with the message. (With htmx, an empty basket or one being paid
    for reloads the page, which shows why.)
    """
    if request.headers.get("HX-Request") != "true":
        if message:
            messages.add_message(request, level, message)
        return HttpResponseRedirect(reverse("shop:basket"))
    if basket is None or not basket.count or basket.payment_in_progress:
        if message:
            messages.add_message(request, level, message)
        resp = HttpResponse()
        resp.headers["HX-Refresh"] = "true"
        return resp
    context = {
        **get_basket_context(serialize_basket(request, basket)),
        **get_checkout_options_context(request, basket),
        **get_discount_context(basket),
        **get_offer_context(basket),
        "discount_message": message,
        "discount_message_level": "success" if level == messages.SUCCESS else "error",
    }
    return HttpResponse(
        render_to_string("shop/includes/basket_summary.html", context, request)
    )


@require_POST
def apply_discount_code(request):
    """Apply a discount code to the basket (from the basket page)"""
    basket = get_existing_basket(request)
    if basket is None or not basket.count:
        return _discount_code_response(request, basket, messages.ERROR, "Your basket is empty.")
    if basket.payment_in_progress:
        return _discount_code_response(
            request, basket, messages.ERROR, PAYMENT_IN_PROGRESS_MESSAGE
        )
    code = DiscountCode.find(request.POST.get("code"))
    problem = DISCOUNT_CODE_INVALID if code is None else code.unavailable_reason(basket)
    if problem is None:
        basket.set_discount_code(code)
        basket.update(request)
        # e.g. it would leave too little to pay
        problem = basket.discount_problem
        if problem is not None:
            basket.set_discount_code(None)
    if problem is not None:
        return _discount_code_response(request, basket, messages.ERROR, problem)
    return _discount_code_response(
        request, basket, messages.SUCCESS, f"Discount code {code.code} applied."
    )


@require_POST
def remove_discount_code(request):
    """Remove the discount code from the basket (from the basket page)"""
    basket = get_existing_basket(request)
    if basket is not None and basket.payment_in_progress:
        return _discount_code_response(
            request, basket, messages.ERROR, PAYMENT_IN_PROGRESS_MESSAGE
        )
    if basket is None:
        return _discount_code_response(request, basket, messages.INFO, None)
    basket.set_discount_code(None)
    return _discount_code_response(request, basket, messages.INFO, "Discount code removed.")


def get_checkout_options_context(request, basket):
    """
    Context for the basket page's shipping and payment options
    (shop/includes/basket_checkout_options.html)
    """
    payment_methods = [
        {
            "identifier": method.identifier,
            "label": method.label,
            "help": PAYMENT_METHOD_DESCRIPTIONS[method.identifier],
        }
        for method in payment_methods_pool.get_payments("basket", request)
    ]
    # (value, label, note); none if nothing in the basket needs shipping
    requires_shipping = basket is not None and basket.requires_shipping
    shipping_methods = (
        [
            (
                method,
                SHIPPING_METHOD_BASKET_LABELS.get(method, label),
                SHIPPING_METHOD_NOTES.get(method, ""),
            )
            for method, label in SHIPPING_METHODS.items()
        ]
        if requires_shipping
        else []
    )
    return {
        "payment_methods": payment_methods,
        # with the delivery option: shipping is within the UK only
        "uk_only_note": UK_ONLY_NOTE,
        "shipping_methods": shipping_methods,
        "requires_shipping": requires_shipping,
        # The basket's shipping method, which its total includes
        "selected_shipping_method": (
            basket.shipping_method if basket is not None else SHIPPING_DELIVER
        ),
    }


@require_POST
def update_shipping_method(request):
    """
    The shipping method has been changed on the basket page (htmx): save it on
    the basket, and update the total (which includes any shipping cost).
    """
    basket = get_existing_basket(request)
    shipping_method = request.POST.get("shipping-method")
    if (
        basket is None
        or basket.payment_in_progress
        or shipping_method not in SHIPPING_METHODS
    ):
        return HttpResponse("")
    basket.shipping_method = shipping_method
    basket.save(update_fields=["shipping_method"])
    basket_data = serialize_basket(request, basket)
    basket_extra_html = _basket_extra_html(request, basket, basket_data)
    return HttpResponse(
        f"<span id='total' hx-swap-oob='true'>{basket_data['total']}</span>"
        f"<div id='basket-extra' hx-swap-oob='true'>{basket_extra_html}</div>"
        + _discount_oob_html(request, basket)
    )


@require_POST
def cancel_payment(request):
    """Cancel the basket's in-progress payment, so the basket can be changed"""
    basket = get_existing_basket(request)
    if basket is not None and basket.payment_in_progress:
        try:
            if PayByStripe.cancel_basket_payment(basket):
                messages.info(request, "Payment cancelled.")
            # Otherwise the payment has completed; the basket view will fulfil it
        except stripe.StripeError:
            logger.exception(
                "Error cancelling Stripe session %s", basket.stripe_session_id
            )
            messages.error(
                request, "Sorry, your payment couldn't be cancelled. Please try again."
            )
    return HttpResponseRedirect(reverse("shop:basket"))


CHECKOUT_ERROR = "There was an error submitting this order"


def _checkout(request, basket, data):
    """
    Process the checkout with salesman's checkout serializer: save the
    customer's details on the basket and start the payment.
    Returns (the payment URL, None), or (None, an error message for the
    customer) if the checkout failed.
    """
    if not (
        salesman_settings.SALESMAN_ALLOW_ANONYMOUS_USER_CHECKOUT
        or request.user.is_authenticated
    ):
        return None, CHECKOUT_ERROR
    basket.update(request)
    serializer = CheckoutSerializer(data=data, context={"request": request, "basket": basket})
    # (warnings, not errors: e.g. the basket emptied in another tab, a payment
    # already in progress, or a discount code that's been used; problems with
    # Stripe are logged as errors by salesman_stripe_connect)
    if not serializer.is_valid():
        logger.warning("Checkout failed: %s", serializer.errors)
        return None, CHECKOUT_ERROR
    try:
        serializer.save()
    except PaymentError as e:
        # Payment errors are written for the customer
        logger.warning("Checkout payment failed: %s", e)
        return None, str(e)
    return serializer.data["url"], None


@require_http_methods(["GET", "POST"])
def checkout_view(request):
    if _payment_in_progress(request):
        return HttpResponseRedirect(reverse("shop:basket"))
    payment_method = request.GET.get("payment-method")
    existing_basket = get_existing_basket(request)
    if existing_basket is not None and existing_basket.requires_shipping:
        # Delivery or collection
        shipping_method = request.GET.get("shipping-method")
        valid_shipping_methods = SHIPPING_METHODS
    else:
        # Nothing needs shipping (whatever the basket page sent, in case the
        # basket has changed since)
        shipping_method = SHIPPING_NONE
        valid_shipping_methods = [SHIPPING_NONE]
    valid_payment_methods = {
        method.identifier
        for method in payment_methods_pool.get_payments("basket", request)
    }
    if (
        payment_method not in valid_payment_methods
        or shipping_method not in valid_shipping_methods
    ):
        messages.error(request, "Please select a shipping and payment method.")
        return HttpResponseRedirect(reverse("shop:basket"))
    context = {
        "payment_method": payment_method,
        "shipping_method": shipping_method,
        "shipping_method_label": SHIPPING_METHOD_CHOICES[shipping_method],
        "collect_warning": shipping_method == SHIPPING_COLLECT,
    }
    basket = get_or_create_basket(request)
    # The basket's total includes shipping for delivery
    basket.shipping_method = shipping_method
    basket.save()
    basket.update(request)
    if basket.discount_problem:
        # The discount code doesn't apply (any more): back to the basket, rather
        # than paying the full price
        return _discount_problem_redirect(request, basket)
    closed_draws = closed_draws_in(basket)
    if closed_draws:
        messages.error(
            request,
            f"Sales for {' and '.join(closed_draws)} have closed: remove "
            f"{'its' if len(closed_draws) == 1 else 'their'} numbers from your basket to check out.",
        )
        return HttpResponseRedirect(reverse("shop:basket"))
    # A discount code may cover the whole basket, so there's nothing to pay
    free = basket.count > 0 and basket.total == 0

    if request.method == "POST":
        form = CheckoutForm(
            payment_method=payment_method,
            shipping_method=shipping_method,
            free=free,
            data=request.POST,
        )
        if form.is_valid():
            # The customer's details (they become the order's), and the
            # formatted delivery address for salesman's checkout
            basket.extra.update(form.checkout_details())
            basket.save(update_fields=["extra"])
            data = request.POST.copy()
            data["shipping_address"] = form.formatted_address()
            url, error = _checkout(request, basket, data)
            if url is not None:
                # Stripe checkout, or the new order status page
                return HttpResponseRedirect(url)
            context["checkout_error"] = error
    else:
        form = CheckoutForm(
            payment_method=payment_method, shipping_method=shipping_method, free=free
        )

    context = {
        **context,
        "form": form,
        # Paying by card: the customer goes to Stripe's page to pay
        "pay_with_stripe": payment_method == "stripe" and not free,
        **get_basket_context(serialize_basket(request, basket)),
        **get_discount_context(basket),
    }

    return TemplateResponse(request, "shop/checkout.html", context)


@require_GET
def new_order_view(request, token):
    return _order_status(request, token, new=True)


@require_GET
def order_status_view(request, token):
    return _order_status(request, token)


@require_GET
def faqs_view(request):
    """The shop's FAQs (edited in Shop admin > Shop FAQs)"""
    return render(
        request,
        "shop/faqs.html",
        {"faqs": ShopFAQ.objects.all(), "contact_url": CONTACT_URL},
    )


def _customer_item_status(order, shipping_status):
    """
    An order item's shipping status for the customer, once the order has been
    paid (None if there's nothing to say, e.g. it doesn't need shipping)
    """
    if not order.can_ship_items:
        return None
    collected = order.is_collected
    return {
        OrderItem.TO_SEND: "To be collected" if collected else "To be sent",
        OrderItem.SHIPPED: "Collected" if collected else "Shipped",
        OrderItem.NOT_SENT: "Won't be sent",
    }.get(shipping_status)


def _order_status(request, token, new=False):
    order = get_object_or_404(Order, token=token)
    # The items as for the basket (name, variant, thumbnail), with their sale
    # labels and shipping status
    order_data = order.serializable_data()
    extra_rows = order_data.get("_extra", {}).get("rows", [])
    items_by_product = get_basket_context(order_data)["basket"]["items"]
    items = []
    for product_items in items_by_product.values():
        for item in product_items:
            item["extra_rows"] = item.get("_extra", {}).get("rows", [])
            item["status"] = _customer_item_status(order, item["shipping_status"])
            items.append(item)
    context = {
        "order": order,
        "items": items,
        "extra_rows": extra_rows,
        "new_order": new,
        "hide_basket": True,
    }
    return TemplateResponse(request, "shop/order_status.html", context)


BASKET_EXPIRED_MESSAGE = "Your basket has expired."
BASKET_CHANGED_MESSAGE = "Your basket has changed since this page was loaded."


def _refresh_basket_page(request, message=None):
    """
    Reload the basket page (htmx), so it shows the basket as it is now, with an
    optional message
    """
    if message:
        messages.error(request, message)
    resp = HttpResponse("")
    resp.headers["HX-Refresh"] = "true"
    return resp


@require_GET
def basket_timeout(request, basket_id):
    """
    The time left before the basket's items are released, for the basket page's
    countdown (htmx, every minute, see basket_countdown.js). If the basket has
    expired or changed since the page was loaded, the page is reloaded instead.
    """
    basket = get_existing_basket(request)
    if basket is None or basket.id != basket_id:
        # e.g. the basket has been checked out or removed (perhaps in another
        # tab), or merged into the user's basket when they logged in. (Another
        # visitor's basket's time isn't shown.)
        return _refresh_basket_page(request, BASKET_CHANGED_MESSAGE)
    if not basket.items.exists():
        # Emptied since the page was loaded: expired items are cleared (and the
        # timeout unset) by clear_expired; otherwise e.g. emptied in another tab
        return _refresh_basket_page(
            request, BASKET_EXPIRED_MESSAGE if basket.timeout is None else None
        )
    if basket.timeout is None:
        # Shouldn't happen, as the timeout is set whenever items are added,
        # but make sure the items will be released eventually
        basket.reset_timeout()
    if basket.timeout >= timezone.now():
        return TemplateResponse(
            request, "shop/includes/basket_countdown.html", get_countdown_context(basket)
        )
    # Expired now
    Basket.clear_expired()
    return _refresh_basket_page(request, BASKET_EXPIRED_MESSAGE)
