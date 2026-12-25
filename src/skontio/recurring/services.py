"""Wiederkehrende Rechnungen: one invoice *draft* per period with the period as Leistungszeitraum.

Periods are counted from ``start_date`` (no drift through short months). Billing in advance creates
the draft on the first day of the period, otherwise on the day after it ends. Missed periods are
caught up one by one. ``RecurringRun`` is unique per period, so a double click or two cron runs at
the same time never create the same period twice. Finalizing and sending stay with a person unless the
recurring invoice has ``auto_send``: then the scheduled run finalizes and mails each new draft (see ``deliver``).
"""

from __future__ import annotations

import calendar
import datetime as dt
import logging
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from skontio.attachments.services import standard_files
from skontio.audit.services import record
from skontio.core.alerts import notify_admins
from skontio.documents.models import INVOICE_TYPES, Document
from skontio.documents.services import DocumentError, add_line, create_draft, finalize
from skontio.mail.models import MailLog
from skontio.mail.services import MailError, default_message, send_document
from skontio.payments.services import open_amount
from skontio.recurring.models import RecurringInvoice, RecurringLine, RecurringRun
from skontio.tax.engine import TaxTreatment

log = logging.getLogger(__name__)
RETRY_DAYS = 7
STALE_CLAIM = dt.timedelta(hours=1)  # a delivery claimed longer ago died with its process

MAX_CATCH_UP = 24  # never create more than two years of drafts in one go


class RecurringError(ValueError):
    pass


def add_months(day: dt.date, months: int) -> dt.date:
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    return dt.date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def period(recurring: RecurringInvoice, index: int) -> tuple[dt.date, dt.date]:
    start = add_months(recurring.start_date, index * recurring.interval)
    end = add_months(recurring.start_date, (index + 1) * recurring.interval) - dt.timedelta(days=1)
    return start, end


def issue_date_for(recurring: RecurringInvoice, index: int) -> dt.date:
    start, end = period(recurring, index)
    if recurring.end_date and end > recurring.end_date:
        end = recurring.end_date
    return start if recurring.in_advance else end + dt.timedelta(days=1)


def next_issue_date(recurring: RecurringInvoice) -> dt.date | None:
    """When the next draft is due, or None when the contract is paused or has ended."""
    try:
        start, _ = period(recurring, recurring.generated)
        if not recurring.active or (recurring.end_date and start > recurring.end_date):
            return None
        return issue_date_for(recurring, recurring.generated)
    except (ValueError, OverflowError):  # a start date at the edge of the calendar
        return None


def due(company, today: dt.date) -> list[RecurringInvoice]:
    found = []
    for recurring in RecurringInvoice.objects.filter(company=company, active=True).select_related("customer"):
        when = next_issue_date(recurring)
        if when is not None and when <= today:
            found.append(recurring)
    return found


def create_from_invoice(
    invoice: Document,
    *,
    name: str,
    interval: int,
    start_date: dt.date,
    in_advance: bool = True,
    auto_send: bool = False,
    end_date: dt.date | None = None,
    user=None,
) -> RecurringInvoice:
    """Turn an existing invoice (draft or finalized) into a recurring one: customer, texts and lines."""
    if invoice.doc_type not in INVOICE_TYPES or invoice.customer is None:
        raise RecurringError("Nur Rechnungen mit Kunde lassen sich als wiederkehrend anlegen.")
    if not invoice.lines.exists():
        raise RecurringError("Die Rechnung hat keine Positionen.")
    if interval not in RecurringInvoice.Interval.values:
        raise RecurringError("Unbekannter Rhythmus.")
    if end_date and end_date < start_date:
        raise RecurringError("Das Ende liegt vor dem Beginn.")
    if not name.strip():
        raise RecurringError("Bitte eine Bezeichnung angeben.")
    if auto_send and not invoice.customer.email:
        raise RecurringError("Für den automatischen Versand braucht der Kunde eine E-Mail-Adresse.")
    with transaction.atomic():
        recurring = RecurringInvoice.objects.create(
            company=invoice.company,
            customer=invoice.customer,
            name=name.strip()[:120],
            interval=interval,
            start_date=start_date,
            end_date=end_date,
            in_advance=in_advance,
            auto_send=auto_send,
            language=invoice.language,
            template=invoice.template,
            document_discount_percent=invoice.document_discount_percent,
            intro_text=invoice.intro_text,
            closing_text=invoice.closing_text,
            source=invoice,
            created_by=user,
        )
        for line in invoice.lines.all():
            RecurringLine.objects.create(
                recurring=recurring,
                position=line.position,
                item=line.item,
                text=line.text,
                description=line.description,
                quantity=line.quantity,
                unit_code=line.unit_code,
                unit_price=line.unit_price,
                tax_treatment=line.tax_treatment,
                discount_percent=line.discount_percent,
                labor_percent=line.labor_percent,
                gross_unit_price=line.gross_unit_price,
                group=line.group,
            )
        record(
            "recurring.create",
            actor=user,
            company=invoice.company,
            entity="recurring_invoice",
            entity_id=recurring.pk,
            data={"from": invoice.pk, "interval": interval, "start": start_date.isoformat()},
        )
    return recurring


