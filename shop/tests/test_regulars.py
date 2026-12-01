"""
Regular supporters: they pay offline for the same numbers in every draw, which
are reserved when a draw's numbers are created; and importing them from CSV.
"""
import html
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group, Permission
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from model_bakery import baker

from ..admin_draws import draw_number_rows
from ..models import Draw, DrawReservation, RegularSupporter, parse_numbers
from .test_draws import draw_form_data, numbers_url, paid_numbers

pytestmark = pytest.mark.django_db

IMPORT_URL = reverse("shop_regular_supporters_import")


@pytest.fixture
def admin_client(client):
    client.force_login(baker.make("auth.User", is_superuser=True, is_staff=True))
    return client


def messages_for(resp):
    return [html.unescape(str(message)).strip() for message in get_messages(resp.wsgi_request)]


def supporter(name, numbers, **kwargs):
    return RegularSupporter.objects.create(name=name, numbers=numbers, **kwargs)


@pytest.fixture
def supporters():
    return [
        supporter("Ann Smith", "7, 23", email="ann@test.com", phone="07700 900123"),
        supporter("Bob Jones", "150"),
        supporter("Cat Lee", "8", active=False),
    ]


# The numbers


@pytest.mark.parametrize(
    "text,numbers",
    [("7, 23, 42", [7, 23, 42]), (" 7 23;42 ", [7, 23, 42]), ("5", [5])],
)
def test_parse_numbers(text, numbers):
    assert parse_numbers(text) == numbers


@pytest.mark.parametrize(
    "text,error",
    [
        ("", "Give at least one number."),
        ("7, x", "'x' isn't a number"),
        ("0", "'0' isn't a number"),
        ("7, 7", "7 is given twice."),
    ],
)
def test_parse_numbers_errors(text, error):
    with pytest.raises(ValidationError, match=error):
        parse_numbers(text)


def test_supporter_numbers_tidied():
    regular = RegularSupporter(name="Ann", numbers="23 7")
    regular.full_clean()
    assert regular.numbers == "23, 7"
    assert str(regular) == "Ann"


def test_supporter_numbers_invalid():
    with pytest.raises(ValidationError, match="isn't a number"):
        RegularSupporter(name="Ann", numbers="seven").full_clean()
    # (saved without checking, e.g. by a developer: no numbers)
    assert RegularSupporter(name="Ann", numbers="seven").number_list() == []


def test_supporter_numbers_clash(supporters):
    with pytest.raises(ValidationError, match="Ann Smith already has number 23."):
        RegularSupporter(name="Dan", numbers="23, 24").full_clean()
    with pytest.raises(ValidationError, match="Ann Smith already has numbers 7, 23."):
        RegularSupporter(name="Dan", numbers="7, 23").full_clean()
    # not inactive supporters' numbers
    RegularSupporter(name="Dan", numbers="8").full_clean()
    # (and an inactive supporter can share a number)
    RegularSupporter(name="Dan", numbers="7", active=False).full_clean()


# Reserving their numbers in draws


def create_draw(admin_client, **fields):
    resp = admin_client.post(reverse("wagtailsnippets_shop_draw:add"), draw_form_data(**fields), follow=True)
    return Draw.objects.order_by("-pk").first(), messages_for(resp)


def reserved(draw):
    return {
        reservation.variant.draw_number: reservation.name
        for reservation in DrawReservation.objects.filter(draw=draw)
    }


def test_new_draw_reserves_numbers(admin_client, supporters):
    draw, messages = create_draw(admin_client)
    assert reserved(draw) == {7: "Ann Smith", 23: "Ann Smith"}
    assert draw.variants.get(draw_number=7).stock == 0
    assert draw.variants.get(draw_number=8).stock == 1
    # (after Wagtail's "Draw ... created")
    assert messages[1:] == [
        "100 numbers added to the draw.",
        "2 numbers reserved for regular supporters.",
        "Not reserved, as the draw doesn't have these numbers: Bob Jones: 150.",
    ]
    # its details, copied
    reservation = DrawReservation.objects.get(variant__draw_number=7)
    assert (reservation.email, reservation.phone) == ("ann@test.com", "07700 900123")
    assert str(reservation) == "Christmas 50/50 - Number 7 for Ann Smith"


