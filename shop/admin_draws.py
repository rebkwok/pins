"""
A draw's numbers (Shop admin > Draws > a draw > Numbers): who bought each number,
for choosing the winner, with a spreadsheet of them; and releasing numbers that
are taken but not sold (e.g. refunded), so they're back on sale.

Draw activity (in the main menu): the draws, linking to their numbers, for
anyone who can see draws: the Shop manager group, who can't change them and
don't have the Shop admin menu, and (as a shortcut) shop admins. Its numbers
link to the buyers, as in Shop admin > Draws.
"""

from typing import NamedTuple

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.shortcuts import get_object_or_404, redirect
from django.urls import path, reverse
from django.utils.functional import cached_property
from django.utils.timezone import localtime
from django.views.generic import TemplateView
from wagtail.admin import messages
from wagtail.admin.menu import MenuItem
from wagtail.admin.views.generic.base import WagtailAdminTemplateMixin
from wagtail.admin.viewsets.base import ViewSet
from wagtail.admin.views.mixins import SpreadsheetExportMixin
from wagtail.permission_policies import ModelPermissionPolicy

from wagtail.log_actions import log

from . import activity
from .admin_views import SHOP_ADMIN_MENU_LABEL
from .models import (
    Draw,
    DrawReservation,
    Order,
    RegularSupporter,
    basket_items_for_variants,
    order_items_for_variants,
)
from .status import OrderStatus

# A number's status
SOLD = "Sold"
# (reserved for a regular supporter, or by hand: paid offline)
RESERVED = "Reserved"
AWAITING_PAYMENT = "Awaiting payment"
IN_BASKET = "In a basket"
UNSOLD = "Unsold"
NOT_LIVE = "Not live"
REFUNDED = "Refunded"
# (taken, but not in a basket or an order that's paid or being paid, e.g. its
# order was cancelled)
UNAVAILABLE = "Not available"

DRAW_ACTIVITY_TITLE = "Draw activity"

# The numbers in the draw: sold, reserved, and refunded (until they're put back
# on sale)
IN_DRAW = (SOLD, RESERVED, REFUNDED)

# Orders being paid for (their numbers are held)
AWAITING_STATUSES = [OrderStatus.CREATED, OrderStatus.HOLD, OrderStatus.FAILED]


class DrawNumberRow(NamedTuple):
    """A number, with its buyer if it's been ordered"""

    number: int
    variant_id: int
    status: str
    order: Order | None = None
    reservation: DrawReservation | None = None

    @property
    def _buyer(self):
        return self.order or self.reservation

    @property
    def name(self):
        return self._buyer.name if self._buyer else ""

    @property
    def email(self):
        return self._buyer.email if self._buyer else ""

    @property
    def phone(self):
        return self._buyer.phone if self._buyer else ""

    @property
    def order_ref(self):
        return self.order.ref if self.order else ""

    @property
    def date(self):
        return self.order.date_created if self.order else None

    @property
    def can_release(self):
        """
        Taken, but not sold or being bought (e.g. refunded, or reserved for a
        regular supporter who's stopped paying): it can be put back on sale
        """
        return self.status in (REFUNDED, UNAVAILABLE, RESERVED)


def draw_number_rows(draw):
    """Each of the draw's numbers, in order, with its status and buyer"""
    variants = list(draw.variants.order_by("draw_number"))
    variant_ids = [variant.id for variant in variants]
    # Each number's orders, latest last
    orders = {}
    for item in (
        order_items_for_variants(variant_ids)
        .select_related("order")
        .order_by("order__date_created", "order_id")
    ):
        orders.setdefault(item.product_id, []).append(item.order)
    in_baskets = set(basket_items_for_variants(variant_ids).values_list("product_id", flat=True))
    reservations = {reservation.variant_id: reservation for reservation in draw.reservations.all()}

    def latest(variant, statuses):
        return next(
            (order for order in reversed(orders.get(variant.id, [])) if order.status in statuses),
            None,
        )

    rows = []
    for variant in variants:
        paid = latest(variant, Draw.PAID_STATUSES)
        awaiting = latest(variant, AWAITING_STATUSES)
        if paid:
            row = DrawNumberRow(variant.draw_number, variant.id, SOLD, paid)
        elif variant.id in reservations:
            row = DrawNumberRow(
                variant.draw_number, variant.id, RESERVED, reservation=reservations[variant.id]
            )
        elif awaiting:
            row = DrawNumberRow(variant.draw_number, variant.id, AWAITING_PAYMENT, awaiting)
        elif variant.id in in_baskets:
            row = DrawNumberRow(variant.draw_number, variant.id, IN_BASKET)
        elif variant.stock > 0:
            row = DrawNumberRow(variant.draw_number, variant.id, UNSOLD if variant.live else NOT_LIVE)
        elif refunded := latest(variant, [OrderStatus.REFUNDED]):
            row = DrawNumberRow(variant.draw_number, variant.id, REFUNDED, refunded)
        else:
            row = DrawNumberRow(variant.draw_number, variant.id, UNAVAILABLE)
        rows.append(row)
    return rows


