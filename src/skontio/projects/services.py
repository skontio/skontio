"""Time tracking and the step from worked time to an invoice draft. Finalizing stays with the user."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from skontio.audit.services import record
from skontio.documents.models import Document
from skontio.documents.services import add_line, create_draft
from skontio.projects.models import Project, TimeEntry
from skontio.tax.engine import TaxTreatment

MAX_MINUTES = 24 * 60


class ProjectError(ValueError):
    pass


def parse_duration(value: str) -> int:
    """ "1:30", "1,5" or "1.5" (hours) → minutes."""
    value = value.strip()
    try:
        if ":" in value:
            hours, minutes = value.split(":")
            if not 0 <= int(minutes) < 60 or int(hours) < 0:
                raise ValueError
            total = int(hours) * 60 + int(minutes)
        else:
            total = round(Decimal(value.replace(",", ".")) * 60)
    except (ValueError, ArithmeticError) as exc:
        raise ProjectError("Dauer bitte als 1:30 oder 1,5 (Stunden) angeben") from exc
    if not 0 < total <= MAX_MINUTES:
        raise ProjectError("Die Dauer muss zwischen 1 Minute und 24 Stunden liegen")
    return total


def billed_minutes(entry: TimeEntry) -> int:
    step = entry.project.rounding_minutes
    return -(-entry.minutes // step) * step


def hours(minutes: int) -> Decimal:
    return (Decimal(minutes) / 60).quantize(Decimal("0.0001"))


def open_entries(project: Project):
    """Billable, finished and not yet on any document."""
    return project.entries.filter(billable=True, document__isnull=True, started_at__isnull=True)


def running(company, user) -> TimeEntry | None:
    return (
        TimeEntry.objects.filter(project__company=company, created_by=user, started_at__isnull=False)
        .select_related("project")
        .first()
    )


@transaction.atomic
def start_timer(project: Project, *, description: str, user) -> TimeEntry:
    if project.closed:
        raise ProjectError("Das Projekt ist abgeschlossen")
    if other := running(project.company, user):
        stop_timer(other)  # one clock per person
    return TimeEntry.objects.create(
        project=project,
        day=timezone.localdate(),
        description=description.strip()[:300] or project.name,
        started_at=timezone.now(),
        created_by=user,
    )


def stop_timer(entry: TimeEntry, *, now: dt.datetime | None = None) -> TimeEntry:
    if entry.started_at is None:
        return entry
    seconds = ((now or timezone.now()) - entry.started_at).total_seconds()
    # a forgotten clock is capped at a day; the entry can be corrected afterwards
    entry.minutes = min(max(1, -int(-seconds // 60)), MAX_MINUTES)
    entry.started_at = None
    entry.save(update_fields=["minutes", "started_at"])
    return entry


@transaction.atomic
def create_invoice(project: Project, entry_ids, *, user=None) -> Document:
    """One line per entry; the entries are locked so a double click cannot bill them twice."""
    entries = list(open_entries(project).select_for_update().filter(pk__in=list(entry_ids)).order_by("day", "pk"))
    if not entries:
        raise ProjectError("Bitte mindestens einen offenen Eintrag auswählen")
    for entry in entries:
        entry.project = project
    draft = create_draft(
        project.company,
        Document.Type.INVOICE,
        project.customer,
        issue_date=timezone.localdate(),
        service_period=(entries[0].day, entries[-1].day),
        created_by=user,
    )
    for entry in entries:
        add_line(
            draft,
            text=f"{entry.day:%d.%m.%Y}: {entry.description}"[:300],
            quantity=hours(billed_minutes(entry)),
            unit_code="HUR",
            unit_price=project.hourly_rate,
            tax_treatment=TaxTreatment(project.tax_treatment),
        )
    TimeEntry.objects.filter(pk__in=[e.pk for e in entries]).update(document=draft)
    record("project.invoice", actor=user, company=project.company, entity="document", entity_id=draft.pk,
           data={"project": project.pk, "entries": len(entries)})  # fmt: skip
    return draft


def releasable(entry: TimeEntry) -> bool:
    """Back to "open" – only while the invoice is a draft or after it was cancelled."""
    document = entry.document
    if document is None:
        return False
    if document.status == Document.Status.DRAFT:
        return True
    return document.children.filter(doc_type=Document.Type.CANCELLATION, status=Document.Status.FINALIZED).exists()