def test_more_numbers_reserves_theirs(admin_client, supporters):
    draw, _ = create_draw(admin_client)
    resp = admin_client.post(
        reverse("wagtailsnippets_shop_draw:edit", args=(draw.pk,)), draw_form_data(numbers_to="150"), follow=True
    )
    assert reserved(draw) == {7: "Ann Smith", 23: "Ann Smith", 150: "Bob Jones"}
    assert messages_for(resp)[1:] == ["50 numbers added to the draw.", "1 number reserved for regular supporters."]


def test_draw_without_regulars(admin_client, supporters):
    # (the tick box unticked)
    draw, messages = create_draw(admin_client, include_regulars="")
    assert reserved(draw) == {}
    assert messages[1:] == ["100 numbers added to the draw."]


def test_draw_no_supporters(admin_client):
    draw, messages = create_draw(admin_client)
    assert messages[1:] == ["100 numbers added to the draw."]


def test_supporter_changes_not_in_existing_draws(admin_client, supporters):
    draw, _ = create_draw(admin_client)
    supporters[0].numbers = "9"
    supporters[0].save()
    supporters[0].delete()
    # (kept, with their name)
    assert reserved(draw) == {7: "Ann Smith", 23: "Ann Smith"}


def test_regular_numbers_in_draw(admin_client, supporters):
    draw, _ = create_draw(admin_client)
    paid_numbers(draw, [1])
    assert draw.numbers_summary() == "1 sold, 2 reserved, 97 left (of 100)"
    assert draw.money_display() == "£2.00 (+ £4.00 reserved)"
    assert draw.prize_so_far() == Decimal("3.00")


def test_regular_numbers_taken_in_shop(admin_client, client, home_page, supporters):
    from wagtail.models import Site

    from .factories import ShopPageFactory

    Site.objects.filter(is_default_site=True).update(root_page=home_page)
    ShopPageFactory(parent=home_page, title="Shop", slug="shop")
    draw, _ = create_draw(admin_client)
    grid = client.get(draw.get_absolute_url()).context["grid"]
    assert [n.status for n in grid.numbers if n.number in (7, 8)] == ["taken", "available"]


# The draw's numbers page


@pytest.fixture
def regular_draw(admin_client, supporters):
    draw, _ = create_draw(admin_client)
    return draw


def test_numbers_page_regulars(admin_client, regular_draw):
    rows = draw_number_rows(regular_draw)
    row = rows[6]
    assert (row.number, row.status, row.name, row.email, row.phone) == (
        7, "Reserved", "Ann Smith", "ann@test.com", "07700 900123"
    )
    assert row.can_release
    resp = admin_client.get(numbers_url(regular_draw))
    content = html.unescape(resp.content.decode())
    assert "(£0.00 taken, and £4.00 for reserved numbers)" in content
    # (the numbers in the draw stand out)
    assert '<td class="draw-numbers__status"><span class="draw-numbers__in-draw">Reserved</span></td>' in content
    assert '<td class="draw-numbers__status">Unsold</td>' in content
    # each unsold number can be reserved (its form opens in its row): not
    # regular or sold numbers
    assert '<input type="hidden" name="number" value="8">' in content
    assert '<input type="hidden" name="number" value="7">' not in content
    assert content.count('name="reserve"') == 98
    assert ">Ann Smith</option>" in content
    # in the draw: sold and regular numbers
    assert [row.number for row in admin_client.get(numbers_url(regular_draw, show="sold")).context["rows"]] == [7, 23]
    assert 7 not in [row.number for row in admin_client.get(numbers_url(regular_draw, show="unsold")).context["rows"]]


def test_numbers_download_regulars(admin_client, regular_draw):
    resp = admin_client.get(numbers_url(regular_draw, export="csv"))
    lines = b"".join(resp.streaming_content).decode().splitlines()
    assert lines[7] == "7,Reserved,Ann Smith,ann@test.com,07700 900123,,"


