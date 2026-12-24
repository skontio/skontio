"""Time per customer and the step to an invoice draft. Finalizing stays with the user."""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from skontio.audit.services import record
from skontio.core.text import xml_safe
from skontio.crm.services import CUSTOMER_ROLES
from skontio.documents.models import Document
from skontio.documents.services import add_line, create_draft
from skontio.timetracking.models import Task, TimeEntry, TimeSettings

MAX_MINUTES = 24 * 60
EARLIEST = dt.date(2000, 1, 1)
CLOCK = re.compile(r"(\d{1,2}):([0-5]?\d)", re.ASCII)
HOURS = re.compile(r"\d{1,2}([.,]\d+)?|[.,]\d+", re.ASCII)


class TimeError(ValueError):
    pass


def parse_duration(value: str) -> int:
    """ "1:30", "1,5" or "1.5" (hours) → minutes."""
    value = value.strip()
    if match := CLOCK.fullmatch(value):
        total = int(match[1]) * 60 + int(match[2])
    elif HOURS.fullmatch(value):
        total = round(Decimal(value.replace(",", ".")) * 60)
    else:
        raise TimeError("Dauer bitte als 1:30 oder 1,5 (Stunden) angeben")
    if not 0 < total <= MAX_MINUTES:
        raise TimeError("Die Dauer muss zwischen 1 Minute und 24 Stunden liegen")
    return total


def parse_tags(value: str) -> list[str]:
    tags = {}
    for tag in xml_safe(value).split(","):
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


def _check_customer(company, customer) -> None:
    if customer.company_id != company.pk:
        raise TimeError("Der Kunde gehört nicht zu dieser Firma")
    if customer.role not in CUSTOMER_ROLES or customer.archived_at is not None:
        raise TimeError("Zeiten und Aufgaben gibt es nur für aktive Kunden")


def open_tasks(company):
    return Task.objects.filter(company=company, entry__isnull=True)


def add_task(company, customer, title: str, *, user=None) -> Task:
    _check_customer(company, customer)
    title = " ".join(xml_safe(title).split())[:200]
    if not title:
        raise TimeError("Bitte angeben, was zu tun ist")
    return Task.objects.create(company=company, customer=customer, title=title, created_by=user)


@transaction.atomic
def add_entry(
    company, customer, *, started_at, duration: str, description: str, tags: str = "", task_ids=(), user=None
):
    """``task_ids`` are the open tasks done in this time; with them the description may stay empty."""
    _check_customer(company, customer)
    if not EARLIEST <= started_at.date() <= timezone.localdate() + dt.timedelta(days=366):
        raise TimeError("Bitte ein Datum ab 2000 und höchstens ein Jahr im Voraus angeben")
    wanted = set(task_ids)
    tasks = list(open_tasks(company).select_for_update().filter(customer=customer, pk__in=wanted))
    if len(tasks) != len(wanted):
        raise TimeError("Eine der Aufgaben ist nicht mehr offen – bitte die Seite neu laden")
    description = xml_safe(description).strip()[:300] or ("Erledigte Aufgaben" if tasks else "")
    if not description:
        raise TimeError("Bitte angeben, was getan wurde")
    entry = TimeEntry.objects.create(
        company=company,
        customer=customer,
        started_at=started_at,
        minutes=parse_duration(duration),
        description=description,
        tags=parse_tags(tags),
        created_by=user,
    )
    Task.objects.filter(pk__in=[task.pk for task in tasks]).update(entry=entry)
    return entry


def open_entries(company):
    return TimeEntry.objects.filter(company=company, document__isnull=True)


@transaction.atomic
def create_invoice(company, customer, entry_ids, *, user=None, origin=Document.Origin.UI) -> Document:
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
        origin=origin,
        created_by=user,
    )
    for entry in entries:
        entry.line = add_line(
            draft,
            text=f"{timezone.localtime(entry.started_at):%d.%m.%Y %H:%M} · {entry.description}"[:300],
            description=_line_description(entry),
            quantity=hours(billed_minutes(entry.minutes, rate.rounding_minutes)),
            unit_code="HUR",
            unit_price=rate.hourly_rate,
        )
    for entry in entries:
        entry.document = draft
    TimeEntry.objects.bulk_update(entries, ["document", "line"])
    record("time.invoice", actor=user, company=company, entity="document", entity_id=draft.pk,
           data={"entries": len(entries), "from": days[0].isoformat(), "to": days[-1].isoformat()})  # fmt: skip
    return draft


def _line_description(entry: TimeEntry) -> str:
    """The tasks done, as a list on the invoice, followed by the tags."""
    parts = [f"• {task.title}" for task in entry.tasks.all()]
    if entry.tags:
        parts.append(", ".join(entry.tags))
    return "\n".join(parts)


def releasable(entry: TimeEntry) -> bool:
    """Back to "open" – only while the invoice is a draft or after it was cancelled."""
    document = entry.document
    if document is None:
        return False
    if document.status == Document.Status.DRAFT:
        return True
    return _cancelled(document) and not _charged_again(document)


def _cancelled(document: Document) -> bool:
    return document.children.filter(doc_type=Document.Type.CANCELLATION, status=Document.Status.FINALIZED).exists()


def _charged_again(document: Document) -> bool:
    """A correction (``replaces``) carries the same hours; as long as one of them stands, they stay billed."""
    return any(not _cancelled(r) or _charged_again(r) for r in document.replaced_by.all())


def release(entry: TimeEntry) -> None:
    """Back to "open". On a draft the position goes too, otherwise the hour would be charged twice."""
    if entry.document.status == Document.Status.DRAFT and entry.line is not None:
        entry.line.delete()
    entry.document = entry.line = None
    entry.save(update_fields=["document", "line"])


def now_minute() -> dt.datetime:
    return timezone.localtime().replace(second=0, microsecond=0, tzinfo=None)