def valid_email(email):
    try:
        validate_email(email)
    except ValidationError:
        return False
    return True


class DrawNumbersView(SpreadsheetExportMixin, WagtailAdminTemplateMixin, TemplateView):
    """
    The draw's numbers and who bought them (?show=sold for just the numbers in
    the draw: sold, reserved or refunded; ?show=unsold for the rest), as a
    spreadsheet with ?export=xlsx or csv. Posting release=<variant id> puts a
    taken (not sold) number back on sale; posting reserve (with number, and
    supporter or name) reserves an unsold number for a regular supporter.
    """

    template_name = "shop/admin/draw_numbers.html"
    header_icon = "list-ol"
    permission_policy = ModelPermissionPolicy(Draw)

    list_export = ["number", "status", "name", "email", "phone", "order_ref", "date"]
    export_headings = {
        "number": "Number",
        "status": "Status",
        "name": "Name",
        "email": "Email",
        "phone": "Phone",
        "order_ref": "Order",
        "date": "Order date",
    }
    # (dates in CSV files as e.g. "2026-12-01 14:05"; Excel files have dates)
    custom_field_preprocess = {
        "date": {
            SpreadsheetExportMixin.FORMAT_CSV: lambda value: (
                f"{localtime(value):%Y-%m-%d %H:%M}" if value else ""
            )
        }
    }

    def dispatch(self, request, *args, **kwargs):
        if not self.permission_policy.user_has_any_permission(request.user, ["change", "view"]):
            raise PermissionDenied
        self.draw = get_object_or_404(Draw, pk=kwargs["pk"])
        return super().dispatch(request, *args, **kwargs)

    def get_page_title(self):
        return f"{self.draw.name}: numbers"

    def get_breadcrumbs_items(self):
        if can_change_draws(self.request.user):
            return self.breadcrumbs_items + [
                {"url": None, "label": SHOP_ADMIN_MENU_LABEL},
                {"url": reverse("wagtailsnippets_shop_draw:list"), "label": "Draws"},
                {"url": reverse("wagtailsnippets_shop_draw:edit", args=(self.draw.pk,)), "label": self.draw.name},
                # (the page's header: the draw's name, e.g. "Christmas 50/50: numbers")
                {"url": "", "label": self.get_page_title()},
            ]
        # (e.g. the Shop manager group, from Draw activity)
        return self.breadcrumbs_items + [
            {"url": reverse("shop_draw_activity:index"), "label": DRAW_ACTIVITY_TITLE},
            {"url": "", "label": self.get_page_title()},
        ]

    def get_filename(self):
        return f"{self.draw.slug}-numbers-{localtime():%Y-%m-%d-%H%M}"

    def get_heading(self, queryset, field):
        return self.export_headings[field]

    @cached_property
    def rows(self):
        return draw_number_rows(self.draw)

    def get(self, request, *args, **kwargs):
        if request.GET.get("export") in (self.FORMAT_XLSX, self.FORMAT_CSV):
            return self.as_spreadsheet(self.rows, request.GET["export"])
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if not self.permission_policy.user_has_permission(request.user, "change"):
            raise PermissionDenied
        if "reserve" in request.POST:
            self.reserve(request)
        else:
            self.release(request)
        # (back to the list, with its tab)
        show = request.GET.get("show")
        # (the page keeps its scroll position, see draw_numbers.html)
        return redirect(f"{request.path}{f'?show={show}' if show else ''}")

    def release(self, request):
        variant_id = request.POST.get("release", "")
        row = next((row for row in self.rows if str(row.variant_id) == variant_id), None)
        if row is None or not row.can_release:
            messages.error(request, "That number can't be put back on sale: it's sold or being bought.")
        else:
            self.draw.release(self.draw.variants.get(pk=row.variant_id))
            was = row.status.lower()
            if row.name:
                was += f": {row.name}"
            log(self.draw, activity.DRAW_NUMBER_RELEASED, data={"number": row.number, "was": was})
            messages.success(request, f"Number {row.number} is back on sale.")

    def reserve(self, request):
        """Reserve an unsold number for a regular supporter, or a name"""
        number = request.POST.get("number", "").strip()
        supporter = RegularSupporter.objects.filter(pk=request.POST.get("supporter") or None).first()
        name = request.POST.get("name", "").strip()
        email = request.POST.get("email", "").strip()
        phone = request.POST.get("phone", "").strip()[:40]
        row = next((row for row in self.rows if str(row.number) == number), None)
        if supporter is None and not name:
            messages.error(request, "Choose a regular supporter, or give a name.")
        elif email and not valid_email(email):
            messages.error(request, f"'{email}' isn't an email address.")
        elif row is None:
            messages.error(request, f"The draw doesn't have a number {number}.")
        elif row.status != UNSOLD:
            messages.error(request, f"Number {row.number} can't be reserved: it's {row.status.lower()}.")
        else:
            self.draw.reserve(
                self.draw.variants.get(pk=row.variant_id),
                supporter=supporter,
                name=name,
                email=email,
                phone=phone,
            )
            log(
                self.draw,
                activity.DRAW_NUMBER_RESERVED,
                data={"number": row.number, "name": supporter.name if supporter else name},
            )
            messages.success(
                request, f"Number {row.number} reserved for {supporter.name if supporter else name}."
            )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        show = self.request.GET.get("show", "")
        rows = self.rows
        if show == "sold":
            rows = [row for row in rows if row.status in IN_DRAW]
        elif show == "unsold":
            rows = [row for row in rows if row.status not in IN_DRAW]
        counts = {}
        for row in self.rows:
            counts[row.status] = counts.get(row.status, 0) + 1
        context.update(
            draw=self.draw,
            rows=rows,
            show=show,
            counts=counts,
            sold=counts.get(SOLD, 0),
            total=len(self.rows),
            money_taken=self.draw.money_taken(),
            can_release=self.permission_policy.user_has_permission(self.request.user, "change"),
            supporters=RegularSupporter.objects.filter(active=True),
            reserved_money=self.draw.reserved_money(),
        )
        return context