def _add_series_line(draft: Document, line: RecurringLine) -> None:
    values = {
        "text": line.text,
        "description": line.description,
        "quantity": line.quantity,
        "unit_code": line.unit_code,
        "labor_percent": line.labor_percent,
        "group": line.group,
        "tax_treatment": TaxTreatment(line.tax_treatment),
        "discount_percent": Decimal(line.discount_percent),
        "item": line.item,
    }
    if line.gross_unit_price is not None:
        try:
            add_line(draft, gross_unit_price=line.gross_unit_price, **values)
            return
        except DocumentError:
            # no single tax rate for this period: start from the stored net price, a person has to split
            # the invoice anyway before it can be finalized
            pass
    add_line(draft, unit_price=line.unit_price, **values)


def _generate_one(recurring: RecurringInvoice, today: dt.date, user, to_send: bool) -> Document | None:
    with transaction.atomic():
        recurring = RecurringInvoice.objects.select_for_update().get(pk=recurring.pk)
        when = next_issue_date(recurring)
        if when is None or when > today:
            return None
        start, end = period(recurring, recurring.generated)
        if recurring.end_date and end > recurring.end_date:
            end = recurring.end_date  # last, shortened period
        draft = create_draft(
            recurring.company,
            Document.Type.INVOICE,
            recurring.customer,
            issue_date=today,
            service_period=(start, end),
            origin=Document.Origin.RECURRING,
            created_by=user,
            language=recurring.language,
            intro_text=recurring.intro_text,
            closing_text=recurring.closing_text,
            template=recurring.template,
            document_discount_percent=recurring.document_discount_percent,
        )
        for line in recurring.lines.all():
            _add_series_line(draft, line)
        if recurring.ai_review_required:
            draft.ai_review_required = True
            draft.save(update_fields=["ai_review_required"])
        try:
            with transaction.atomic():
                RecurringRun.objects.create(
                    recurring=recurring,
                    period_start=start,
                    period_end=end,
                    document=draft,
                    send_failed_at=timezone.now() if to_send else None,
                )
        except IntegrityError:
            transaction.set_rollback(True)  # this period exists already – drop our draft
            return None
        recurring.generated += 1
        recurring.save(update_fields=["generated"])
        record(
            "recurring.generate",
            actor=user,
            company=recurring.company,
            entity="document",
            entity_id=draft.pk,
            data={"recurring": recurring.pk, "period": [start.isoformat(), end.isoformat()]},
        )
    return draft


def generate(
    recurring: RecurringInvoice, *, today: dt.date, user=None, to_send: bool = False, into: list | None = None
) -> list[Document]:
    """Create all drafts that are due up to ``today`` (catching up missed periods). ``to_send`` marks them as
    awaiting delivery, so that ``retry_failed`` picks them up if the process dies before they are mailed.
    ``into`` collects the drafts, so that the caller keeps them when a later period fails."""
    if not recurring.lines.exists():
        raise RecurringError(f"„{recurring.name}“ hat keine Positionen.")
    drafts = [] if into is None else into
    for _ in range(MAX_CATCH_UP):
        draft = _generate_one(recurring, today, user, to_send)
        if draft is None:
            break
        drafts.append(draft)
    return drafts


def _claim(draft: Document) -> RecurringRun | None:
    """Take the outstanding delivery for this process; None when it is done or another process has it."""
    now = timezone.now()
    claimed = (
        RecurringRun.objects.filter(document=draft, send_failed_at__isnull=False)
        .filter(Q(sending_since__isnull=True) | Q(sending_since__lt=now - STALE_CLAIM))
        .update(sending_since=now)
    )
    return RecurringRun.objects.get(document=draft) if claimed else None


