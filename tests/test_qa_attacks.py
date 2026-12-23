"""QA: hostile and careless input against time tracking and the recurring MCP tools (0.8).

Every test states what a robust system does; it does not document current behaviour.
"""

from __future__ import annotations

import datetime as dt
import time
from decimal import Decimal

import pytest
from django.utils import timezone

from skontio.documents.models import Document
from skontio.documents.services import DocumentError, add_line, create_draft, finalize, replace_lines
from skontio.expenses.models import RecurringExpense
from skontio.recurring.models import RecurringInvoice
from skontio.recurring.services import due
from skontio.timetracking import services
from skontio.timetracking.models import TimeEntry, TimeSettings
from skontio.tools.registry import ToolError, call_tool

HUGE = "9" * 30

YEAR = dt.date.today().year + 1


@pytest.fixture
def web(shop, client):
    client.force_login(shop.user)
    client.raise_request_exception = False  # an attacker sees the 500, not our traceback
    return client


@pytest.fixture
def rate(shop):
    return TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))


def _book(web, shop, **change):
    data = {"customer": shop.org.pk, "started_at": "2026-03-02T09:00", "duration": "1", "description": "x", **change}
    return web.post("/zeiten/", data)


def _entry(shop, **change):
    args = {"started_at": timezone.now(), "duration": "1", "description": "Arbeit", **change}
    return services.add_entry(shop.company, shop.org, **args)


# --- time tracking: crashing the server --------------------------------------------------------


@pytest.mark.parametrize("value", ["²", "①", HUGE, "1 OR 1=1", "-1", "1.5"])
def test_hostile_customer_id_is_refused(web, shop, value):
    assert _book(web, shop, customer=value).status_code < 500
    assert not TimeEntry.objects.exists()


@pytest.mark.parametrize("value", ["²", HUGE, "-1", "' --"])
def test_hostile_entry_id_when_billing(web, shop, rate, value):
    url = f"/zeiten/kunde/{shop.org.pk}/"
    assert web.post(url, {"aktion": "abrechnen", "eintrag": [value]}).status_code < 500
    assert not Document.objects.exists()


@pytest.mark.parametrize("value", ["0001-01-01T00:00", "9999-12-31T23:59", "2026-02-30T10:00", "x" * 10000])
def test_hostile_timestamp(web, shop, value):
    assert _book(web, shop, started_at=value).status_code < 500
    assert web.get("/zeiten/").status_code == 200
    assert web.get(f"/zeiten/kunde/{shop.org.pk}/").status_code == 200


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "sNaN", "1e99999", "1e999999999", "9" * 5000, "1:" * 500])
def test_hostile_duration_is_rejected_quickly(shop, value):
    started = time.monotonic()
    with pytest.raises(services.TimeError):
        services.parse_duration(value)
    assert time.monotonic() - started < 1


@pytest.mark.parametrize("value", ["-0:30", "1_0:00", "+1:30", "1: 30", "١:٣٠"])
def test_ambiguous_duration_is_rejected(value):
    with pytest.raises(services.TimeError):
        services.parse_duration(value)


@pytest.mark.parametrize("field", ["description", "tags"])
@pytest.mark.parametrize("char", ["\x00", "\x01", "\x0b", "\x1b", "￾"])
def test_control_characters_never_reach_an_invoice(shop, rate, field, char):
    entry = _entry(shop, **{field: f"vor{char}nach"})
    stored = entry.description + "".join(entry.tags)
    assert char not in stored


def test_pasted_control_character_does_not_block_finalizing(shop, rate):
    entry = _entry(shop, description="Zeile\x0bZwei")
    draft = services.create_invoice(shop.company, shop.org, [entry.pk])
    assert finalize(draft).number


def test_html_is_escaped(web, shop, rate):
    _entry(shop, description="<script>alert(1)</script>", tags='"><img src=x onerror=alert(1)>')
    page = web.get(f"/zeiten/kunde/{shop.org.pk}/").content.decode()
    assert "<script>alert" not in page and "<img src=x" not in page