def can_change_draws(user):
    return ModelPermissionPolicy(Draw).user_has_any_permission(user, ["add", "change", "delete"])


def can_view_draws(user):
    return ModelPermissionPolicy(Draw).user_has_any_permission(
        user, ["add", "change", "delete", "view"]
    )


class DrawActivityView(WagtailAdminTemplateMixin, TemplateView):
    """The draws (newest first), with their numbers sold and money taken"""

    template_name = "shop/admin/draw_activity.html"
    page_title = DRAW_ACTIVITY_TITLE
    header_icon = "list-ol"

    def dispatch(self, request, *args, **kwargs):
        if not can_view_draws(request.user):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_breadcrumbs_items(self):
        return self.breadcrumbs_items + [{"url": "", "label": self.page_title}]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["draws"] = Draw.objects.order_by("-pk")
        return context


class DrawActivityMenuItem(MenuItem):
    def is_shown(self, request):
        return can_view_draws(request.user)


class DrawActivityViewSet(ViewSet):
    """Draw activity, in the main menu (by Dispatcher activity)"""

    name = "shop_draw_activity"
    menu_label = DRAW_ACTIVITY_TITLE
    icon = "list-ol"
    add_to_admin_menu = True
    menu_item_class = DrawActivityMenuItem
    # (after Dispatcher activity, see wagtail_hooks.py)
    menu_order = 516

    def get_urlpatterns(self):
        return [path("", DrawActivityView.as_view(), name="index")]
