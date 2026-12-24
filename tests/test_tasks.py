"""Aufgaben: noted per customer, ticked off by a time entry, listed on the invoice."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest
from django.utils import timezone

from skontio.documents.models import Document
from skontio.timetracking import services
from skontio.timetracking.models import Task, TimeEntry, TimeSettings
from skontio.tools.registry import ScopeMissing, ToolError, call_tool


def _book(shop, **kwargs):
    args = {"started_at": timezone.now(), "duration": "1:40", "description": "", "user": shop.user, **kwargs}
    return services.add_entry(shop.company, shop.org, **args)


def _task(shop, title, customer=None):
    return services.add_task(shop.company, customer or shop.org, title)


def test_one_time_entry_ticks_off_tasks_and_lists_them_on_the_invoice(shop):
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))
    done = [_task(shop, "NAS  aktualisieren"), _task(shop, "Backups prüfen")]
    waiting = _task(shop, "SSL")
    entry = _book(shop, task_ids=[t.pk for t in done], tags="NAS")
    assert entry.description == "Erledigte Aufgaben"
    assert services.open_tasks(shop.company).get() == waiting
    line = services.create_invoice(shop.company, shop.org, [entry.pk]).lines.get()
    assert line.description == "• NAS aktualisieren\n• Backups prüfen\nNAS"
    assert line.quantity == Decimal("1.75")


def test_deleting_the_time_entry_reopens_its_tasks(shop):
    task = _task(shop, "NAS")
    _book(shop, task_ids=[task.pk]).delete()
    assert services.open_tasks(shop.company).get() == task


def test_only_open_tasks_of_the_same_customer_can_be_ticked(shop):
    foreign = _task(shop, "x", shop.person)
    done = _task(shop, "y")
    _book(shop, task_ids=[done.pk])
    for task in (foreign, done):
        with pytest.raises(services.TimeError, match="nicht mehr offen"):
            _book(shop, task_ids=[task.pk])
    assert TimeEntry.objects.count() == 1
    with pytest.raises(services.TimeError, match="was zu tun"):
        _task(shop, "  ")


def test_pages(shop, client):
    client.force_login(shop.user)
    url = f"/zeiten/kunde/{shop.org.pk}/"
    client.post("/zeiten/", {"aktion": "aufgabe", "customer": shop.org.pk, "title": "NAS aktualisieren"})
    client.post(url, {"aktion": "aufgabe", "title": "Backups prüfen"})
    client.post(url, {"aktion": "aufgabe", "title": " "})
    assert Task.objects.count() == 2
    assert "Offene Aufgaben" in client.get("/zeiten/").content.decode()
    nas, backups = Task.objects.all()
    data = {"aktion": "buchen", "started_at": "2026-03-02T09:00", "duration": "1", "aufgabe": [nas.pk]}
    client.post(url, data)
    nas.refresh_from_db()
    assert nas.entry is not None and "• NAS aktualisieren" in client.get(url).content.decode()
    assert client.get(f"/zeiten/aufgabe/{backups.pk}/").status_code == 405
    assert client.post(f"/zeiten/aufgabe/{nas.pk}/").status_code == 404  # done: stays on record
    client.post(f"/zeiten/aufgabe/{backups.pk}/")
    assert Task.objects.get() == nas


def test_mcp_from_note_to_invoice_draft(ctx, shop):
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))
    number = shop.org.number
    args = {"customer_number": number, "titles": ["NAS aktualisieren", "Backups prüfen"]}
    added = call_tool(ctx, "task_add", args)["tasks"]
    again = call_tool(ctx, "task_add", args)["tasks"]
    assert [t["task_id"] for t in again] == [t["task_id"] for t in added] and Task.objects.count() == 2

    visit = {"customer_number": number, "minutes": 100, "task_ids": [added[0]["task_id"]],
             "started_at": "2026-03-02T09:00"}  # fmt: skip
    booked = call_tool(ctx, "time_book", visit)
    assert booked["billable_hours"] == "1.75" and booked["open"] is True
    with pytest.raises(ToolError, match="schon gebucht"):
        call_tool(ctx, "time_book", visit)
    assert call_tool(ctx, "task_list", {"customer_number": number})["total"] == 1
    assert call_tool(ctx, "task_list", {"include_done": True})["total"] == 2
    assert call_tool(ctx, "time_list", {})["total"] == 1

    with pytest.raises(ToolError, match="Nicht alle"):
        call_tool(ctx, "time_invoice_draft", {"customer_number": number, "entry_ids": [999999]})
    draft = call_tool(ctx, "time_invoice_draft", {"customer_number": number})
    assert draft["ai_review_required"] is True and draft["status"] == Document.Status.DRAFT
    assert call_tool(ctx, "time_list", {})["total"] == 0
    assert call_tool(ctx, "time_list", {"open_only": False, "customer_number": number})["total"] == 1
    with pytest.raises(ToolError):
        call_tool(ctx, "time_invoice_draft", {"customer_number": number})


def test_mcp_scopes_and_pseudonyms(ctx, shop):
    call_tool(ctx, "task_add", {"customer_number": shop.person.number, "titles": ["WLAN"]})
    reader = replace(ctx, scopes=frozenset({"time:read"}))
    customer = call_tool(reader, "task_list", {})["tasks"][0]["customer"]
    assert customer["pseudonymised"] and "Mustermann" not in customer["name"]
    for name in ("task_add", "time_book", "time_invoice_draft"):
        with pytest.raises(ScopeMissing):
            call_tool(reader, name, {})
    with pytest.raises(ScopeMissing):
        call_tool(replace(ctx, scopes=frozenset()), "task_list", {})