# --- time tracking: money ----------------------------------------------------------------------


@pytest.mark.parametrize("value", ["0", "-80", "99999999999", "nan", "1e9"])
def test_nonsense_hourly_rate_is_not_saved(web, shop, value):
    data = {"aktion": "einstellungen", "hourly_rate": value, "rounding_minutes": "15"}
    assert web.post("/zeiten/", data).status_code < 500
    assert not TimeSettings.objects.exists()


@pytest.mark.parametrize("value", ["0", "-15", "7", "100000"])
def test_nonsense_rounding_is_not_saved(web, shop, value):
    data = {"aktion": "einstellungen", "hourly_rate": "80", "rounding_minutes": value}
    assert web.post("/zeiten/", data).status_code < 500
    assert not TimeSettings.objects.exists()


def test_largest_allowed_rate_does_not_crash_billing(web, shop):
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("99999999.99"))
    entry = _entry(shop, duration="24")
    url = f"/zeiten/kunde/{shop.org.pk}/"
    assert web.post(url, {"aktion": "abrechnen", "eintrag": [entry.pk]}).status_code < 500


def test_releasing_an_entry_of_a_draft_cannot_bill_it_twice(web, shop, rate):
    entry = _entry(shop)
    first = services.create_invoice(shop.company, shop.org, [entry.pk])
    web.post(f"/zeiten/{entry.pk}/", {"aktion": "freigeben"})
    services.create_invoice(shop.company, shop.org, [entry.pk])
    assert not first.lines.exists(), "the old draft still charges for the same hour"


def test_removing_a_line_from_the_draft_does_not_lose_the_time(web, shop, rate):
    keep, removed = _entry(shop, description="bleibt"), _entry(shop, description="raus")
    draft = services.create_invoice(shop.company, shop.org, [keep.pk, removed.pk])
    line = draft.lines.get(text__endswith="raus")
    web.post(f"/dokumente/{draft.pk}/positionen/{line.pk}/entfernen/")
    if draft.lines.count() != 1:
        pytest.skip("line removal URL differs")
    finalize(draft)
    removed.refresh_from_db()
    assert removed.document is None, "never invoiced, but counted as billed"


@pytest.mark.parametrize("how", ["supplier", "archived"])
def test_no_time_on_contacts_the_form_does_not_offer(web, shop, how):
    if how == "supplier":
        shop.org.role = "supplier"
    else:
        shop.org.archived_at = timezone.now()
    shop.org.save()
    data = {"started_at": "2026-03-02T09:00", "duration": "1", "description": "x", "aktion": "buchen"}
    assert web.post(f"/zeiten/kunde/{shop.org.pk}/", data).status_code < 500
    assert not TimeEntry.objects.exists()


# --- MCP: recurring series ----------------------------------------------------------------------


def _invoice_args(shop, **change):
    line = {"item_id": shop.item.pk, "quantity": "1"}
    return {"name": "Abo", "start_date": f"{YEAR}-01-01", "customer_number": shop.org.number, "lines": [line], **change}


def _expense_args(**change):
    return {"name": "Server", "supplier": "Hoster", "gross_amount": "10", "start_date": f"{YEAR}-01-01", **change}


@pytest.mark.parametrize("name", ["recurring_invoice_update", "recurring_expense_update"])
def test_gigantic_series_id_is_a_tool_error(ctx, name):
    with pytest.raises(ToolError):
        call_tool(ctx, name, {"series_id": 10**30, "active": False})


@pytest.mark.parametrize("start", ["9999-12-01", "9999-12-31", "0001-01-01"])
def test_extreme_start_date_cannot_poison_lists_or_scheduler(ctx, shop, start):
    for tool_name, args in (
        ("recurring_invoice_create", _invoice_args(shop, start_date=start, interval_months=12)),
        ("recurring_expense_create", _expense_args(start_date=start, interval_months=12)),
    ):
        try:
            call_tool(ctx, tool_name, args)
        except ToolError:
            pass
    call_tool(ctx, "recurring_invoice_list", {})
    call_tool(ctx, "recurring_expense_list", {})
    due(shop.company, timezone.localdate())


