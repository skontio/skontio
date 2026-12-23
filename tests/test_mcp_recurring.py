"""MCP: wiederkehrende Rechnungen und Ausgaben – ändern ja, ungeprüft versenden nein."""

from __future__ import annotations

import pytest

from skontio.expenses.models import RecurringExpense
from skontio.recurring.models import RecurringInvoice
from skontio.tools.registry import ToolError, call_tool


def _series(ctx, shop):
    args = {
        "name": "Webhosting",
        "start_date": "2027-01-01",
        "customer_number": shop.org.number,
        "lines": [{"item_id": shop.item.pk, "quantity": "2"}],
    }
    return call_tool(ctx, "recurring_invoice_create", args)


def test_invoice_series_is_created_listed_and_paused(ctx, shop):
    created = _series(ctx, shop)
    assert created["net_per_period"] == "160" or created["net_per_period"] == "160.00"
    assert created["auto_send"] is False and created["next_issue_date"] == "2027-01-01"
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
    args = {"name": "Server", "supplier": "Hoster", "gross_amount": "11.90", "start_date": "2027-01-05"}
    created = call_tool(ctx, "recurring_expense_create", args)
    assert created["next_due_date"] == "2027-01-05"
    call_tool(ctx, "recurring_expense_update", {"series_id": created["series_id"], "gross_amount": "14.90"})
    assert str(RecurringExpense.objects.get().gross_amount) == "14.90"
    assert len(call_tool(ctx, "recurring_expense_list", {})["series"]) == 1
    with pytest.raises(ToolError):
        call_tool(ctx, "recurring_expense_create", {**args, "name": "X", "interval_months": 2})
