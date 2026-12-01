from decimal import Decimal
from typing import NamedTuple

from salesman.basket.modifiers import BasketModifier

from .models import (
    DISCOUNT_CODE_INVALID,
    DISCOUNT_CODE_DRAWS_ONLY,
    DISCOUNT_CODE_TOO_LITTLE_LEFT,
    DISCOUNT_ROW,
    MIN_CARD_PAYMENT,
    OFFER_ROW_PREFIX,
    Offer,
    OfferPart,
    Sale,
    ShippingRate,
)


class ShippingCostModifier(BasketModifier):
    """
    Add the shipping cost to baskets that are delivered: the highest shipping
    rate of the basket's products that need shipping, charged once.
    """

    identifier = "shipping-cost"

    def process_basket(self, basket, request):
        if basket.needs_delivery and basket.count:
            self.add_extra_row(
                basket, request, label="Shipping", amount=basket_shipping_cost(basket)
            )


def basket_shipping_cost(basket):
    """
    The highest shipping rate of the basket's products that need shipping (the
    default rate for a product without one, or nothing if there are no rates)
    """
    rates = []
    for item in basket.get_items():
        product = item.product.product if item.product is not None else None
        if product is not None and product.requires_shipping:
            rates.append(product.shipping_rate or ShippingRate.get_default())
    return max((rate.amount for rate in rates if rate is not None), default=Decimal(0))


class SaleModifier(BasketModifier):
    """
    Apply sales
    """

    identifier = "sales-discount"

    def process_item(self, item, request):
        sale_item = item.product.get_sale_item()
        if sale_item:
            # check if current item (BasketItem) is in the sale (check by product first, then category)
            label = f"Sale: {sale_item.discount}% off"
            discount_amount = (
                -item.product.get_discount_amount(sale_item) * item.quantity
            )
            self.add_extra_row(item, request, label, discount_amount)


class OfferModifier(BasketModifier):
    """
    Apply offers (e.g. 2 T-shirts for £20): a row on the basket for each offer
    used, taking the price of the items it uses (after any sale) down to the
    offer price, once for each time the offer applies.

    Each item can only be used by one offer. The offers are applied one at a
    time, choosing the offer that saves the least each time (and only using an
    offer that saves something), and an offer uses the cheapest items it can
    (when e.g. a T-shirt's sizes have different prices): the customer pays the
    most the offers allow.

    Also sets basket.offer_nudges: what to add to the basket to get an offer
    (see offer_nudges), for the basket page.
    """

    identifier = OFFER_ROW_PREFIX

    def process_basket(self, basket, request):
        # After the items' sale discounts
        basket.offer_nudges = []
        offers = list(Offer.current_offers())
        if not offers or not basket.count:
            return
        # A unit for each item in the basket: (price after any sale, variant)
        units = [
            (item.total / item.quantity, item.product)
            for item in basket.get_items()
            for _ in range(item.quantity)
        ]
        units.sort(key=lambda unit: unit[0])
        used = {}  # offer: (times, saving)
        while True:
            best = None
            for offer in offers:
                times, _ = used.get(offer, (0, 0))
                if offer.max_per_order is not None and times >= offer.max_per_order:
                    continue
                chosen = offer.choose_units(units)
                if chosen is None:
                    continue
                saving = sum(units[index][0] for index in chosen) - offer.price
                if saving > 0 and (best is None or saving < best[1]):
                    best = (offer, saving, chosen)
            if best is None:
                break
            offer, saving, chosen = best
            units = [unit for index, unit in enumerate(units) if index not in chosen]
            times, total_saving = used.get(offer, (0, 0))
            used[offer] = (times + 1, total_saving + saving)
        basket.offer_nudges = offer_nudges(offers, units, used)
        for offer, (times, saving) in used.items():
            label = f"Offer: {offer.name}"
            if times > 1:
                label += f" (x{times})"
            self.add_extra_row(
                basket,
                request,
                label=label,
                amount=-saving,
                extra={"offer": offer.id, "times": times},
                identifier=f"{OFFER_ROW_PREFIX}-{offer.id}",
            )


class MissingItem(NamedTuple):
    count: int
    part: OfferPart


class OfferNudge(NamedTuple):
    offer: Offer
    missing: list  # MissingItems


def offer_nudges(offers, units, used):
    """
    For the offers the basket has some (but not all) of the items for, from the
    units no offer has used: what's missing. Only offers that customers can buy
    (shown in the shop), still usable in this order, and with enough stock of
    the missing items.
    """
    nudges = []
    for offer in offers:
        times, _ = used.get(offer, (0, 0))
        if offer.max_per_order is not None and times >= offer.max_per_order:
            continue
        if not offer.is_available():
            continue
        chosen = set()
        missing = []  # (part, how many are missing)
        for part in sorted(offer.parts.all(), key=lambda part: part.variant_id is None):
            matching = [
                index
                for index, (_, variant) in enumerate(units)
                if index not in chosen and part.matches(variant)
            ][: part.quantity]
            chosen.update(matching)
            if len(matching) < part.quantity:
                missing.append((part, part.quantity - len(matching)))
        if (
            not chosen
            or not missing
            or any(not part.has_stock_for(count) for part, count in missing)
        ):
            continue
        nudges.append(
            OfferNudge(
                offer,
                [MissingItem(count, part) for part, count in missing],
            )
        )
    return nudges


class DiscountModifier(BasketModifier):
    """
    Apply the basket's discount code, as an amount off the whole basket
    (including shipping, and after sale prices), except draw numbers. Never takes the total below
    zero, and isn't applied if it would leave less than a card payment's minimum
    to pay.

    Sets basket.discount_problem (why the code isn't applied, or None) and
    basket.discount_unused (the code's value left over if it covers the whole
    basket), for the basket page.
    """

    identifier = DISCOUNT_ROW

    def finalize_basket(self, basket, request):
        # After the other modifiers' rows (e.g. shipping) have been added
        basket.discount_problem = None
        basket.discount_unused = Decimal(0)
        if not basket.extra.get(basket.DISCOUNT_CODE_KEY) or not basket.count:
            return
        code = basket.discount_code
        problem = DISCOUNT_CODE_INVALID if code is None else code.unavailable_reason(basket)
        if problem is None:
            # (not for draw numbers: every number in a draw costs the same)
            draws_total = sum(
                (
                    item.total
                    for item in basket.get_items()
                    if item.product is not None and item.product.product.is_draw
                ),
                Decimal(0),
            )
            amount = min(code.amount, basket.total - draws_total)
            if amount <= 0:
                problem = DISCOUNT_CODE_DRAWS_ONLY
            elif 0 < basket.total - amount < MIN_CARD_PAYMENT:
                problem = DISCOUNT_CODE_TOO_LITTLE_LEFT
        if problem is not None:
            basket.discount_problem = problem
            return
        self.add_extra_row(
            basket,
            request,
            label=f"Discount code {code.code}",
            amount=-amount,
            extra={"code": code.code},
        )
        basket.discount_unused = code.amount - amount
