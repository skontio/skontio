"""Zeiterfassung: from worked minutes to an invoice draft, each entry billed once."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from django.utils import timezone

from skontio.documents.models import Document
from skontio.projects import services
from skontio.projects.models import Project, TimeEntry


@pytest.fixture
def project(shop):
    return Project.objects.create(company=shop.company, customer=shop.org, name="Wartung", hourly_rate=Decimal("80"))


def _entry(project, minutes, day=dt.date(2026, 3, 2)):
    return TimeEntry.objects.create(project=project, day=day, minutes=minutes, description="Updates")


def test_duration_formats():
    assert services.parse_duration("1:30") == services.parse_duration("1,5") == 90
    for wrong in ("", "0", "1:75", "25", "abc", "-1"):
        with pytest.raises(services.ProjectError):
            services.parse_duration(wrong)


def test_invoice_rounds_up_and_bills_once(shop, project):
    entries = [_entry(project, 20), _entry(project, 60, dt.date(2026, 3, 5))]
    draft = services.create_invoice(project, [e.pk for e in entries], user=shop.user)
    assert draft.status == Document.Status.DRAFT and draft.customer == shop.org
    assert [line.quantity for line in draft.lines.all()] == [Decimal("0.5"), Decimal("1")]
    assert (draft.service_period_start, draft.service_period_end) == (dt.date(2026, 3, 2), dt.date(2026, 3, 5))
    with pytest.raises(services.ProjectError):
        services.create_invoice(project, [e.pk for e in entries])
    draft.delete()  # a discarded draft frees the time again
    assert services.open_entries(project).count() == 2


def test_only_one_clock_runs(shop, project):
    first = services.start_timer(project, description="a", user=shop.user)
    second = services.start_timer(project, description="b", user=shop.user)
    first.refresh_from_db()
    assert first.started_at is None and first.minutes == 1
    services.stop_timer(second, now=timezone.now() + dt.timedelta(days=3))
    assert second.minutes == services.MAX_MINUTES


def test_pages(shop, project, client):
    client.force_login(shop.user)
    url = f"/projekte/{project.pk}/"
    client.post(
        url, {"aktion": "eintragen", "day": "2026-03-02", "duration": "1:00", "description": "x", "billable": "1"}
    )
    client.post(url, {"aktion": "start", "description": "läuft"})
    assert "Die Uhr läuft" in client.get(url).content.decode()
    client.post(url, {"aktion": "stop"})
    for page in ("/projekte/", "/projekte/neu/", url, url + "bearbeiten/"):
        assert client.get(page).status_code == 200
    ids = list(TimeEntry.objects.values_list("pk", flat=True))
    response = client.post(url, {"aktion": "abrechnen", "eintrag": ids})
    assert response["Location"].startswith("/dokumente/")
    assert client.get(url).status_code == 200