def test_release_regular_number(admin_client, regular_draw):
    variant = regular_draw.variants.get(draw_number=7)
    resp = admin_client.post(numbers_url(regular_draw), {"release": str(variant.pk)}, follow=True)
    assert "Number 7 is back on sale." in messages_for(resp)
    variant.refresh_from_db()
    assert variant.stock == 1
    assert reserved(regular_draw) == {23: "Ann Smith"}


def reserve(admin_client, draw, **data):
    return admin_client.post(numbers_url(draw), {"reserve": "1", **data}, follow=True)


def test_reserve_for_supporter(admin_client, regular_draw, supporters):
    resp = reserve(admin_client, regular_draw, number="40", supporter=str(supporters[1].pk))
    assert "Number 40 reserved for Bob Jones." in messages_for(resp)
    assert reserved(regular_draw)[40] == "Bob Jones"
    assert regular_draw.variants.get(draw_number=40).stock == 0


def test_reserve_for_name(admin_client, regular_draw):
    resp = reserve(admin_client, regular_draw, number="41", name="Dee")
    assert "Number 41 reserved for Dee." in messages_for(resp)
    assert reserved(regular_draw)[41] == "Dee"


def test_reserve_with_contact(admin_client, regular_draw, supporters):
    reserve(admin_client, regular_draw, number="41", name="Dee", email="dee@test.com", phone="07700 900456")
    reservation = DrawReservation.objects.get(variant__draw_number=41)
    assert (reservation.name, reservation.email, reservation.phone) == ("Dee", "dee@test.com", "07700 900456")
    # a regular supporter: their details, unless others are given
    reserve(admin_client, regular_draw, number="42", supporter=str(supporters[0].pk))
    reserve(admin_client, regular_draw, number="43", supporter=str(supporters[0].pk), email="new@test.com")
    assert [
        (r.email, r.phone) for r in DrawReservation.objects.filter(variant__draw_number__in=[42, 43]).order_by("pk")
    ] == [("ann@test.com", "07700 900123"), ("new@test.com", "07700 900123")]


def test_reserve_bad_email(admin_client, regular_draw):
    resp = reserve(admin_client, regular_draw, number="41", name="Dee", email="nope")
    assert messages_for(resp) == ["'nope' isn't an email address."]
    assert 41 not in reserved(regular_draw)


@pytest.mark.parametrize(
    "number,name,error",
    [
        ("42", "", "Choose a regular supporter, or give a name."),
        ("999", "Dee", "The draw doesn't have a number 999."),
        ("7", "Dee", "Number 7 can't be reserved: it's reserved."),
        ("1", "Dee", "Number 1 can't be reserved: it's sold."),
    ],
)
def test_reserve_errors(admin_client, regular_draw, number, name, error):
    paid_numbers(regular_draw, [1])
    resp = reserve(admin_client, regular_draw, number=number, name=name)
    assert messages_for(resp) == [error]


def test_reserve_view_only(client, regular_draw):
    user = baker.make("auth.User", is_staff=True)
    user.groups.add(Group.objects.get(name="Shop manager"))
    client.force_login(user)
    assert 'name="reserve"' not in client.get(numbers_url(regular_draw)).content.decode()
    client.post(numbers_url(regular_draw), {"reserve": "1", "number": "40", "name": "Dee"})
    assert 40 not in reserved(regular_draw)


# Regular supporters admin, and importing them


def test_supporters_list(admin_client, supporters):
    resp = admin_client.get(reverse("wagtailsnippets_shop_regularsupporter:list"))
    content = resp.content.decode()
    assert "Ann Smith" in content
    assert "7, 23" in content
    assert IMPORT_URL in content


def upload(admin_client, text, mode="add", follow=False):
    return admin_client.post(
        IMPORT_URL,
        {"file": SimpleUploadedFile("supporters.csv", text.encode()), "mode": mode},
        follow=follow,
    )