def deliver(recurring: RecurringInvoice, draft: Document) -> bool:
    """Finalize a generated draft (if it still is one) and mail it to the customer. On any problem the document
    stays as far along as it got, the run stays marked (``send_failed_at``, retried daily for a week), the failure
    goes to the audit trail and, the first time, to the admins."""
    run = _claim(draft)
    if run is None:
        return False
    try:
        if not recurring.customer.email:
            raise MailError("Der Kunde hat keine E-Mail-Adresse")
        draft.refresh_from_db()
        invoice = finalize(draft) if draft.status == Document.Status.DRAFT else draft
        subject, body = default_message(invoice)
        send_document(
            invoice,
            to=[recurring.customer.email],
            subject=subject,
            body=body,
            extra=standard_files(invoice.company, invoice.doc_type),
        )
    except Exception as exc:  # whatever went wrong, the invoice must not be forgotten
        log.warning(
            "Automatischer Versand von „%s“ fehlgeschlagen: %s",
            recurring.name,
            exc,
            exc_info=not isinstance(exc, DocumentError | MailError),
        )
        RecurringRun.objects.filter(pk=run.pk).update(sending_since=None, failure_reported=True)
        record(
            "recurring.auto_send_failed",
            company=recurring.company,
            entity="document",
            entity_id=draft.pk,
            data={"recurring": recurring.pk, "error": str(exc)[:300]},
        )
        if not run.failure_reported:
            notify_admins(
                f"Automatischer Rechnungsversand fehlgeschlagen ({recurring.customer.name})",
                [
                    f"Die wiederkehrende Rechnung „{recurring.name}“ für {recurring.customer.name} wurde angelegt,"
                    " konnte aber nicht automatisch versendet werden:",
                    "",
                    str(exc),
                    "",
                    f"Die Rechnung liegt hier bereit: {settings.PUBLIC_URL}/dokumente/{draft.pk}/",
                    f"Skontio versucht es {RETRY_DAYS} Tage lang täglich erneut; du kannst sie auch selbst versenden.",
                ],
            )
        return False
    RecurringRun.objects.filter(pk=run.pk).update(send_failed_at=None, sending_since=None)
    record(
        "recurring.auto_send",
        company=recurring.company,
        entity="document",
        entity_id=draft.pk,
        data={"recurring": recurring.pk},
    )
    return True


def retry_failed(*, now=None) -> int:
    """Try again for invoices whose automatic delivery is outstanding, for up to ``RETRY_DAYS``. Never mails
    twice: a document that was sent or cancelled meanwhile just loses its marker."""
    now = now or timezone.now()
    runs = RecurringRun.objects.filter(send_failed_at__isnull=False).select_related(
        "recurring__customer", "recurring__company", "document"
    )
    tried = 0
    for run in runs:
        sent = MailLog.objects.filter(document=run.document, status=MailLog.Status.SENT).exists()
        cancelled = Document.objects.filter(parent=run.document, doc_type=Document.Type.CANCELLATION).exists()
        paid = run.document.status == Document.Status.FINALIZED and open_amount(run.document) <= 0
        if sent or cancelled or paid:
            RecurringRun.objects.filter(pk=run.pk).update(send_failed_at=None, sending_since=None)
            continue
        if not run.recurring.active:
            RecurringRun.objects.filter(pk=run.pk).update(send_failed_at=now)  # the week starts when resumed
            continue
        if not run.recurring.auto_send:
            continue  # sent by hand now; the week runs out
        if run.send_failed_at < now - dt.timedelta(days=RETRY_DAYS):
            continue
        tried += 1
        deliver(run.recurring, run.document)
    return tried


def generate_due(
    company, *, today: dt.date, user=None, auto_send: bool = False, failures: list[str] | None = None
) -> list[Document]:
    """Create due drafts. ``auto_send`` (scheduler and CLI only) also finalizes and mails those of recurring
    invoices that have it switched on and tells the admins about the others, which wait for a person to review
    and finalize them; the web buttons leave every draft for a person to review. A series that cannot be billed
    does not stop the others: it is logged, added to ``failures`` and, with ``auto_send``, reported to the admins."""
    drafts = []
    waiting: list[tuple[RecurringInvoice, Document]] = []
    broken: list[str] = []
    active = RecurringInvoice.objects.filter(company=company, active=True).select_related("customer")
    for recurring in active:
        new: list[Document] = []
        try:
            when = next_issue_date(recurring)
            if when is None or when > today:
                continue
            generate(recurring, today=today, user=user, to_send=auto_send and recurring.auto_send, into=new)
        except Exception as exc:  # reported below; drafts made before the failure are still handled
            log.warning("Wiederkehrende Rechnung „%s“ nicht angelegt: %s", recurring.name, exc, exc_info=True)
            broken.append(f"„{recurring.name}“ ({recurring.customer.name}): {exc}")
        if auto_send and recurring.auto_send:
            for draft in new:
                deliver(recurring, draft)
        elif auto_send:
            waiting += [(recurring, draft) for draft in new]
        drafts += new
    if waiting:
        notify_waiting(waiting)
    if failures is not None:
        failures += broken
    if broken and auto_send:
        notify_admins("Wiederkehrende Rechnungen konnten nicht angelegt werden", broken)
    return drafts


def notify_waiting(waiting: list[tuple[RecurringInvoice, Document]]) -> bool:
    """One mail to the admins: these generated invoices are drafts and need to be finalized by a person."""
    lines = ["Wiederkehrende Rechnungen warten darauf, geprüft und festgeschrieben zu werden:", ""]
    lines += [
        f"- {recurring.name} ({recurring.customer.name}): {settings.PUBLIC_URL}/dokumente/{draft.pk}/"
        for recurring, draft in waiting
    ]
    subject = (
        "Rechnung zum Festschreiben bereit"
        if len(waiting) == 1
        else f"{len(waiting)} Rechnungen zum Festschreiben bereit"
    )
    return notify_admins(subject, lines)
