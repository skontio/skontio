"""MCP: wiederkehrende Rechnungen und Ausgaben – ändern ja, ungeprüft versenden nein."""

from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest
from django.utils import timezone

from skontio.documents.models import Document
from skontio.documents.services import add_line, create_draft, finalize
from skontio.expenses.models import RecurringExpense
from skontio.recurring.models import RecurringInvoice
from skontio.tools.registry import ScopeMissing, ToolError, call_tool

YEAR = dt.date.today().year + 1


def _series(ctx, shop):
    args = {
        "name": "Webhosting",
        "start_date": f"{YEAR}-01-01",
        "customer_number": shop.org.number,
        "lines": [{"item_id": shop.item.pk, "quantity": "2"}],
    }
    return call_tool(ctx, "recurring_invoice_create", args)


def test_invoice_series_is_created_listed_and_paused(ctx, shop):
    created = _series(ctx, shop)
    assert created["net_per_period"] == "160" or created["net_per_period"] == "160.00"
    assert created["auto_send"] is False and created["next_issue_date"] == f"{YEAR}-01-01"
    with pytest.raises(ToolError):
        _series(ctx, shop)  # same customer and name
    assert len(call_tool(ctx, "recurring_invoice_list", {})["series"]) == 1
    paused = call_tool(ctx, "recurring_invoice_update", {"series_id": created["series_id"], "active": False})
    assert paused["active"] is False and paused["next_issue_date"] is None


def test_auto_send_series_can_only_be_paused(ctx, shop):
    pk = _series(ctx, shop)["series_id"]
    RecurringInvoice.objects.filter(pk=pk).update(auto_send=True, active=False)
    for change in ({"name": "Neu"}, {"active": True}, {"lines": [{"item_id": shop.item.pk, "quantity": "9"}]}):
        with pytest.raises(ToolError):
            call_tool(ctx, "recurring_invoice_update", {"series_id": pk, **change})
    assert call_tool(ctx, "recurring_invoice_update", {"series_id": pk, "active": False})
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_update", {"series_id": pk, "auto_send": False})


def test_rhythm_is_fixed_after_the_first_period(ctx, shop):
    pk = _series(ctx, shop)["series_id"]
    RecurringInvoice.objects.filter(pk=pk).update(generated=1)
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_update", {"series_id": pk, "interval_months": 12})


def test_expense_series(ctx, shop):
    args = {"name": "Server", "supplier": "Hoster", "gross_amount": "11.90", "start_date": f"{YEAR}-01-05"}
    created = call_tool(ctx, "recurring_expense_create", args)
    assert created["next_due_date"] == f"{YEAR}-01-05"
    call_tool(ctx, "recurring_expense_update", {"series_id": created["series_id"], "gross_amount": "14.90"})
    assert str(RecurringExpense.objects.get().gross_amount) == "14.90"
    assert len(call_tool(ctx, "recurring_expense_list", {})["series"]) == 1
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_expense_create", {**args, "name": "X", "interval_months": 2})


def test_scopes_separate_reading_from_writing(ctx, shop):
    reader = replace(ctx, scopes=frozenset({"recurring:read"}))
    assert call_tool(reader, "recurring_invoice_list", {}) == {"series": []}
    assert call_tool(reader, "recurring_expense_list", {}) == {"series": []}
    for name in ("recurring_invoice_create", "recurring_invoice_update", "recurring_expense_create"):
        with pytest.raises(ScopeMissing):
            call_tool(reader, name, {})
    with pytest.raises(ScopeMissing):
        call_tool(replace(ctx, scopes=frozenset()), "recurring_invoice_list", {})


@pytest.mark.parametrize(
    "change",
    [
        {"auto_send": True},
        {"interval_months": 2},
        {"end_date": "2026-01-01"},
        {"from_invoice_number": "RE-1"},
        {"lines": []},
        {"customer_number": "K-99999"},
        {"lines": [{"item_id": 999999, "quantity": "1"}]},
    ],
)
def test_rejected_invoice_series_leaves_nothing_behind(ctx, shop, change):
    args = {
        "name": "Webhosting",
        "start_date": f"{YEAR}-01-01",
        "customer_number": shop.org.number,
        "lines": [{"item_id": shop.item.pk, "quantity": "2"}],
        **change,
    }
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_invoice_create", args)
    assert not RecurringInvoice.objects.exists()