def confirm(admin_client, resp):
    form = resp.context["form"]
    return admin_client.post(
        IMPORT_URL,
        {"text": form.initial["text"], "mode": form.initial["mode"], "confirm": "1"},
        follow=True,
    )


def test_import_page(admin_client):
    resp = admin_client.get(IMPORT_URL)
    assert resp.status_code == 200
    assert "Check the file" in resp.content.decode()


def test_import_preview_and_confirm(admin_client, supporters):
    csv_text = (
        "Name,Numbers,Email,Phone,Notes\n"
        "Ann Smith,7 23,ann@test.com,07700 900123,\n"
        "Bob Jones,151,,,Pays quarterly\n"
        "Dee,1 2,dee@test.com,,\n"
        ",,,,\n"
    )
    resp = upload(admin_client, csv_text)
    actions = [(row.name, row.action) for row in resp.context["preview"]]
    assert actions == [("Ann Smith", "Unchanged"), ("Bob Jones", "Updated"), ("Dee", "New")]
    content = html.unescape(resp.content.decode())
    assert "(was 150)" in content
    # nothing changed yet
    assert not RegularSupporter.objects.filter(name="Dee").exists()
    resp = confirm(admin_client, resp)
    assert "Regular supporters imported: 2 changed." in messages_for(resp)
    assert RegularSupporter.objects.get(name="Bob Jones").numbers == "151"
    assert RegularSupporter.objects.get(name="Bob Jones").notes == "Pays quarterly"
    assert RegularSupporter.objects.get(name="Dee").numbers == "1, 2"
    # (add: the others stay)
    assert RegularSupporter.objects.filter(name="Cat Lee").exists()


def test_import_replace(admin_client, supporters):
    resp = upload(
        admin_client,
        "name,numbers,email,phone\nAnn Smith,7 23,ann@test.com,07700 900123\nCat Lee,8,,\n",
        mode="replace",
    )
    actions = [(row.name, row.action) for row in resp.context["preview"]]
    # (Cat Lee was inactive)
    assert actions == [("Ann Smith", "Unchanged"), ("Cat Lee", "Updated"), ("Bob Jones", "Made inactive")]
    confirm(admin_client, resp)
    assert not RegularSupporter.objects.get(name="Bob Jones").active
    assert RegularSupporter.objects.get(name="Cat Lee").active


def test_import_clash(admin_client, supporters):
    # (add: Ann Smith keeps 7)
    resp = upload(admin_client, "name,numbers\nDee,7\n")
    assert resp.context["problems"] == ["Number 7 would belong to Dee and Ann Smith."]
    content = resp.content.decode()
    assert 'name="confirm"' not in content
    # (and confirming anyway doesn't import)
    confirm(admin_client, resp)
    assert not RegularSupporter.objects.filter(name="Dee").exists()


def test_import_clash_in_file(admin_client):
    resp = upload(admin_client, "name,numbers\nDee,7\nEd,7 8\n")
    assert resp.context["problems"] == ["Number 7 would belong to Dee and Ed."]


@pytest.mark.parametrize(
    "text,error",
    [
        ("name,email\nDee,d@test.com\n", "The file needs numbers column"),
        ("email\nd@test.com\n", "The file needs name and numbers columns"),
        ("name,numbers\nDee,seven\n", "Line 2 (Dee): 'seven' isn't a number"),
        ("name,numbers,email\nDee,7,nope\n", "Line 2 (Dee): 'nope' isn't an email address."),
        ("name,numbers\nDee,7\ndee,8\n", "Line 3: dee is in the file twice."),
        ("name,numbers\n,7\n", "Line 2: no name."),
        ("name,numbers\n", "The file has no supporters."),
    ],
)
def test_import_errors(admin_client, text, error):
    resp = upload(admin_client, text)
    assert resp.status_code == 200
    assert any(error in message for message in resp.context["form"].non_field_errors())


def test_import_no_file(admin_client):
    resp = admin_client.post(IMPORT_URL, {"mode": "add"})
    assert "Choose a CSV file." in resp.context["form"].non_field_errors()