def test_a_start_date_decades_ago_is_refused(ctx, shop):
    """Otherwise the scheduler creates one draft per month since then."""
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_create", _invoice_args(shop, start_date="1990-01-01"))


@pytest.mark.parametrize(
    "line",
    [
        {"quantity": "1e30"},
        {"quantity": "-1"},
        {"quantity": "nan"},
        {"discount_percent": "101"},
        {"quantity": "999999999", "unit_price": "99999999", "text": "x", "unit": "HUR", "item_id": None},
    ],
)
def test_hostile_line_values(ctx, shop, line):
    values = {"item_id": shop.item.pk, "quantity": "1", **line}
    values = {k: v for k, v in values.items() if v is not None}
    try:
        call_tool(ctx, "recurring_invoice_create", _invoice_args(shop, lines=[values]))
    except ToolError:
        assert not RecurringInvoice.objects.exists()
        return
    series = call_tool(ctx, "recurring_invoice_list", {})["series"][0]
    assert 0 <= Decimal(series["net_per_period"]) < Decimal("10000000000")


@pytest.mark.parametrize("name", ["   ", "\x00", "a\x0bb"])
def test_unusable_series_name_is_refused(ctx, shop, name):
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_create", _invoice_args(shop, name=name))


def test_renaming_cannot_create_a_duplicate_invoice_series(ctx, shop):
    call_tool(ctx, "recurring_invoice_create", _invoice_args(shop))
    other = call_tool(ctx, "recurring_invoice_create", _invoice_args(shop, name="Zweites"))
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_update", {"series_id": other["series_id"], "name": "abo"})


def test_renaming_cannot_create_a_duplicate_expense_series(ctx):
    call_tool(ctx, "recurring_expense_create", _expense_args())
    other = call_tool(ctx, "recurring_expense_create", _expense_args(name="Zweites"))
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_expense_update", {"series_id": other["series_id"], "name": "SERVER"})


def test_no_series_for_an_archived_customer(ctx, shop):
    shop.org.archived_at = timezone.now()
    shop.org.save()
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_create", _invoice_args(shop))


@pytest.mark.parametrize("extra", [{"customer_number": "K-99999"}, {"lines": []}, {"intro_text": "Neu"}])
def test_arguments_are_not_silently_ignored(ctx, shop, extra):
    draft = call_tool(ctx, "recurring_invoice_create", _invoice_args(shop))
    assert draft
    series = RecurringInvoice.objects.get()
    source = create_draft(shop.company, Document.Type.INVOICE, shop.org, issue_date=dt.date(2026, 3, 1),
                          service_period=(dt.date(2026, 3, 1), dt.date(2026, 3, 1)))  # fmt: skip
    add_line(source, text="x", quantity=1, unit_code="HUR", unit_price=1)
    number = finalize(source).number
    args = {"name": "Kopie", "start_date": f"{YEAR}-01-01", "from_invoice_number": number, **extra}
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_create", args)
    assert RecurringInvoice.objects.get() == series


def test_expense_cannot_end_before_the_next_open_period_silently(ctx):
    pk = call_tool(ctx, "recurring_expense_create", _expense_args())["series_id"]
    RecurringExpense.objects.filter(pk=pk).update(done=6)
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_expense_update", {"series_id": pk, "end_date": f"{YEAR}-02-01"})


def test_rewriting_all_lines_of_a_time_draft_is_refused(shop, rate):
    entry = _entry(shop)
    draft = services.create_invoice(shop.company, shop.org, [entry.pk])
    with pytest.raises(DocumentError):
        replace_lines(draft, [{"text": "Pauschal", "quantity": 1, "unit_code": "HUR", "unit_price": 1}])
    draft.delete()
    entry.refresh_from_db()
    assert entry.document is None and entry.line is None
