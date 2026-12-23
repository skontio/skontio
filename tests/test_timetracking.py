"""Zeiterfassung: time per customer to an invoice draft, each entry billed once."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from django.utils import timezone

from skontio.documents.models import Document
from skontio.timetracking import services
from skontio.timetracking.models import TimeEntry, TimeSettings


def _entry(shop, duration, day=2, customer=None):
    when = timezone.make_aware(dt.datetime(2026, 3, day, 14, 30))
    return services.add_entry(
        shop.company, customer or shop.org, started_at=when, duration=duration, description="Updates",
        tags="NAS, nas, Backup", user=shop.user,
    )  # fmt: skip


def test_duration_formats():
    assert services.parse_duration("1:30") == services.parse_duration("1,5") == 90
    for wrong in ("", "0", "1:75", "25", "abc", "-1"):
        with pytest.raises(services.TimeError):
            services.parse_duration(wrong)


def test_invoice_uses_rate_rounding_timestamp_and_tags(shop):
    entries = [_entry(shop, "0:20"), _entry(shop, "1", 5)]
    foreign = _entry(shop, "1", customer=shop.person)
    ids = [e.pk for e in entries] + [foreign.pk]
    with pytest.raises(services.TimeError):
        services.create_invoice(shop.company, shop.org, ids)  # no hourly rate yet
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))
    draft = services.create_invoice(shop.company, shop.org, ids, user=shop.user)
    lines = list(draft.lines.all())
    assert [line.quantity for line in lines] == [Decimal("0.5"), Decimal("1")]
    assert lines[0].text == "02.03.2026 14:30 · Updates" and lines[0].description == "NAS, Backup"
    assert draft.status == Document.Status.DRAFT and draft.service_period_end == dt.date(2026, 3, 5)
    assert services.open_entries(shop.company).get() == foreign
    with pytest.raises(services.TimeError):
        services.create_invoice(shop.company, shop.org, ids)
    draft.delete()  # a discarded draft frees the time again
    assert services.open_entries(shop.company).count() == 3


def test_pages(shop, client):
    client.force_login(shop.user)
    client.post("/zeiten/", {"aktion": "einstellungen", "hourly_rate": "80", "rounding_minutes": "15"})
    data = {"customer": shop.org.pk, "started_at": "2026-03-02T09:00", "duration": "1:00", "description": "x",
            "tags": "WLAN", "aktion": "buchen"}  # fmt: skip
    client.post("/zeiten/", data)
    assert "80,00" in client.get("/zeiten/").content.decode()
    url = f"/zeiten/kunde/{shop.org.pk}/"
    assert "WLAN" in client.get(url + "?tag=WLAN").content.decode()
    response = client.post(url, {"aktion": "abrechnen", "eintrag": [TimeEntry.objects.get().pk]})
    assert response["Location"].startswith("/dokumente/")
    assert client.get(url).status_code == 200
