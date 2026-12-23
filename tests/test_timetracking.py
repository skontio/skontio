"""Zeiterfassung: time per customer to an invoice draft, each entry billed once."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.utils import timezone

from skontio.crm.models import Customer
from skontio.documents.models import Document
from skontio.documents.services import cancel_invoice, finalize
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


@pytest.mark.parametrize(
    ("minutes", "step", "billed"), [(1, 15, 15), (15, 15, 15), (16, 15, 30), (7, 1, 7), (61, 60, 120)]
)
def test_rounding_is_always_up_to_the_next_step(minutes, step, billed):
    assert services.billed_minutes(minutes, step) == billed


def test_entry_needs_description_and_own_company(shop):
    args = {"started_at": timezone.now(), "duration": "1", "description": "  "}
    with pytest.raises(services.TimeError, match="was getan"):
        services.add_entry(shop.company, shop.org, **args)
    other = SimpleNamespace(company_id=shop.company.pk + 1)
    with pytest.raises(services.TimeError, match="nicht zu dieser Firma"):
        services.add_entry(shop.company, other, **{**args, "description": "x"})
    assert not TimeEntry.objects.exists()


def test_tags_are_limited(shop):
    assert services.parse_tags(" , ,") == []
    assert len(services.parse_tags(",".join(f"t{i}" for i in range(30)))) == 10
    assert services.parse_tags("x" * 90) == ["x" * 40]
    _entry(shop, "1")
    assert services.used_tags(shop.company) == ["Backup", "NAS"]


def test_billed_time_is_released_only_for_drafts_and_cancelled_invoices(shop):
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))
    entry = _entry(shop, "1")
    assert not services.releasable(entry)  # still open
    draft = services.create_invoice(shop.company, shop.org, [entry.pk])
    entry.refresh_from_db()
    assert services.releasable(entry)
    invoice = finalize(draft)
    entry.refresh_from_db()
    assert not services.releasable(entry)
    cancel_invoice(invoice, issue_date=timezone.localdate(), reason="Test")
    entry.refresh_from_db()
    assert services.releasable(entry)


def test_change_entry_page(shop, client):
    client.force_login(shop.user)
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))
    entry, billed = _entry(shop, "1"), _entry(shop, "1", 3)
    finalize(services.create_invoice(shop.company, shop.org, [billed.pk]))
    assert client.get(f"/zeiten/{entry.pk}/").status_code == 405
    for pk, action in ((billed.pk, "loeschen"), (billed.pk, "freigeben"), (entry.pk, "unsinn")):
        client.post(f"/zeiten/{pk}/", {"aktion": action})
    assert TimeEntry.objects.count() == 2
    assert TimeEntry.objects.get(pk=billed.pk).document is not None
    client.post(f"/zeiten/{entry.pk}/", {"aktion": "loeschen"})
    assert TimeEntry.objects.get() == billed
    assert client.post("/zeiten/999999/", {"aktion": "loeschen"}).status_code == 404


def test_release_on_the_page_reopens_a_draft_entry(shop, client):
    client.force_login(shop.user)
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))
    entry = _entry(shop, "1")
    services.create_invoice(shop.company, shop.org, [entry.pk])
    url = f"/zeiten/kunde/{shop.org.pk}/"
    assert "Rechnungsentwurf erstellen" not in client.get(url).content.decode()  # nothing open
    client.post(f"/zeiten/{entry.pk}/", {"aktion": "freigeben"})
    assert "Rechnungsentwurf erstellen" in client.get(url).content.decode()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"customer": ""}, "Kunden wählen"),
        ({"customer": "999999"}, "Kunden wählen"),
        ({"started_at": "gestern"}, "Datum und Uhrzeit"),
        ({"duration": "viel"}, "Dauer bitte"),
        ({"description": ""}, "was getan wurde"),
    ],
)
def test_wrong_input_books_nothing(shop, client, change, message):
    client.force_login(shop.user)
    data = {"customer": shop.org.pk, "started_at": "2026-03-02T09:00", "duration": "1", "description": "x", **change}
    assert message in client.post("/zeiten/", data, follow=True).content.decode()
    assert not TimeEntry.objects.exists()


def test_billing_without_selection_or_rate_and_invalid_rate(shop, client):
    client.force_login(shop.user)
    entry = _entry(shop, "1")
    url = f"/zeiten/kunde/{shop.org.pk}/"
    data = {"aktion": "abrechnen", "eintrag": [entry.pk, "abc"]}
    assert "Stundensatz speichern" in client.post(url, data, follow=True).content.decode()
    client.post("/zeiten/", {"aktion": "einstellungen", "hourly_rate": "abc", "rounding_minutes": "15"})
    assert not TimeSettings.objects.exists()
    TimeSettings.objects.create(company=shop.company, hourly_rate=Decimal("80"))
    page = client.post(url, {"aktion": "abrechnen"}, follow=True).content.decode()
    assert "mindestens einen offenen Eintrag" in page
    assert not Document.objects.exists()


def test_suppliers_and_archived_customers_are_not_offered(shop, client):
    client.force_login(shop.user)
    shop.person.archived_at = timezone.now()
    shop.person.save()
    shop.org.role = Customer.Role.SUPPLIER
    shop.org.save()
    page = client.get("/zeiten/").content.decode()
    assert "Kunde GmbH" not in page and "Erika Mustermann" not in page


@pytest.mark.parametrize("url", ["/zeiten/", "/zeiten/kunde/1/"])
def test_pages_need_a_login(db, client, url):
    response = client.get(url)
    assert response.status_code == 302 and "login" in response["Location"]
