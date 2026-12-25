"""Wiederkehrende Rechnungen and Ausgaben (roadmap 11): list, create, change, pause.

Limits: a series never finalizes or sends through these tools. ``auto_send`` cannot be switched on, and a
series that already sends automatically can only be read and paused – anything else would reach the
customer without a person seeing it. Expense series only ever produce suggestions.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Annotated

from django.utils import timezone
from pydantic import Field, model_validator

from skontio.audit.services import record
from skontio.catalog.models import Item
from skontio.core.models import Company
from skontio.documents.models import Document
from skontio.expenses.models import Expense, RecurringExpense
from skontio.expenses.recurring import next_due
from skontio.recurring.models import RecurringInvoice, RecurringLine
from skontio.recurring.services import RecurringError, add_months, create_from_invoice, next_issue_date
from skontio.tax.engine import TaxError, TaxTreatment, resolve
from skontio.tax.gross import net_unit_price
from skontio.taxstatus.services import TaxStatusError, regime_for
from skontio.tools.customers import find_customer
from skontio.tools.drafts import MAX_LINES, LineInput, _line_args
from skontio.tools.inputs import CustomerNumber, DocumentNumber, Input, Name, Text
from skontio.tools.registry import Out, ToolError, tool
from skontio.tools.views import clip, customer_view, iso, number, untrusted

SeriesName = Annotated[str, Field(min_length=1, max_length=120)]
Interval = Annotated[int, Field(description="Rhythmus in Monaten: 1, 3, 6 oder 12")]
Amount = Annotated[Decimal, Field(gt=0, le=Decimal("10000000"), max_digits=12, decimal_places=2)]
VatRate = Annotated[Decimal, Field(ge=0, le=100, max_digits=5, decimal_places=2)]


class ListInput(Input):
    include_inactive: bool = True


class IdInput(Input):
    series_id: Annotated[int, Field(gt=0)]


def _check_interval(value: int | None) -> None:
    if value is not None and value not in RecurringInvoice.Interval.values:
        raise ToolError("Rhythmus in Monaten: 1, 3, 6 oder 12")


def _serialize(ctx) -> None:
    """One change at a time per company: otherwise parallel calls all pass the duplicate check."""
    Company.objects.select_for_update().get(pk=ctx.company.pk)


def _check_start(start: dt.date | None) -> None:
    """A start long ago would make the worker catch up with one draft per period."""
    today = timezone.localdate()
    if start is not None and not -366 <= (start - today).days <= 5 * 366:
        raise ToolError("Der Beginn darf höchstens ein Jahr zurück und fünf Jahre voraus liegen")


# --- invoices ---------------------------------------------------------------------------------


def _invoice_series(ctx, series_id: int) -> RecurringInvoice:
    series = RecurringInvoice.objects.filter(company=ctx.company, pk=series_id).select_related("customer").first()
    if series is None:
        raise ToolError(f"Serie {series_id} nicht gefunden – recurring_invoice_list liefert gültige series_id")
    return series


def _billed_price(ctx, line: RecurringLine) -> Decimal:
    """The net price an invoice of today would carry: a gross price follows the current tax rate."""
    if line.gross_unit_price is None:
        return line.unit_price
    today = timezone.localdate()
    try:
        rate = resolve(TaxTreatment(line.tax_treatment), regime_for(ctx.company, today), today).rate
    except (TaxError, TaxStatusError):
        return line.unit_price
    return net_unit_price(line.gross_unit_price, line.quantity, rate, line.discount_percent).unit_price


def _invoice_view(series: RecurringInvoice, ctx) -> dict:
    lines = list(series.lines.all())
    return {
        "series_id": series.pk,
        "name": clip(series.name, 120),
        "customer": customer_view(series.customer, ctx),
        "interval_months": series.interval,
        "start_date": iso(series.start_date),
        "end_date": iso(series.end_date),
        "in_advance": series.in_advance,
        "next_issue_date": iso(next_issue_date(series)),
        "active": series.active,
        "auto_send": series.auto_send,
        "periods_created": series.generated,
        "document_discount_percent": number(series.document_discount_percent),
        "lines": [
            {
                "text": untrusted(line.text),
                "quantity": number(line.quantity),
                "unit": line.unit_code,
                "unit_price": number(line.unit_price),
                "tax_treatment": line.tax_treatment,
                "discount_percent": number(line.discount_percent),
                "gross_unit_price": None if line.gross_unit_price is None else number(line.gross_unit_price),
            }
            for line in lines
        ],
        "net_per_period": number(
            (
                sum((x.quantity * _billed_price(ctx, x) * (1 - x.discount_percent / 100) for x in lines), Decimal("0"))
                * (1 - series.document_discount_percent / 100)
            ).quantize(Decimal("0.01"))
        ),
    }


def _series_lines(ctx, series: RecurringInvoice, lines: list[LineInput]) -> None:
    if not 1 <= len(lines) <= MAX_LINES:
        raise ToolError(f"1 bis {MAX_LINES} Positionen angeben")
    series.lines.all().delete()
    for position, args in enumerate(_line_args(ctx, lines), start=1):
        item: Item | None = args.get("item")
        if item is not None:
            if item.archived_at is not None:
                raise ToolError(f"Die Leistung {item.pk} ist archiviert")
            args |= {
                "text": item.name,
                "description": item.description,
                "unit_code": item.unit.code,
                "unit_price": item.net_price,
                "tax_treatment": item.tax_treatment,
            }
        RecurringLine.objects.create(recurring=series, position=position, **args)


@tool(name="recurring_invoice_list", title="Wiederkehrende Rechnungen", scope="recurring:read", input_model=ListInput)
def recurring_invoice_list(ctx, args: ListInput) -> Out:
    """Alle wiederkehrenden Rechnungen mit Rhythmus, nächstem Termin, Abrechnung im Voraus, automatischem Versand
    und Positionen."""
    series = RecurringInvoice.objects.filter(company=ctx.company).select_related("customer")
    if not args.include_inactive:
        series = series.filter(active=True)
    return Out({"series": [_invoice_view(s, ctx) for s in series[:100]]})


class InvoiceCreate(Input):
    """Either ``from_invoice_number`` (copy customer and positions) or ``customer_number`` + ``lines``."""

    name: SeriesName
    interval_months: Interval = 1
    start_date: dt.date
    end_date: dt.date | None = None
    in_advance: bool = True
    from_invoice_number: DocumentNumber | None = None
    customer_number: CustomerNumber | None = None
    lines: list[LineInput] | None = None
    intro_text: Text = ""
    closing_text: Text = ""

    @model_validator(mode="after")
    def one_source(self):
        own = self.customer_number is not None and self.lines is not None
        extra = (self.customer_number, self.lines, self.intro_text or None, self.closing_text or None)
        if self.from_invoice_number is not None and any(v is not None for v in extra):
            raise ValueError("Mit from_invoice_number kommen Kunde, Positionen und Texte aus der Rechnung")
        if (self.from_invoice_number is not None) == own:
            raise ValueError("Entweder from_invoice_number oder customer_number mit lines angeben")
        if self.end_date and self.end_date < self.start_date:
            raise ValueError("Das Ende liegt vor dem Beginn")
        return self


@tool(
    name="recurring_invoice_create",
    title="Wiederkehrende Rechnung anlegen",
    scope="recurring:write",
    input_model=InvoiceCreate,
    read_only=False,
)
def recurring_invoice_create(ctx, args: InvoiceCreate) -> Out:
    """Legt eine wiederkehrende Rechnung an. Sie erzeugt je Zeitraum nur einen Entwurf; automatischer Versand
    lässt sich nur in der Oberfläche einschalten. Bei gleichem Kunden und Namen wird nichts doppelt angelegt."""
    _serialize(ctx)
    _check_interval(args.interval_months)
    _check_start(args.start_date)
    if args.from_invoice_number:
        invoice = Document.objects.filter(company=ctx.company, number=args.from_invoice_number).first()
        if invoice is None:
            raise ToolError("Rechnung nicht gefunden")
        customer = invoice.customer
    else:
        customer = find_customer(ctx, args.customer_number)
    if RecurringInvoice.objects.filter(company=ctx.company, customer=customer, name__iexact=args.name).exists():
        raise ToolError("Für diesen Kunden gibt es schon eine Serie mit diesem Namen")
    if args.from_invoice_number:
        try:
            series = create_from_invoice(
                invoice,
                name=args.name,
                interval=args.interval_months,
                start_date=args.start_date,
                end_date=args.end_date,
                in_advance=args.in_advance,
                user=ctx.user,
            )
        except RecurringError as exc:
            raise ToolError(str(exc)) from exc
        series.ai_review_required = True
        series.save(update_fields=["ai_review_required"])
    else:
        series = RecurringInvoice.objects.create(
            company=ctx.company,
            customer=customer,
            name=args.name,
            interval=args.interval_months,
            start_date=args.start_date,
            end_date=args.end_date,
            in_advance=args.in_advance,
            language=customer.language,
            intro_text=args.intro_text,
            closing_text=args.closing_text,
            ai_review_required=True,
            created_by=ctx.user,
        )
        _series_lines(ctx, series, args.lines)
        record("recurring.create", company=ctx.company, entity="recurring_invoice", entity_id=series.pk,
               data={"interval": series.interval, "start": series.start_date.isoformat()})  # fmt: skip
    return Out(_invoice_view(series, ctx), "recurring_invoice", series.pk)


class InvoiceUpdate(IdInput):
    name: SeriesName | None = None
    interval_months: Interval | None = None
    start_date: dt.date | None = None
    end_date: dt.date | None = None
    remove_end_date: bool = False
    in_advance: bool | None = None
    lines: list[LineInput] | None = None
    intro_text: Text | None = None
    closing_text: Text | None = None
    active: bool | None = None


@tool(
    name="recurring_invoice_update",
    title="Wiederkehrende Rechnung ändern oder pausieren",
    scope="recurring:write",
    input_model=InvoiceUpdate,
    read_only=False,
)
def recurring_invoice_update(ctx, args: InvoiceUpdate) -> Out:
    """Ändert nur die angegebenen Felder; lines ersetzt alle Positionen, active=false pausiert. Serien mit
    automatischem Versand lassen sich hier nur pausieren. Rhythmus, Beginn und Vorauszahlung sind fest, sobald
    der erste Zeitraum angelegt ist."""
    _serialize(ctx)
    series = _invoice_series(ctx, args.series_id)
    others = RecurringInvoice.objects.filter(company=ctx.company, customer=series.customer).exclude(pk=series.pk)
    if args.name and others.filter(name__iexact=args.name).exists():
        raise ToolError("Für diesen Kunden gibt es schon eine Serie mit diesem Namen")
    _check_start(args.start_date)
    changes = args.model_dump(exclude={"series_id", "remove_end_date"}, exclude_none=True)
    if args.remove_end_date:
        changes["end_date"] = None
    if series.auto_send and changes != {"active": False}:
        raise ToolError(
            "Diese Serie versendet automatisch – per MCP nur pausieren (active=false), Rest in der Oberfläche"
        )
    _check_interval(args.interval_months)
    fixed = {"interval_months", "start_date", "in_advance"} & changes.keys()
    if fixed and series.generated:
        raise ToolError(f"{', '.join(sorted(fixed))} lässt sich nach dem ersten Zeitraum nicht mehr ändern")
    if changes.keys() - {"active"}:
        series.ai_review_required = True
    changes.pop("lines", None)
    if "interval_months" in changes:
        changes["interval"] = changes.pop("interval_months")
    for field, value in changes.items():
        setattr(series, field, value)
    if series.end_date and series.end_date < series.start_date:
        raise ToolError("Das Ende liegt vor dem Beginn")
    series.save()
    if args.lines is not None:
        _series_lines(ctx, series, args.lines)
    record("recurring.update", company=ctx.company, entity="recurring_invoice", entity_id=series.pk,
           data={"fields": sorted([*changes, *(["lines"] if args.lines is not None else [])])})  # fmt: skip
    return Out(_invoice_view(series, ctx), "recurring_invoice", series.pk)


# --- expenses ---------------------------------------------------------------------------------


def _expense_view(series: RecurringExpense) -> dict:
    return {
        "series_id": series.pk,
        "name": clip(series.name, 120),
        "supplier": clip(series.supplier),
        "category": series.category,
        "gross_amount": number(series.gross_amount),
        "vat_rate": number(series.vat_rate),
        "reverse_charge": series.reverse_charge,
        "method": series.method,
        "interval_months": series.interval,
        "start_date": iso(series.start_date),
        "end_date": iso(series.end_date),
        "next_due_date": iso(next_due(series)) if series.active else None,
        "active": series.active,
    }


@tool(name="recurring_expense_list", title="Wiederkehrende Ausgaben", scope="recurring:read", input_model=ListInput)
def recurring_expense_list(ctx, args: ListInput) -> Out:
    """Alle wiederkehrenden Ausgaben mit Betrag, Rhythmus und nächstem Termin."""
    series = RecurringExpense.objects.filter(company=ctx.company)
    if not args.include_inactive:
        series = series.filter(active=True)
    return Out({"series": [_expense_view(s) for s in series[:100]]})


class ExpenseCreate(Input):
    name: SeriesName
    supplier: Name
    category: Expense.Category = Expense.Category.OTHER
    gross_amount: Amount
    vat_rate: VatRate = Decimal("19")
    reverse_charge: bool = False
    method: Expense.Method = Expense.Method.BANK
    interval_months: Interval = 1
    start_date: dt.date
    end_date: dt.date | None = None


@tool(
    name="recurring_expense_create",
    title="Wiederkehrende Ausgabe anlegen",
    scope="recurring:write",
    input_model=ExpenseCreate,
    read_only=False,
)
def recurring_expense_create(ctx, args: ExpenseCreate) -> Out:
    """Legt eine wiederkehrende Ausgabe an. Sie schlägt je Termin eine Ausgabe vor; gebucht wird in der Oberfläche."""
    _serialize(ctx)
    _check_interval(args.interval_months)
    _check_start(args.start_date)
    if args.end_date and args.end_date < args.start_date:
        raise ToolError("Das Ende liegt vor dem Beginn")
    if RecurringExpense.objects.filter(company=ctx.company, name__iexact=args.name).exists():
        raise ToolError("Es gibt schon eine wiederkehrende Ausgabe mit diesem Namen")
    values = args.model_dump(exclude={"interval_months"})
    series = RecurringExpense.objects.create(
        company=ctx.company, interval=args.interval_months, created_by=ctx.user, **values
    )
    record("recurring_expense.create", company=ctx.company, entity="recurring_expense", entity_id=series.pk,
           data={"interval": series.interval})  # fmt: skip
    return Out(_expense_view(series), "recurring_expense", series.pk)


class ExpenseUpdate(IdInput):
    name: SeriesName | None = None
    supplier: Name | None = None
    category: Expense.Category | None = None
    gross_amount: Amount | None = None
    vat_rate: VatRate | None = None
    reverse_charge: bool | None = None
    method: Expense.Method | None = None
    interval_months: Interval | None = None
    start_date: dt.date | None = None
    end_date: dt.date | None = None
    remove_end_date: bool = False
    active: bool | None = None


@tool(
    name="recurring_expense_update",
    title="Wiederkehrende Ausgabe ändern oder pausieren",
    scope="recurring:write",
    input_model=ExpenseUpdate,
    read_only=False,
)
def recurring_expense_update(ctx, args: ExpenseUpdate) -> Out:
    """Ändert nur die angegebenen Felder; active=false pausiert. Rhythmus und erster Termin sind fest, sobald ein
    Termin übernommen oder übersprungen wurde."""
    _serialize(ctx)
    series = RecurringExpense.objects.filter(company=ctx.company, pk=args.series_id).first()
    if series is None:
        raise ToolError("Serie nicht gefunden – recurring_expense_list liefert gültige series_id")
    changes = args.model_dump(exclude={"series_id", "remove_end_date"}, exclude_none=True)
    if args.remove_end_date:
        changes["end_date"] = None
    _check_interval(args.interval_months)
    _check_start(args.start_date)
    others = RecurringExpense.objects.filter(company=ctx.company).exclude(pk=series.pk)
    if args.name and others.filter(name__iexact=args.name).exists():
        raise ToolError("Es gibt schon eine wiederkehrende Ausgabe mit diesem Namen")
    if series.done and args.end_date and args.end_date < add_months(series.start_date, series.done * series.interval):
        raise ToolError("Das Ende liegt vor dem nächsten offenen Termin – zum Beenden active=false setzen")
    if series.done and {"interval_months", "start_date"} & changes.keys():
        raise ToolError("Rhythmus und erster Termin lassen sich nach dem ersten Termin nicht mehr ändern")
    if "interval_months" in changes:
        changes["interval"] = changes.pop("interval_months")
    for field, value in changes.items():
        setattr(series, field, value)
    if series.end_date and series.end_date < series.start_date:
        raise ToolError("Das Ende liegt vor dem Beginn")
    series.save()
    record("recurring_expense.update", company=ctx.company, entity="recurring_expense", entity_id=series.pk,
           data={"fields": sorted(changes)})  # fmt: skip
    return Out(_expense_view(series), "recurring_expense", series.pk)
