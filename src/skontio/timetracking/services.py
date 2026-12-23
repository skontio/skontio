"""Time per customer and the step to an invoice draft. Finalizing stays with the user."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from skontio.audit.services import record
from skontio.documents.models import Document
from skontio.documents.services import add_line, create_draft
from skontio.timetracking.models import TimeEntry, TimeSettings

MAX_MINUTES = 24 * 60


class TimeError(ValueError):
    pass


def parse_duration(value: str) -> int:
    """ "1:30", "1,5" or "1.5" (hours) → minutes."""
    value = value.strip()
    try:
        if ":" in value:
            hours_, minutes = value.split(":")
            if not 0 <= int(minutes) < 60 or int(hours_) < 0:
                raise ValueError
            total = int(hours_) * 60 + int(minutes)
        else:
            total = round(Decimal(value.replace(",", ".")) * 60)
    except (ValueError, ArithmeticError) as exc:
        raise TimeError("Dauer bitte als 1:30 oder 1,5 (Stunden) angeben") from exc
    if not 0 < total <= MAX_MINUTES:
        raise TimeError("Die Dauer muss zwischen 1 Minute und 24 Stunden liegen")
    return total


def parse_tags(value: str) -> list[str]:
    tags = {}
    for tag in value.split(","):
        if tag := tag.strip()[:40]:
            tags.setdefault(tag.lower(), tag)
    return list(tags.values())[:10]


def used_tags(company) -> list[str]:
    """Suggestions for the input field: tags of the latest entries."""
    recent = TimeEntry.objects.filter(company=company).values_list("tags", flat=True)[:300]
    return sorted({tag for tags in recent for tag in tags}, key=str.lower)


def billed_minutes(minutes: int, step: int) -> int:
    return -(-minutes // step) * step


def hours(minutes: int) -> Decimal:
    return (Decimal(minutes) / 60).quantize(Decimal("0.0001"))


def add_entry(company, customer, *, started_at, duration: str, description: str, tags: str = "", user=None):
    if customer.company_id != company.pk:
        raise TimeError("Der Kunde gehört nicht zu dieser Firma")
    description = description.strip()[:300]
    if not description:
        raise TimeError("Bitte angeben, was getan wurde")
    return TimeEntry.objects.create(
        company=company,
        customer=customer,
        started_at=started_at,
        minutes=parse_duration(duration),
        description=description,
        tags=parse_tags(tags),
        created_by=user,
    )


def open_entries(company):
    return TimeEntry.objects.filter(company=company, document__isnull=True)


@transaction.atomic
def create_invoice(company, customer, entry_ids, *, user=None) -> Document:
    """One line per entry; the entries are locked so a double click cannot bill them twice."""
    rate = TimeSettings.objects.filter(company=company).first()
    if rate is None:
        raise TimeError("Bitte zuerst deinen Stundensatz speichern")
    entries = list(
        open_entries(company)
        .select_for_update()
        .filter(customer=customer, pk__in=list(entry_ids))
        .order_by("started_at", "pk")
    )
    if not entries:
        raise TimeError("Bitte mindestens einen offenen Eintrag auswählen")
    days = [timezone.localtime(e.started_at).date() for e in entries]
    draft = create_draft(
        company,
        Document.Type.INVOICE,
        customer,
        issue_date=timezone.localdate(),
        service_period=(days[0], days[-1]),
        created_by=user,
    )
    for entry in entries:
        add_line(
            draft,
            text=f"{timezone.localtime(entry.started_at):%d.%m.%Y %H:%M} · {entry.description}"[:300],
            description=", ".join(entry.tags),
            quantity=hours(billed_minutes(entry.minutes, rate.rounding_minutes)),
            unit_code="HUR",
            unit_price=rate.hourly_rate,
        )
    TimeEntry.objects.filter(pk__in=[e.pk for e in entries]).update(document=draft)
    record("time.invoice", actor=user, company=company, entity="document", entity_id=draft.pk,
           data={"entries": len(entries), "from": days[0].isoformat(), "to": days[-1].isoformat()})  # fmt: skip
    return draft


def releasable(entry: TimeEntry) -> bool:
    """Back to "open" – only while the invoice is a draft or after it was cancelled."""
    document = entry.document
    if document is None:
        return False
    if document.status == Document.Status.DRAFT:
        return True
    return document.children.filter(doc_type=Document.Type.CANCELLATION, status=Document.Status.FINALIZED).exists()


def now_minute() -> dt.datetime:
    return timezone.localtime().replace(second=0, microsecond=0, tzinfo=None)