def test_import_not_utf8(admin_client):
    resp = admin_client.post(
        IMPORT_URL, {"file": SimpleUploadedFile("s.csv", "name,numbers\nZoë,7\n".encode("utf-16")), "mode": "add"}
    )
    assert "The file isn't a CSV file (or isn't saved as UTF-8)." in resp.context["form"].non_field_errors()


def test_import_excel_bom(admin_client):
    # (Excel's "CSV UTF-8" starts with a byte order mark)
    resp = upload(admin_client, "﻿name,numbers\nZoë,7\n")
    assert [(row.name, row.action) for row in resp.context["preview"]] == [("Zoë", "New")]


def test_import_shop_admins_only(client):
    user = baker.make("auth.User", is_staff=True)
    user.groups.add(Group.objects.get(name="Shop manager"))
    client.force_login(user)
    assert client.get(IMPORT_URL).status_code == 302
    user = baker.make("auth.User", is_staff=True)
    user.groups.add(Group.objects.get(name="Shop admins"))
    client.force_login(user)
    assert client.get(IMPORT_URL).status_code == 200


# The shop's activity log: what's done to draws and regular supporters


def log_messages(obj):
    from wagtail.log_actions import registry as log_registry

    return [str(entry.message) for entry in log_registry.get_logs_for_instance(obj).order_by("timestamp", "pk")]


def test_draw_numbers_logged(admin_client, supporters):
    draw, _ = create_draw(admin_client)
    admin_client.post(reverse("wagtailsnippets_shop_draw:edit", args=(draw.pk,)), draw_form_data(numbers_to="150"))
    messages = log_messages(draw)
    assert "Added 100 numbers (1 to 100)" in messages
    assert "Reserved for regular supporters: Ann Smith: 7, 23" in messages
    assert "Added 50 numbers (101 to 150)" in messages
    assert "Reserved for regular supporters: Bob Jones: 150" in messages


def test_reserve_and_release_logged(admin_client, regular_draw):
    reserve(admin_client, regular_draw, number="41", name="Dee")
    for number in (41, 7):
        variant = regular_draw.variants.get(draw_number=number)
        admin_client.post(numbers_url(regular_draw), {"release": str(variant.pk)})
    refunded = regular_draw.variants.get(draw_number=50)
    refunded.stock = 0
    refunded.save()
    admin_client.post(numbers_url(regular_draw), {"release": str(refunded.pk)})
    assert log_messages(regular_draw)[-4:] == [
        "Reserved number 41 for Dee",
        "Put number 41 back on sale (was reserved: Dee)",
        "Put number 7 back on sale (was reserved: Ann Smith)",
        "Put number 50 back on sale (was not available)",
    ]
    # (on the shop's activity page)
    resp = admin_client.get(reverse("shop_activity:index"))
    assert "Reserved number 41 for Dee" in [str(entry.message) for entry in resp.context["object_list"]]


def test_import_logged(admin_client, supporters):
    resp = upload(admin_client, "name,numbers,email,phone\nAnn Smith,7 23,ann@test.com,07700 900123\nDee,1\n", mode="replace")
    confirm(admin_client, resp)
    assert log_messages(RegularSupporter.objects.get(name="Dee")) == ["Imported (new): numbers 1"]
    assert log_messages(supporters[1]) == ["Made inactive by an import"]
    # (not the unchanged)
    assert log_messages(supporters[0]) == []
    resp = admin_client.get(reverse("shop_activity:index"))
    assert "Imported (new): numbers 1" in [str(entry.message) for entry in resp.context["object_list"]]


def test_supporter_edit_logged(admin_client, supporters):
    regular = supporters[0]
    admin_client.post(
        reverse("wagtailsnippets_shop_regularsupporter:edit", args=(regular.pk,)),
        {"name": "Ann Smith", "numbers": "7, 24", "email": "ann@test.com", "phone": "07700 900123", "notes": "", "active": "on"},
    )
    assert log_messages(regular) == ["Edited: Numbers: 7, 23 → 7, 24"]
