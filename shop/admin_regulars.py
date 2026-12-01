"""
Regular supporters (Shop admin > Regular supporters): supporters who pay offline
for the same numbers in every draw (see RegularSupporter), and importing them
from a CSV file: name, numbers (e.g. "7, 23, 42"), and optionally email, phone
and notes. The import shows what would change, to confirm.
"""

import csv
import io
from typing import NamedTuple

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.shortcuts import redirect
from django.urls import reverse
from django.views.generic import FormView
from wagtail.admin import messages
from wagtail.admin.views.generic.base import WagtailAdminTemplateMixin
from wagtail.permission_policies import ModelPermissionPolicy

from wagtail.log_actions import log

from . import activity
from .admin_views import SHOP_ADMIN_MENU_LABEL
from .models import RegularSupporter, format_numbers, parse_numbers

COLUMNS = ["name", "numbers", "email", "phone", "notes"]
REQUIRED_COLUMNS = ["name", "numbers"]

# What the import does to each supporter
NEW = "New"
UPDATED = "Updated"
UNCHANGED = "Unchanged"
MADE_INACTIVE = "Made inactive"

ADD = "add"
REPLACE = "replace"


class ImportRow(NamedTuple):
    action: str
    name: str
    numbers: str
    email: str = ""
    phone: str = ""
    notes: str = ""
    supporter: RegularSupporter | None = None


def read_csv(text):
    """
    The supporters in the CSV text, as dicts of COLUMNS; raises ValidationError
    with every problem found (by line)
    """
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    headings = [heading.strip().lower() for heading in reader.fieldnames or []]
    missing = [column for column in REQUIRED_COLUMNS if column not in headings]
    if missing:
        raise ValidationError(
            f"The file needs {' and '.join(missing)} column{'s' if len(missing) > 1 else ''} "
            f"(its first line has the column names: {', '.join(COLUMNS)})."
        )
    rows, errors, names = [], [], set()
    for line, raw in enumerate(reader, start=2):
        row = {
            heading.strip().lower(): (value or "").strip()
            for heading, value in raw.items()
            if heading
        }
        row = {column: row.get(column, "") for column in COLUMNS}
        if not any(row.values()):
            continue
        if not row["name"]:
            errors.append(f"Line {line}: no name.")
            continue
        if row["name"].lower() in names:
            errors.append(f"Line {line}: {row['name']} is in the file twice.")
        names.add(row["name"].lower())
        try:
            row["numbers"] = format_numbers(parse_numbers(row["numbers"]))
        except ValidationError as error:
            errors.append(f"Line {line} ({row['name']}): {error.messages[0]}")
        if row["email"]:
            try:
                validate_email(row["email"])
            except ValidationError:
                errors.append(f"Line {line} ({row['name']}): '{row['email']}' isn't an email address.")
        rows.append(row)
    if not rows and not errors:
        errors.append("The file has no supporters.")
    if errors:
        raise ValidationError(errors)
    return rows


def import_rows(rows, mode):
    """
    What importing the rows would do (ImportRows), and any problems (numbers
    two active supporters would have)
    """
    existing = {supporter.name.lower(): supporter for supporter in RegularSupporter.objects.all()}
    result = []
    for row in rows:
        supporter = existing.get(row["name"].lower())
        if supporter is None:
            action = NEW
        elif supporter.active and all(
            getattr(supporter, column) == row[column] for column in ["numbers", "email", "phone", "notes"]
        ):
            action = UNCHANGED
        else:
            action = UPDATED
        result.append(ImportRow(action, **row, supporter=supporter))
    in_file = {row["name"].lower() for row in rows}
    if mode == REPLACE:
        for name, supporter in existing.items():
            if name not in in_file and supporter.active:
                result.append(
                    ImportRow(MADE_INACTIVE, supporter.name, supporter.numbers, supporter=supporter)
                )
    # No number for two active supporters
    owners = {}
    for row in result:
        if row.action != MADE_INACTIVE:
            for number in parse_numbers(row.numbers):
                owners.setdefault(number, []).append(row.name)
    if mode == ADD:
        for name, supporter in existing.items():
            if name not in in_file and supporter.active:
                for number in supporter.number_list():
                    owners.setdefault(number, []).append(supporter.name)
    problems = [
        f"Number {number} would belong to {' and '.join(names)}."
        for number, names in sorted(owners.items())
        if len(names) > 1
    ]
    return result, problems


def apply_import(rows):
    for row in rows:
        if row.action == UNCHANGED:
            continue
        if row.action == MADE_INACTIVE:
            supporter = row.supporter
            RegularSupporter.objects.filter(pk=supporter.pk).update(active=False)
        else:
            supporter = row.supporter or RegularSupporter(name=row.name)
            supporter.numbers = row.numbers
            supporter.email = row.email
            supporter.phone = row.phone
            supporter.notes = row.notes
            supporter.active = True
            supporter.save()
        log(
            supporter,
            activity.SUPPORTER_IMPORTED,
            data={"change": row.action, "numbers": row.numbers},
        )


class ImportForm(forms.Form):
    file = forms.FileField(
        required=False,
        label="CSV file",
        help_text=(
            "Its first line has the column names: name, numbers (e.g. 7, 23, 42), and "
            "optionally email, phone and notes. (Save a spreadsheet as CSV.)"
        ),
    )
    mode = forms.ChoiceField(
        choices=[
            (ADD, "Add to the list (and update supporters already in it, by name)"),
            (REPLACE, "Replace the list (supporters not in the file are made inactive)"),
        ],
        initial=ADD,
        widget=forms.RadioSelect,
        label="Import",
    )
    # The file's contents, to confirm the import
    text = forms.CharField(required=False, widget=forms.HiddenInput)

    def clean(self):
        cleaned_data = super().clean()
        upload = cleaned_data.get("file")
        if upload is not None:
            try:
                cleaned_data["text"] = upload.read().decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ValidationError("The file isn't a CSV file (or isn't saved as UTF-8).")
        if not cleaned_data.get("text"):
            raise ValidationError("Choose a CSV file.")
        cleaned_data["rows"] = read_csv(cleaned_data["text"])
        return cleaned_data


class RegularSupportersImportView(WagtailAdminTemplateMixin, FormView):
    """Upload a CSV file, see what would change, then confirm"""

    template_name = "shop/admin/regular_supporters_import.html"
    form_class = ImportForm
    page_title = "Import regular supporters"
    header_icon = "upload"

    def dispatch(self, request, *args, **kwargs):
        policy = ModelPermissionPolicy(RegularSupporter)
        if not policy.user_has_permission(request.user, "add") or not policy.user_has_permission(
            request.user, "change"
        ):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_breadcrumbs_items(self):
        return self.breadcrumbs_items + [
            {"url": None, "label": SHOP_ADMIN_MENU_LABEL},
            {"url": reverse("wagtailsnippets_shop_regularsupporter:list"), "label": "Regular supporters"},
            {"url": "", "label": "Import"},
        ]

    def form_valid(self, form):
        rows, problems = import_rows(form.cleaned_data["rows"], form.cleaned_data["mode"])
        if "confirm" in self.request.POST and not problems:
            apply_import(rows)
            changed = sum(row.action != UNCHANGED for row in rows)
            messages.success(self.request, f"Regular supporters imported: {changed} changed.")
            return redirect("wagtailsnippets_shop_regularsupporter:list")
        # What would change, to confirm (with the file's contents)
        form = ImportForm(
            initial={"mode": form.cleaned_data["mode"], "text": form.cleaned_data["text"]}
        )
        return self.render_to_response(
            self.get_context_data(form=form, preview=rows, problems=problems)
        )