def test_failed_change_keeps_name_and_lines(ctx, shop):
    pk = _series(ctx, shop)["series_id"]
    shop.item.archived_at = timezone.now()
    shop.item.save()
    change = {"series_id": pk, "name": "Neu", "lines": [{"item_id": shop.item.pk, "quantity": "9"}]}
    with pytest.raises(ToolError, match="archiviert"):
        call_tool(ctx, "recurring_invoice_update", change)
    series = RecurringInvoice.objects.get()
    assert series.name == "Webhosting" and [line.quantity for line in series.lines.all()] == [2]


def test_invoice_series_changes(ctx, shop):
    pk = _series(ctx, shop)["series_id"]
    call = lambda **c: call_tool(ctx, "recurring_invoice_update", {"series_id": pk, **c})  # noqa: E731
    changed = call(end_date=f"{YEAR}-12-31", interval_months=3, lines=[{"item_id": shop.item.pk, "quantity": "5"}])
    assert (changed["end_date"], changed["interval_months"]) == (f"{YEAR}-12-31", 3)
    assert [line["quantity"] for line in changed["lines"]] in (["5"], ["5.00"], ["5.000"])
    assert call(remove_end_date=True)["end_date"] is None
    with pytest.raises(ToolError, match="vor dem Beginn"):
        call(end_date="2026-01-01")
    with pytest.raises(ToolError, match="nicht gefunden"):
        call_tool(ctx, "recurring_invoice_update", {"series_id": 999999, "active": False})
    call(active=False)
    assert call_tool(ctx, "recurring_invoice_list", {"include_inactive": False}) == {"series": []}
    assert RecurringInvoice.objects.get().auto_send is False


def test_series_from_an_existing_invoice(ctx, shop):
    draft = create_draft(shop.company, Document.Type.INVOICE, shop.org, issue_date=dt.date(2026, 3, 1),
                         service_period=(dt.date(2026, 3, 1), dt.date(2026, 3, 1)))  # fmt: skip
    add_line(draft, text="Hosting", quantity=1, unit_code="MON", unit_price=10)
    invoice = finalize(draft)
    args = {"name": "Hosting", "start_date": f"{YEAR}-01-01", "from_invoice_number": invoice.number}
    created = call_tool(ctx, "recurring_invoice_create", args)
    assert created["auto_send"] is False and len(created["lines"]) == 1
    with pytest.raises(ToolError, match="nicht gefunden"):
        call_tool(ctx, "recurring_invoice_create", {**args, "name": "X", "from_invoice_number": "RE-nix"})


def test_expense_series_limits(ctx, shop):
    args = {"name": "Server", "supplier": "Hoster", "gross_amount": "11.90", "start_date": f"{YEAR}-01-05"}
    for wrong in ({"gross_amount": "0"}, {"end_date": "2026-01-01"}):
        with pytest.raises(ToolError):
            call_tool(ctx, "recurring_expense_create", {**args, **wrong})
    pk = call_tool(ctx, "recurring_expense_create", args)["series_id"]
    call = lambda **c: call_tool(ctx, "recurring_expense_update", {"series_id": pk, **c})  # noqa: E731
    for wrong in ({"end_date": "2026-01-01"}, {"interval_months": 5}):
        with pytest.raises(ToolError):
            call(**wrong)
    with pytest.raises(ToolError, match="schon eine"):
        call_tool(ctx, "recurring_expense_create", {**args, "name": "SERVER"})
    with pytest.raises(ToolError, match="nicht gefunden"):
        call_tool(ctx, "recurring_expense_update", {"series_id": 999999, "active": False})
    assert call(interval_months=12, end_date=f"{YEAR + 1}-01-01")["interval_months"] == 12
    assert call(remove_end_date=True)["end_date"] is None
    RecurringExpense.objects.update(done=1)
    with pytest.raises(ToolError, match="nach dem ersten Termin"):
        call(start_date=f"{YEAR}-02-05")
    assert call(active=False)["next_due_date"] is None
    assert call_tool(ctx, "recurring_expense_list", {"include_inactive": False}) == {"series": []}
