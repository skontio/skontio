"""Aufgaben und Zeiten: note what has to be done, book the time, draft the invoice.

Nothing here deletes or finalizes. The invoice draft is an AI draft like any other and needs a human review.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated

from django.utils import timezone
from pydantic import Field

from skontio.core.models import Company
from skontio.documents.models import Document
from skontio.documents.services import AI_ORIGINS, DocumentError
from skontio.timetracking import services
from skontio.timetracking.models import Task, TimeEntry, TimeSettings
from skontio.tools.customers import find_customer
from skontio.tools.inputs import CustomerNumber, Input, Name
from skontio.tools.registry import Out, ToolError, tool
from skontio.tools.views import customer_view, document_view, number, untrusted

Ids = Annotated[list[Annotated[int, Field(gt=0)]], Field(max_length=100)]
MAX_ROWS = 100


def _serialize(ctx) -> None:
    """One change at a time per company: otherwise parallel calls all pass the duplicate check."""
    Company.objects.select_for_update().get(pk=ctx.company.pk)


def _task_view(task: Task, ctx) -> dict:
    return {
        "task_id": task.pk,
        "title": untrusted(task.title),
        "customer": customer_view(task.customer, ctx),
        "done": task.entry_id is not None,
        "entry_id": task.entry_id,
    }


def _step(ctx) -> int:
    settings = TimeSettings.objects.filter(company=ctx.company).first()
    return settings.rounding_minutes if settings else TimeSettings.Rounding.QUARTER


def _entry_view(entry: TimeEntry, ctx, step: int) -> dict:
    return {
        "entry_id": entry.pk,
        "customer": customer_view(entry.customer, ctx),
        "started_at": timezone.localtime(entry.started_at).isoformat(timespec="minutes"),
        "minutes": entry.minutes,
        "billable_hours": number(services.hours(services.billed_minutes(entry.minutes, step))),
        "description": untrusted(entry.description),
        "tags": [untrusted(tag) for tag in entry.tags],
        "tasks": [untrusted(task.title) for task in entry.tasks.all()],
        "open": entry.document_id is None,
        "document_id": entry.document_id,
    }


class TaskList(Input):
    customer_number: CustomerNumber | None = None
    include_done: bool = False


@tool(name="task_list", title="Aufgaben", scope="time:read", input_model=TaskList)
def task_list(ctx, args: TaskList) -> Out:
    """Aufgaben je Kunde, standardmäßig nur die offenen. Ohne customer_number über alle Kunden."""
    tasks = Task.objects.filter(company=ctx.company) if args.include_done else services.open_tasks(ctx.company)
    if args.customer_number:
        tasks = tasks.filter(customer=find_customer(ctx, args.customer_number))
    tasks = tasks.select_related("customer").order_by("-created_at", "-pk")
    return Out({"tasks": [_task_view(t, ctx) for t in tasks[:MAX_ROWS]], "total": tasks.count()})


class TaskAdd(Input):
    customer_number: CustomerNumber
    titles: Annotated[list[Name], Field(min_length=1, max_length=20, description="Eine Zeile je Aufgabe")]


@tool(name="task_add", title="Aufgaben notieren", scope="time:write", input_model=TaskAdd, read_only=False,
      idempotent=True)  # fmt: skip
def task_add(ctx, args: TaskAdd) -> Out:
    """Notiert eine oder mehrere Aufgaben für einen Kunden. Eine schon offene Aufgabe mit gleichem Text wird
    nicht doppelt angelegt."""
    _serialize(ctx)
    customer = find_customer(ctx, args.customer_number)
    existing = {t.title.lower(): t for t in services.open_tasks(ctx.company).filter(customer=customer)}
    result = []
    for title in args.titles:
        key = " ".join(title.split()).lower()
        if key not in existing:
            try:
                existing[key] = services.add_task(ctx.company, customer, title, user=ctx.user)
            except services.TimeError as exc:
                raise ToolError(str(exc)) from exc
        result.append(existing[key])
    return Out({"tasks": [_task_view(t, ctx) for t in result]}, "customer", customer.pk)


class TimeList(Input):
    customer_number: CustomerNumber | None = None
    open_only: bool = True


@tool(name="time_list", title="Erfasste Zeiten", scope="time:read", input_model=TimeList)
def time_list(ctx, args: TimeList) -> Out:
    """Erfasste Zeiten mit erledigten Aufgaben, standardmäßig nur die noch nicht abgerechneten.
    billable_hours ist auf den eingestellten Takt aufgerundet."""
    entries = services.open_entries(ctx.company) if args.open_only else TimeEntry.objects.filter(company=ctx.company)
    if args.customer_number:
        entries = entries.filter(customer=find_customer(ctx, args.customer_number))
    entries = entries.select_related("customer").prefetch_related("tasks")
    step = _step(ctx)
    return Out({"entries": [_entry_view(e, ctx, step) for e in entries[:MAX_ROWS]], "total": entries.count()})


class TimeBook(Input):
    customer_number: CustomerNumber
    minutes: Annotated[int, Field(ge=1, le=services.MAX_MINUTES, description="Tatsächlich gebrauchte Minuten")]
    description: Annotated[str, Field(max_length=300)] = ""
    task_ids: Ids = []
    started_at: Annotated[dt.datetime | None, Field(description="Beginn, ohne Angabe: jetzt")] = None
    tags: Annotated[str, Field(max_length=300, description="Mit Komma getrennt")] = ""


@tool(name="time_book", title="Zeit buchen", scope="time:write", input_model=TimeBook, read_only=False)
def time_book(ctx, args: TimeBook) -> Out:
    """Bucht eine Zeit für einen Kunden, meist einen Besuch. task_ids (aus task_list) werden damit als erledigt
    abgehakt, dann darf description leer bleiben. Minuten ungerundet angeben – Skontio rundet selbst."""
    _serialize(ctx)
    customer = find_customer(ctx, args.customer_number)
    started_at = args.started_at or timezone.localtime().replace(second=0, microsecond=0)
    if timezone.is_naive(started_at):
        started_at = timezone.make_aware(started_at)
    same = TimeEntry.objects.filter(
        company=ctx.company, customer=customer, started_at=started_at, minutes=args.minutes
    ).first()
    if same is not None:
        raise ToolError(f"Diese Zeit ist schon gebucht (entry_id {same.pk})")
    try:
        entry = services.add_entry(
            ctx.company,
            customer,
            started_at=started_at,
            duration=f"{args.minutes // 60}:{args.minutes % 60:02d}",
            description=args.description,
            tags=args.tags,
            task_ids=args.task_ids,
            user=ctx.user,
        )
    except services.TimeError as exc:
        raise ToolError(str(exc)) from exc
    return Out(_entry_view(entry, ctx, _step(ctx)), "time_entry", entry.pk)


class TimeInvoice(Input):
    customer_number: CustomerNumber
    entry_ids: Ids | None = None


@tool(name="time_invoice_draft", title="Zeiten als Rechnungsentwurf", scope="drafts:write", input_model=TimeInvoice,
      read_only=False)  # fmt: skip
def time_invoice_draft(ctx, args: TimeInvoice) -> Out:
    """Legt aus den offenen Zeiten eines Kunden einen Rechnungsentwurf an (alle offenen oder nur entry_ids aus
    time_list), mit dem eingestellten Stundensatz. Abgerechnete Zeiten sind danach nicht mehr offen. Festschreiben
    und versenden kann nur ein Mensch in Skontio (review_url)."""
    customer = find_customer(ctx, args.customer_number)
    ids = args.entry_ids
    if ids is None:
        ids = list(services.open_entries(ctx.company).filter(customer=customer).values_list("pk", flat=True))
    elif services.open_entries(ctx.company).filter(customer=customer, pk__in=ids).count() != len(set(ids)):
        raise ToolError("Nicht alle entry_ids sind offene Zeiten dieses Kunden – time_list zeigt die offenen")
    origin = Document.Origin(ctx.actor_kind) if ctx.actor_kind in AI_ORIGINS else Document.Origin.API
    try:
        draft = services.create_invoice(ctx.company, customer, ids, user=ctx.user, origin=origin)
    except (services.TimeError, DocumentError) as exc:
        raise ToolError(str(exc)) from exc
    return Out(document_view(draft, ctx), "document", draft.pk)
