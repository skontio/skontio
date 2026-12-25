"""Document workflow: drafts, finalizing (Festschreiben), quote → invoice, cancellation (Storno).

Taxes are resolved by the tax engine for the regime that applies on the service date.
Finalizing writes a snapshot (regime, per-line taxes, totals, party data) so later changes
of master data or tax status never alter a finalized document.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Max, Sum
from django.utils import timezone

from skontio.catalog.models import Item, Unit
from skontio.core.text import xml_safe
from skontio.documents import groups as line_groups
from skontio.documents.labor import LaborCosts
from skontio.documents.labor import compute as compute_labor
from skontio.documents.languages import LANGUAGES, Lang
from skontio.documents.languages import normalise as normalise_language
from skontio.documents.layouts import template_for, text_block
from skontio.documents.models import (
    BASIS_TYPES,
    INVOICE_TYPES,
    Document,
    DocumentLine,
    DocumentLocked,
    PartySnapshot,
    PrepaymentDeduction,
)
from skontio.documents.renditions import RenditionError, create_renditions, render_preview_pdf
from skontio.numbering.models import NumberSequence
from skontio.numbering.services import NumberingError, allocate_number
from skontio.tax.engine import (
    CENT,
    LineInput,
    Regime,
    ResolvedTax,
    TaxError,
    TaxTreatment,
    Totals,
    calculate,
    money,
    resolve,
)
from skontio.tax.gross import GrossResult, net_unit_price
from skontio.taxstatus.services import TaxStatusError, regime_for

__all__ = [
    "DELIVERY_BASES",
    "LaborCosts",
    "labor_costs",
    "gross_check",
    "seal_imported",
    "line_rate",
    "DocumentError",
    "DocumentLocked",
    "add_line",
    "add_deduction",
    "add_line_from_item",
    "amount_due",
    "cancel_invoice",
    "confirm_ai_review",
    "convert_quote_to_invoice",
    "create_draft",
    "create_final_invoice",
    "create_delivery_note",
    "create_order_confirmation",
    "create_partial_invoice",
    "eligible_partial_invoices",
    "finalize",
    "open_partials_for",
    "prepaid_total",
    "preview_totals",
    "redact_party_snapshot",
    "remove_deduction",
    "stored_totals",
    "replace_lines",
    "update_draft",
    "update_line",
    "validation_problems",
]

Type = Document.Type

DEFAULT_PATTERNS = {
    Type.QUOTE: "AN-{YYYY}-{####}",
    Type.ORDER_CONFIRMATION: "AB-{YYYY}-{####}",
    Type.INVOICE: "RE-{YYYY}-{####}",
    Type.CANCELLATION: "ST-{YYYY}-{####}",
    Type.DELIVERY_NOTE: "LS-{YYYY}-{####}",
}
DELIVERY_BASES = {Type.QUOTE, Type.ORDER_CONFIRMATION, Type.INVOICE, Type.PARTIAL_INVOICE, Type.FINAL_INVOICE}
# Abschlags- und Schlussrechnungen are invoices: one gap-free invoice number range for all of them
SEQUENCE_TYPE = {Type.PARTIAL_INVOICE: Type.INVOICE, Type.FINAL_INVOICE: Type.INVOICE}
DEFAULT_QUOTE_VALIDITY_DAYS = 30
AI_ORIGINS = {Document.Origin.MCP, Document.Origin.ASSISTANT}


class DocumentError(ValueError):
    """A business rule prevents the requested document operation."""


class SupplierOnlyError(DocumentError):
    """Names the customer for people in the web interface; AI clients get the number (see tools.registry)."""

    def __init__(self, customer):
        self.number = customer.number
        super().__init__(
            f"{customer.name} ist nur als Lieferant angelegt – bitte die Rolle auf „Kunde und Lieferant“ ändern"
        )


# --- drafts -----------------------------------------------------------------------------------


def _later(day: dt.date, days: int) -> dt.date:
    try:
        return day + dt.timedelta(days=days)
    except OverflowError as exc:
        raise DocumentError("Das Datum liegt außerhalb des Kalenders") from exc


def create_draft(
    company,
    doc_type: Type,
    customer,
    *,
    issue_date: dt.date,
    service_date: dt.date | None = None,
    service_period: tuple[dt.date, dt.date] | None = None,
    due_date: dt.date | None = None,
    valid_until: dt.date | None = None,
    origin: Document.Origin = Document.Origin.UI,
    created_by=None,
    idempotency_key: str = "",
    language: str | None = None,
    **texts,
) -> Document:
    if customer is not None and customer.company_id != company.pk:
        raise DocumentError("Der Kunde gehört nicht zu dieser Firma")
    if customer is not None and customer.role == "supplier":
        raise SupplierOnlyError(customer)
    if service_date and service_period:
        raise DocumentError("Entweder Leistungsdatum oder Leistungszeitraum angeben, nicht beides")
    period_start, period_end = service_period or (None, None)
    if period_start and period_end and period_end < period_start:
        raise DocumentError("Der Leistungszeitraum endet vor seinem Beginn")
    if doc_type in INVOICE_TYPES and due_date is None and customer is not None:
        due_date = _later(issue_date, customer.effective_payment_terms_days())
    if doc_type == Type.QUOTE and valid_until is None:
        valid_until = _later(issue_date, DEFAULT_QUOTE_VALIDITY_DAYS)
    if language is None:
        language = normalise_language(customer.language if customer is not None else None)
    elif language not in LANGUAGES:
        raise DocumentError(f"Unbekannte Dokumentsprache: {language}")
    if block := text_block(company, doc_type, language):
        for field in ("intro_text", "closing_text"):
            if not texts.get(field):
                texts[field] = getattr(block, field)
    return Document.objects.create(
        company=company,
        doc_type=doc_type,
        customer=customer,
        issue_date=issue_date,
        service_date=service_date,
        service_period_start=period_start,
        service_period_end=period_end,
        due_date=due_date,
        valid_until=valid_until,
        origin=origin,
        ai_review_required=origin in AI_ORIGINS,
        created_by=created_by,
        idempotency_key=idempotency_key,
        language=language,
        **texts,
    )


def _require_draft(document: Document) -> None:
    if document.status != Document.Status.DRAFT:
        raise DocumentLocked(f"Dokument {document.number} ist festgeschrieben")


def add_line(
    document: Document,
    *,
    text: str,
    quantity: Decimal,
    unit_code: str,
    unit_price: Decimal | None = None,
    tax_treatment: TaxTreatment = TaxTreatment.STANDARD,
    discount_percent: Decimal = Decimal("0"),
    description: str = "",
    item: Item | None = None,
    labor_percent: Decimal = Decimal("0"),
    gross_unit_price: Decimal | None = None,
    group: str = "",
) -> DocumentLine:
    """``gross_unit_price`` instead of ``unit_price``: the net price is derived so the line's gross
    amount comes out as entered (or as close as the rate allows, see ``gross_check``)."""
    _require_draft(document)
    text, description = xml_safe(text), xml_safe(description)
    if (unit_price is None) == (gross_unit_price is None):
        raise DocumentError("Bitte entweder einen Netto- oder einen Bruttopreis angeben")
    if gross_unit_price is not None:
        if gross_unit_price < 0 or quantity < 0:
            raise DocumentError("Menge und Bruttopreis dürfen nicht negativ sein")
        rate = line_rate(document, TaxTreatment(tax_treatment))
        unit_price = net_unit_price(gross_unit_price, quantity, rate, discount_percent).unit_price
    if not text.strip():
        raise DocumentError("Eine Position braucht eine Bezeichnung")
    if quantity < 0 or unit_price < 0:
        raise DocumentError("Menge und Einzelpreis dürfen nicht negativ sein")
    if not (Decimal("0") <= discount_percent <= Decimal("100")):
        raise DocumentError("Der Rabatt muss zwischen 0 und 100 % liegen")
    _check_labor(labor_percent)
    if not Unit.objects.filter(code=unit_code).exists():
        raise DocumentError(f"Unbekannte Einheit {unit_code!r}")
    group = _clean_group(group)
    position = (document.lines.aggregate(m=Max("position"))["m"] or 0) + 1
    line = DocumentLine.objects.create(
        document=document,
        position=position,
        item=item,
        text=text.strip(),
        description=description.strip(),
        quantity=quantity,
        unit_code=unit_code,
        unit_price=unit_price,
        discount_percent=discount_percent,
        tax_treatment=TaxTreatment(tax_treatment),
        labor_percent=labor_percent,
        gross_unit_price=gross_unit_price,
        group=group,
    )
    if group:
        _place_in_group(line)
    return line


def _clean_group(group: str) -> str:
    try:
        return line_groups.clean(group)
    except ValueError as exc:
        raise DocumentError(str(exc)) from exc


def _place_in_group(line: DocumentLine) -> None:
    """Keep groups together: the line moves behind the last other line of its group,
    or to the end when its group has no other lines (new group, or none)."""
    others = [other for other in line.document.lines.all() if other.pk != line.pk]
    anchor = max((i for i, other in enumerate(others) if line.group and other.group == line.group), default=None)
    ordered = others[: anchor + 1] + [line] + others[anchor + 1 :] if anchor is not None else [*others, line]
    with transaction.atomic():
        # shift everything out of the way first: positions are unique per document
        line.document.lines.update(position=F("position") + 1_000_000)
        for number, current in enumerate(ordered, start=1):
            current.position = number
            DocumentLine.objects.filter(pk=current.pk).update(position=number)


def line_rate(document: Document, treatment: TaxTreatment) -> Decimal:
    """The VAT rate a line of this draft gets today (tax status and date of supply)."""
    regime = _regime(document)
    _, tax_date = _tax_dates(document)
    try:
        return resolve(treatment, regime, tax_date).rate
    except TaxError as exc:
        raise DocumentError(str(exc)) from exc


def gross_check(line: DocumentLine) -> GrossResult | None:
    """For a line entered gross: what it should and does come to now (rates or status may have changed)."""
    if line.gross_unit_price is None:
        return None
    rate = line_rate(line.document, TaxTreatment(line.tax_treatment))
    wanted = net_unit_price(line.gross_unit_price, line.quantity, rate, line.discount_percent)
    net = money(line.quantity * line.unit_price) - money(line.quantity * line.unit_price * line.discount_percent / 100)
    return GrossResult(line.unit_price, wanted.target, net + money(net * rate / 100))


def _check_labor(labor_percent: Decimal) -> None:
    if not (Decimal("0") <= labor_percent <= Decimal("100")):
        raise DocumentError("Der Arbeitskostenanteil muss zwischen 0 und 100 % liegen")


def update_line(
    line: DocumentLine,
    *,
    text: str,
    quantity: Decimal,
    unit_price: Decimal,
    discount_percent: Decimal = Decimal("0"),
    unit_code: str | None = None,
    labor_percent: Decimal | None = None,
    gross_unit_price: Decimal | None = None,
    group: str | None = None,
) -> DocumentLine:
    """Change a line of a draft in place (same checks as ``add_line``); the tax treatment stays.
    A changed ``group`` moves the line behind its new group (or to the end)."""
    _require_draft(line.document)
    text = xml_safe(text)
    if not text.strip():
        raise DocumentError("Eine Position braucht eine Bezeichnung")
    if quantity < 0 or unit_price < 0:
        raise DocumentError("Menge und Einzelpreis dürfen nicht negativ sein")
    if not (Decimal("0") <= discount_percent <= Decimal("100")):
        raise DocumentError("Der Rabatt muss zwischen 0 und 100 % liegen")
    unit_code = unit_code or line.unit_code
    if not Unit.objects.filter(code=unit_code).exists():
        raise DocumentError(f"Unbekannte Einheit {unit_code!r}")
    old_price = line.unit_price
    line.text, line.quantity, line.unit_price = text.strip(), quantity, unit_price
    if labor_percent is not None:
        _check_labor(labor_percent)
        line.labor_percent = labor_percent
    if gross_unit_price is None and line.gross_unit_price is not None and unit_price == old_price:
        gross_unit_price = line.gross_unit_price  # gross line, only quantity/discount changed: keep the gross price
    if gross_unit_price is not None:
        if gross_unit_price < 0:
            raise DocumentError("Der Bruttopreis darf nicht negativ sein")
        rate = line_rate(line.document, TaxTreatment(line.tax_treatment))
        line.unit_price = net_unit_price(gross_unit_price, quantity, rate, discount_percent).unit_price
        line.gross_unit_price = gross_unit_price
    else:
        line.gross_unit_price = None  # a new net price replaces an earlier gross entry
    regroup = False
    if group is not None:
        group = _clean_group(group)
        regroup, line.group = group != line.group, group
    line.discount_percent, line.unit_code = discount_percent, unit_code
    line.save(
        update_fields=["text", "quantity", "unit_price", "discount_percent", "unit_code", "labor_percent",
                       "gross_unit_price", "group"]
    )  # fmt: skip
    if regroup:
        _place_in_group(line)
    return line


def add_line_from_item(
    document: Document, item: Item, *, quantity: Decimal, discount_percent: Decimal = Decimal("0"), group: str = ""
) -> DocumentLine:
    """Copy the catalog entry into the document; later catalog changes do not affect it."""
    if item.company_id != document.company_id:
        raise DocumentError("Die Leistung gehört nicht zu dieser Firma")
    if item.archived_at is not None:
        raise DocumentError(f"Die Leistung {item.name!r} ist archiviert")
    return add_line(
        document,
        text=item.name,
        description=item.description,
        quantity=quantity,
        unit_code=item.unit.code,
        unit_price=item.net_price,
        tax_treatment=TaxTreatment(item.tax_treatment),
        discount_percent=discount_percent,
        item=item,
        labor_percent=item.labor_percent,
        group=group,
    )


EDITABLE_FIELDS = {
    "issue_date",
    "service_date",
    "service_period_start",
    "service_period_end",
    "due_date",
    "valid_until",
    "intro_text",
    "closing_text",
    "payment_terms_text",
    "document_discount_percent",
    "language",
}


def update_draft(document: Document, *, origin: Document.Origin = Document.Origin.UI, **changes) -> Document:
    """Change header fields of a draft. A change by an AI client requires a new human review."""
    _require_draft(document)
    unknown = set(changes) - EDITABLE_FIELDS
    if unknown:
        raise DocumentError(f"Nicht änderbar: {', '.join(sorted(unknown))}")
    for field, value in changes.items():
        setattr(document, field, value)
    if document.service_date and (document.service_period_start or document.service_period_end):
        raise DocumentError("Entweder Leistungsdatum oder Leistungszeitraum angeben, nicht beides")
    if bool(document.service_period_start) != bool(document.service_period_end):
        raise DocumentError("Der Leistungszeitraum braucht Beginn und Ende")
    if document.service_period_start and document.service_period_end < document.service_period_start:
        raise DocumentError("Der Leistungszeitraum endet vor seinem Beginn")
    if not (Decimal("0") <= Decimal(document.document_discount_percent) <= Decimal("100")):
        raise DocumentError("Der Rabatt muss zwischen 0 und 100 % liegen")
    if document.language not in LANGUAGES:
        raise DocumentError(f"Unbekannte Dokumentsprache: {document.language}")
    if origin in AI_ORIGINS:
        _mark_ai_touched(document)
    document.save()
    return document


def _mark_ai_touched(document: Document) -> None:
    document.ai_review_required = True
    document.ai_reviewed_by, document.ai_reviewed_at = None, None


def replace_lines(document: Document, lines: list[dict], *, origin: Document.Origin = Document.Origin.UI) -> None:
    """Replace all positions at once (``add_line`` / ``add_line_from_item`` arguments per entry)."""
    _require_draft(document)
    # billed time hangs on single lines; rewriting them all would free hours that the new lines may still charge
    if document.time_entries.exists():
        raise DocumentError(
            "Dieser Entwurf stammt aus der Zeiterfassung – Positionen einzeln ändern oder den Entwurf löschen"
        )
    with transaction.atomic():
        document.lines.all().delete()
        for line in lines:
            line = dict(line)
            if (item := line.pop("item", None)) is not None:
                add_line_from_item(document, item, **line)
            else:
                add_line(document, **line)
        if origin in AI_ORIGINS:
            _mark_ai_touched(document)
            document.save(update_fields=["ai_review_required", "ai_reviewed_by", "ai_reviewed_at"])


def confirm_ai_review(document: Document, user) -> Document:
    """A person confirms they checked a draft created via MCP or the assistant."""
    _require_draft(document)
    document.ai_reviewed_by = user
    document.ai_reviewed_at = timezone.now()
    document.save(update_fields=["ai_reviewed_by", "ai_reviewed_at"])
    return document


# --- taxes ------------------------------------------------------------------------------------


def _tax_dates(document: Document) -> tuple[dt.date, dt.date]:
    if document.service_period_start and document.service_period_end:
        return document.service_period_start, document.service_period_end
    day = document.service_date or document.issue_date
    return day, day


def _regime(document: Document) -> Regime:
    start, end = _tax_dates(document)
    try:
        first, last = regime_for(document.company, start), regime_for(document.company, end)
    except TaxStatusError as exc:
        raise DocumentError(str(exc)) from exc
    if first is not last:
        raise DocumentError(
            "Der Leistungszeitraum umfasst einen Wechsel des Steuerstatus – bitte in zwei Rechnungen aufteilen"
        )
    return first


def supply_regime(document: Document) -> Regime:
    """The confirmed tax status for the document's date of supply as it stands today."""
    return _regime(document)


def _line_inputs(document: Document, regime: Regime) -> tuple[list[DocumentLine], list[LineInput]]:
    _, tax_date = _tax_dates(document)
    lines = list(document.lines.all())
    try:
        inputs = [
            LineInput(
                quantity=line.quantity,
                unit_price=line.unit_price,
                discount_percent=line.discount_percent,
                tax=resolve(TaxTreatment(line.tax_treatment), regime, tax_date),
            )
            for line in lines
        ]
    except TaxError as exc:
        raise DocumentError(str(exc)) from exc
    return lines, inputs


MAX_AMOUNT = Decimal(10) ** 12  # the database columns hold 14 digits, 2 of them cents


def _calculate(document: Document, inputs: list[LineInput]) -> Totals:
    too_large = "Der Betrag ist zu groß"
    try:
        totals = calculate(inputs, document_discount_percent=document.document_discount_percent)
    except TaxError as exc:
        raise DocumentError(str(exc)) from exc
    except ArithmeticError as exc:
        raise DocumentError(too_large) from exc
    if any(abs(v) >= MAX_AMOUNT for v in (totals.grand_total, *(line.net_amount for line in totals.lines))):
        raise DocumentError(too_large)
    return totals


def preview_totals(document: Document) -> Totals:
    """Totals as they would be finalized now – drafts follow tax status changes."""
    _, inputs = _line_inputs(document, _regime(document))
    return _calculate(document, inputs)


def preview_pdf(document: Document) -> bytes:
    """The draft as PDF with current master data, marked as draft (no number, no GiroCode)."""
    _require_draft(document)
    if document.customer is None or not document.lines.exists():
        raise DocumentError("Für die Vorschau braucht der Entwurf einen Kunden und mindestens eine Position")
    _, inputs = _line_inputs(document, _regime(document))
    _calculate(document, inputs)  # readable error instead of a broken PDF
    return render_preview_pdf(document, inputs, _seller_data(document.company), _buyer_data(document.customer))


# --- finalizing -------------------------------------------------------------------------------


def _canonical_sha256(data: dict) -> str:
    payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _seller_data(company) -> dict:
    fields = (
        "name street postcode city country tax_number vat_id seller_identifier "
        "email phone contact_name iban bic account_holder register_court register_number managing_directors"
    ).split()
    data = {f: getattr(company, f) for f in fields}
    data["legal_form"] = company.get_legal_form_display() if company.legal_form else ""
    if not data["vat_id"] and not data["seller_identifier"]:
        # BR-CO-26 needs BT-29/30/31; without USt-IdNr. the Steuernummer serves as seller identifier (ADR 0001)
        data["seller_identifier"] = data["tax_number"]
    return data


def _buyer_data(customer) -> dict:
    fields = "number kind name street postcode city country vat_id email buyer_reference".split()
    return {f: getattr(customer, f) for f in fields}


def _later_year_problem(document: Document) -> str | None:
    """A number for a later year would close the current one for good (see allocate_number) – only relevant
    where the counter starts again every year."""
    if document.issue_date.year <= timezone.localdate().year:
        return None
    sequence = SEQUENCE_TYPE.get(Type(document.doc_type), Type(document.doc_type))
    seq = NumberSequence.objects.filter(company=document.company, doc_type=sequence).first()
    if seq is not None and seq.reset == NumberSequence.Reset.NEVER:
        return None
    return (
        f"Das Belegdatum liegt im Jahr {document.issue_date.year}. Festschreiben ist erst dann möglich, "
        "sonst lassen sich für das laufende Jahr keine Nummern mehr vergeben."
    )


def draft_fingerprint(document: Document) -> str:
    """Changes whenever the draft does: the review button confirms exactly what was on the screen."""
    fields = [f.attname for f in Document._meta.concrete_fields if not f.name.startswith("ai_review")]
    state = [
        list(Document.objects.filter(pk=document.pk).values_list(*fields)),
        list(DocumentLine.objects.filter(document=document).order_by("position", "pk").values_list()),
        list(PrepaymentDeduction.objects.filter(document=document).order_by("pk").values_list()),
        None if document.customer is None else _buyer_data(document.customer),
    ]
    return hashlib.sha256(repr(state).encode("utf-8", "replace")).hexdigest()


def validation_problems(document: Document) -> list[str]:
    """Everything that would block finalizing, as readable messages (also used by draft_validate)."""
    problems: list[str] = []
    company, customer = document.company, document.customer
    if document.ai_review_required and document.ai_reviewed_at is None:
        problems.append("Dieser KI-Entwurf braucht vor dem Festschreiben eine Prüfung durch einen Menschen")
    if customer is None:
        problems.append("Kunde fehlt")
    if document.doc_type in INVOICE_TYPES | {Type.CANCELLATION}:
        # § 14 Abs. 4 UStG / § 34a UStDV
        if not (document.service_date or (document.service_period_start and document.service_period_end)):
            problems.append("Leistungsdatum oder Leistungszeitraum fehlt (§ 14 Abs. 4 Nr. 6 UStG)")
        if customer is not None and not (customer.street and customer.postcode and customer.city):
            problems.append("Vollständige Anschrift des Kunden fehlt")
        if not (company.name and company.street and company.postcode and company.city):
            problems.append("Vollständige Anschrift der eigenen Firma fehlt")
        if not (company.tax_number or company.vat_id):
            problems.append("Steuernummer oder USt-IdNr. der eigenen Firma fehlt")
        if document.doc_type in INVOICE_TYPES and not company.iban:
            problems.append("IBAN der eigenen Firma fehlt (Zahlungsangaben der E-Rechnung)")
    if not document.lines.exists():
        problems.append("Das Dokument hat keine Positionen")
    if problem := _later_year_problem(document):
        problems.append(problem)
    if document.doc_type in INVOICE_TYPES and (problem := _overbilled_problem(document)):
        problems.append(problem)
    if document.doc_type == Type.FINAL_INVOICE:
        problems += _deduction_problems(document)
    return problems


def _validate(document: Document) -> None:
    if problems := validation_problems(document):
        raise DocumentError("; ".join(problems))


def _store_snapshot(document: Document, role: PartySnapshot.Role, data: dict) -> str:
    digest = _canonical_sha256(data)
    PartySnapshot.objects.create(document=document, role=role, data=data, sha256=digest)
    return digest


def _seal(
    document: Document,
    regime: Regime,
    lines: list[DocumentLine],
    totals: Totals,
    seller: dict,
    buyer: dict,
    *,
    number: str | None = None,
    renditions: bool = True,
) -> Document:
    """Write the snapshot and lock. Lines first – once the document is finalized they are locked.

    ``number``/``renditions=False`` only for Altbelege (``seal_imported``): they keep their original number and
    have no PDF of their own."""
    if regime is Regime.SMALL_BUSINESS and totals.tax_total != 0:
        raise DocumentError("Kleinunternehmer dürfen keine Umsatzsteuer ausweisen (§ 14c UStG)")
    if prepaid_total(document) > totals.grand_total:
        raise DocumentError("Die abgezogenen Abschlagsrechnungen übersteigen den Rechnungsbetrag")
    lang = Lang(document.language)
    for line, result in zip(lines, totals.lines, strict=True):
        line.tax_category = result.tax.category
        line.tax_rate = result.tax.rate
        line.tax_exemption_reason = lang.tax_note(result.tax.exemption_reason)
        line.net_amount = result.net_amount
        line.save(update_fields=["tax_category", "tax_rate", "tax_exemption_reason", "net_amount"])

    document.seller_snapshot_sha256 = _store_snapshot(document, PartySnapshot.Role.SELLER, seller)
    document.buyer_snapshot_sha256 = _store_snapshot(document, PartySnapshot.Role.BUYER, buyer)
    document.regime = regime
    document.template = template_for(document)  # recorded: the archived PDF was rendered with it
    reasons = (lang.tax_note(b.exemption_reason) for b in totals.breakdown if b.exemption_reason)
    document.tax_note = "\n".join(dict.fromkeys(reasons))
    document.net_total = totals.tax_basis_total
    document.tax_total = totals.tax_total
    document.gross_total = totals.grand_total

    if number is None:
        sequence = SEQUENCE_TYPE.get(Type(document.doc_type), Type(document.doc_type))
        NumberSequence.objects.get_or_create(
            company=document.company, doc_type=sequence, defaults={"pattern": DEFAULT_PATTERNS[sequence]}
        )
        if problem := _later_year_problem(document):
            raise DocumentError(problem)
        try:
            number = allocate_number(document.company, sequence, document.issue_date)
            shared = [t for t in Type if SEQUENCE_TYPE.get(t, t) == sequence]
            imported = Document.objects.filter(company=document.company, doc_type__in=shared).exclude(imported_from="")
            while imported.filter(number=number).exists():  # e.g. RE-2026-0001 taken over from another program
                number = allocate_number(document.company, sequence, document.issue_date)
        except NumberingError as exc:
            raise DocumentError(str(exc)) from exc
    document.number = number
    document.status = Document.Status.FINALIZED
    document.locked_at = timezone.now()
    document.save()
    if renditions:
        try:
            create_renditions(document)
        except (RenditionError, ValueError) as exc:
            raise DocumentError(str(exc)) from exc  # rolls back the whole finalize transaction
    return document


def seal_imported(document: Document, *, number: str, source: str) -> Document:
    """Altbeleg: lock a draft built from another program's totals under its original number, without PDF.

    Same checks, taxes and immutability as ``finalize`` – but no number from Skontio's sequence (the document was
    numbered and sent by the other program) and no renditions (the original PDF lives there)."""
    number, source = number.strip()[:64], source.strip()[:40]
    if not number or not source:
        raise DocumentError("Ein Altbeleg braucht seine Originalnummer und die Quelle")
    with transaction.atomic():
        doc = Document.objects.select_for_update(of=("self",)).select_related("company", "customer").get(pk=document.pk)
        _require_draft(doc)
        if doc.customer is None or not doc.lines.exists():
            raise DocumentError("Ein Altbeleg braucht Kunde und Position")
        if Document.objects.filter(company=doc.company, doc_type=doc.doc_type, number=number).exists():
            raise DocumentError(f"Die Nummer {number} gibt es schon")
        doc.origin, doc.imported_from = Document.Origin.IMPORT, source
        regime = _regime(doc)
        lines, inputs = _line_inputs(doc, regime)
        totals = _calculate(doc, inputs)
        return _seal(doc, regime, lines, totals, _seller_data(doc.company), _buyer_data(doc.customer),
                     number=number, renditions=False)  # fmt: skip


def finalize(document: Document) -> Document:
    """Festschreiben: validate, resolve taxes, snapshot, number and lock in one transaction."""
    with transaction.atomic():
        # of=("self",): Postgres cannot lock the nullable side of the customer outer join
        doc = Document.objects.select_for_update(of=("self",)).select_related("company", "customer").get(pk=document.pk)
        _require_draft(doc)
        if not doc.lines.exists():
            raise DocumentError("Ein Dokument ohne Positionen kann nicht festgeschrieben werden")
        if doc.doc_type in INVOICE_TYPES and (root := _order_root(doc)) is not None:
            Document.objects.select_for_update().get(pk=root.pk)  # parallel invoices must see each other
        _validate(doc)
        if doc.doc_type == Type.FINAL_INVOICE:
            # lock the deducted partial invoices: two final invoices must not deduct the same one
            sources = doc.deductions.values_list("source_id", flat=True)
            list(Document.objects.select_for_update().filter(pk__in=sources))
            if problems := _deduction_problems(doc):
                raise DocumentError("; ".join(problems))
        if doc.doc_type in INVOICE_TYPES and doc.due_date is None:
            doc.due_date = _later(doc.issue_date, doc.customer.effective_payment_terms_days())  # BR-CO-25
        regime = _regime(doc)
        lines, inputs = _line_inputs(doc, regime)
        totals = _calculate(doc, inputs)
        return _seal(doc, regime, lines, totals, _seller_data(doc.company), _buyer_data(doc.customer))


# --- follow-up documents ----------------------------------------------------------------------


def _copy_lines(source: Document, target: Document) -> list[DocumentLine]:
    return [
        DocumentLine.objects.create(
            document=target,
            position=line.position,
            item=line.item,
            text=line.text,
            description=line.description,
            quantity=line.quantity,
            unit_code=line.unit_code,
            unit_price=line.unit_price,
            discount_percent=line.discount_percent,
            tax_treatment=line.tax_treatment,
            labor_percent=line.labor_percent,
            gross_unit_price=line.gross_unit_price,
            group=line.group,
        )
        for line in source.lines.all()
    ]


def convert_quote_to_invoice(
    quote: Document,
    *,
    issue_date: dt.date,
    service_date: dt.date | None = None,
    service_period: tuple[dt.date, dt.date] | None = None,
    created_by=None,
    origin: Document.Origin = Document.Origin.UI,
    idempotency_key: str = "",
) -> Document:
    quote = _require_basis(quote)  # never trust stale objects
    root = quote.parent if quote.parent is not None and quote.parent.doc_type == Type.QUOTE else quote
    if partials := [d for d in _standing_invoices(root) if d.doc_type == Type.PARTIAL_INVOICE]:
        raise DocumentError(
            f"Zu {quote.number} gibt es schon Abschlagsrechnungen ({', '.join(p.number for p in partials)}) – "
            "bitte eine Schlussrechnung erstellen, sie zieht diese ab"
        )
    with transaction.atomic():
        invoice = create_draft(
            quote.company,
            Type.INVOICE,
            quote.customer,
            issue_date=issue_date,
            service_date=service_date,
            service_period=service_period,
            created_by=created_by,
            origin=origin,
            idempotency_key=idempotency_key,
            language=quote.language,
            intro_text=quote.intro_text,
            closing_text=quote.closing_text,
            document_discount_percent=quote.document_discount_percent,
            parent=quote,
        )
        _copy_lines(quote, invoice)
    return invoice


def cancel_invoice(invoice: Document, *, issue_date: dt.date, reason: str, created_by=None) -> Document:
    """Stornorechnung: mirrors the original's taxes and party data, finalized immediately."""
    invoice = Document.objects.select_related("company", "customer").get(pk=invoice.pk)
    if invoice.doc_type not in INVOICE_TYPES or invoice.status != Document.Status.FINALIZED:
        raise DocumentError("Nur festgeschriebene Rechnungen können storniert werden")
    if not reason.strip():
        raise DocumentError("Für einen Storno ist ein Grund anzugeben")
    with transaction.atomic():
        # lock first: a Schlussrechnung being finalized right now locks its partial invoices too
        Document.objects.select_for_update().get(pk=invoice.pk)
        if final := _active_final_invoice(invoice):
            raise DocumentError(
                f"Abschlagsrechnung {invoice.number} ist in der Schlussrechnung {final.number} abgezogen – "
                "zuerst die Schlussrechnung stornieren"
            )
        if Document.objects.filter(parent=invoice, doc_type=Type.CANCELLATION).exists():
            raise DocumentError(f"Rechnung {invoice.number} ist bereits storniert")
        storno = Document.objects.create(
            company=invoice.company,
            doc_type=Type.CANCELLATION,
            customer=invoice.customer,
            parent=invoice,
            issue_date=issue_date,
            service_date=invoice.service_date,
            service_period_start=invoice.service_period_start,
            service_period_end=invoice.service_period_end,
            document_discount_percent=invoice.document_discount_percent,
            cancellation_reason=reason.strip(),
            language=invoice.language,
            template=invoice.template,
            created_by=created_by,
        )
        lines = _copy_lines(invoice, storno)
        for deduction in invoice.deductions.all():  # a cancelled Schlussrechnung releases its partial invoices
            PrepaymentDeduction.objects.create(
                document=storno,
                source=deduction.source,
                tax_category=deduction.tax_category,
                tax_rate=deduction.tax_rate,
                net_amount=deduction.net_amount,
                tax_amount=deduction.tax_amount,
            )
        original = {line.position: line for line in invoice.lines.all()}
        inputs = [
            LineInput(
                quantity=line.quantity,
                unit_price=line.unit_price,
                discount_percent=line.discount_percent,
                tax=ResolvedTax(
                    original[line.position].tax_category,
                    original[line.position].tax_rate,
                    original[line.position].tax_exemption_reason,
                ),
            )
            for line in lines
        ]
        snapshots = {s.role: s.data for s in invoice.party_snapshots.all()}
        return _seal(
            storno,
            Regime(invoice.regime),
            lines,
            _calculate(storno, inputs),
            snapshots[PartySnapshot.Role.SELLER],
            snapshots[PartySnapshot.Role.BUYER],
        )


# --- Abschlags- und Schlussrechnungen (§ 14 Abs. 5 UStG) -----------------------------------------


def stored_totals(document: Document) -> Totals:
    """Totals of a finalized document recomputed from its per-line tax snapshot (never current rates)."""
    inputs = [
        LineInput(
            quantity=line.quantity,
            unit_price=line.unit_price,
            discount_percent=line.discount_percent,
            tax=ResolvedTax(line.tax_category, line.tax_rate, line.tax_exemption_reason),
        )
        for line in document.lines.all()
    ]
    return calculate(inputs, document_discount_percent=document.document_discount_percent)


def labor_costs(document: Document, totals: Totals | None = None) -> LaborCosts:
    """Arbeitskosten of a document (§ 35a EStG), after the document discount, with their VAT."""
    lines = list(document.lines.all())
    if not any(line.labor_percent for line in lines):
        return LaborCosts(Decimal("0.00"), Decimal("0.00"))
    totals = totals or stored_totals(document)
    return compute_labor(lines, totals.lines, document.document_discount_percent)


def prepaid_total(document: Document) -> Decimal:
    """Gross amount of all deducted Abschlagsrechnungen (EN 16931 BT-113)."""
    if document.pk is None:
        return Decimal("0.00")
    totals = document.deductions.aggregate(net=Sum("net_amount"), tax=Sum("tax_amount"))
    return (totals["net"] or Decimal("0.00")) + (totals["tax"] or Decimal("0.00"))


def amount_due(document: Document) -> Decimal:
    """What the customer still has to pay according to the document (BT-115)."""
    return (document.gross_total or Decimal("0.00")) - prepaid_total(document)


def _is_cancelled(document: Document) -> bool:
    return document.children.filter(doc_type=Type.CANCELLATION).exists()


def _order_root(document: Document) -> Document | None:
    """The quote (or the order confirmation without one) this document bills, following ``parent``."""
    root, node = None, document.parent
    while node is not None:
        if node.doc_type in (Type.QUOTE, Type.ORDER_CONFIRMATION):
            root = node
        node = node.parent
    return root


def _standing_invoices(root: Document) -> list[Document]:
    """Finalized, not cancelled invoices of every kind that bill this quote."""
    found, level = [], [root.pk]
    while level:
        documents = list(Document.objects.filter(parent_id__in=level).prefetch_related("deductions"))
        level = [d.pk for d in documents]
        found += [
            d
            for d in documents
            if d.doc_type in INVOICE_TYPES and d.status == Document.Status.FINALIZED and not _is_cancelled(d)
        ]
    return found


def _counted(document: Document, net: Decimal) -> Decimal:
    """What counts against the order. A tax status correction that keeps the gross amount raises the net amount
    without billing anything more, so a replacement counts no higher than what it replaces."""
    old = document.replaces
    if old is None or net > old.gross_total + Decimal("0.05"):  # more than any correction can produce
        return net
    return min(net, _counted(old, old.net_total))


def _net_billed(document: Document) -> Decimal:
    """What this invoice adds: its amount without what a Schlussrechnung deducts."""
    net = _counted(document, document.net_total)
    return net - sum((d.net_amount for d in document.deductions.all()), Decimal(0))


def _draft_net(document: Document) -> Decimal | None:
    """Net total of a draft, rounded exactly as finalizing will do it (the net amount does not depend on tax)."""
    inputs = [
        LineInput(line.quantity, line.unit_price, ResolvedTax("S", Decimal(0)), line.discount_percent)
        for line in document.lines.all()
    ]
    try:
        net = calculate(inputs, document_discount_percent=document.document_discount_percent).tax_basis_total
    except (TaxError, ArithmeticError):
        return None  # reported by the other checks
    return _counted(document, net) - sum((d.net_amount for d in document.deductions.all()), Decimal(0))


def _ordered(root: Document) -> tuple[Decimal | None, str]:
    """What may be billed: the highest of the quote and its order confirmations. Several confirmations can be
    part orders, supplements or revisions; which one it is cannot be told, so they are not added up."""
    confirmations = Document.objects.filter(
        parent=root, doc_type=Type.ORDER_CONFIRMATION, status=Document.Status.FINALIZED
    )
    basis = max([root, *confirmations], key=lambda d: d.net_total or Decimal(0))
    return basis.net_total, basis.number


def _overbilled_problem(document: Document) -> str | None:
    """An order must not be billed twice. A single invoice may exceed it (extra work), but not together with
    others; a partial invoice never."""
    root = _order_root(document)
    if root is None:
        return None
    ordered, number = _ordered(root)
    if ordered is None:
        return None
    others = [d for d in _standing_invoices(root) if d.pk != document.pk]
    if document.doc_type == Type.FINAL_INVOICE:
        deducted = set(document.deductions.values_list("source_id", flat=True))
        if all(d.pk in deducted for d in others):
            return None
    elif not others and document.doc_type != Type.PARTIAL_INVOICE:
        return None
    wanted = _draft_net(document)
    if wanted is None:
        return None
    total = sum((_net_billed(d) for d in others), Decimal(0)) + wanted
    if total <= ordered + Decimal("0.05"):  # cents from rounding thirds
        return None
    return (
        f"Die Rechnungen zu {number} würden zusammen {total.quantize(CENT)} € netto ergeben, "
        f"beauftragt sind {ordered} €. Zusätzliche Leistungen bitte in einer Rechnung ohne Bezug auf das "
        "Angebot abrechnen."
    )


def _active_final_invoice(partial: Document) -> Document | None:
    """The finalized, not cancelled Schlussrechnung that deducts this partial invoice, if any."""
    for deduction in partial.deducted_in.filter(
        document__doc_type=Type.FINAL_INVOICE, document__status=Document.Status.FINALIZED
    ).select_related("document"):
        if not _is_cancelled(deduction.document):
            return deduction.document
    return None


def _deduction_problems(document: Document) -> list[str]:
    problems = []
    sources = {d.source for d in document.deductions.select_related("source")}
    if not sources:
        problems.append("Eine Schlussrechnung braucht mindestens eine abgezogene Abschlagsrechnung")
    for source in sources:
        if source.customer_id != document.customer_id:
            problems.append(f"Abschlagsrechnung {source.number} gehört zu einem anderen Kunden")
        if _is_cancelled(source):
            problems.append(f"Abschlagsrechnung {source.number} ist storniert")
        final = _active_final_invoice(source)
        if final is not None and final.pk != document.pk:
            problems.append(f"Abschlagsrechnung {source.number} ist bereits in {final.number} abgezogen")
    return problems


def eligible_partial_invoices(company, customer, *, exclude: Document | None = None) -> list[Document]:
    """Finalized partial invoices of the customer that can still be deducted (optionally not yet in ``exclude``)."""
    candidates = Document.objects.filter(
        company=company, customer=customer, doc_type=Type.PARTIAL_INVOICE, status=Document.Status.FINALIZED
    )
    if exclude is not None:
        candidates = candidates.exclude(deducted_in__document=exclude)
    return [c for c in candidates.order_by("issue_date", "pk") if not _is_cancelled(c) and not _active_final_invoice(c)]


def add_deduction(document: Document, partial: Document) -> list[PrepaymentDeduction]:
    """Deduct a finalized Abschlagsrechnung in a Schlussrechnung draft, per VAT category of the partial."""
    _require_draft(document)
    if document.doc_type != Type.FINAL_INVOICE:
        raise DocumentError("Abschlagsrechnungen werden nur in einer Schlussrechnung abgezogen")
    partial = Document.objects.get(pk=partial.pk)
    if partial.doc_type != Type.PARTIAL_INVOICE or partial.status != Document.Status.FINALIZED:
        raise DocumentError("Nur festgeschriebene Abschlagsrechnungen können abgezogen werden")
    if partial.company_id != document.company_id or partial.customer_id != document.customer_id:
        raise DocumentError(f"Abschlagsrechnung {partial.number} gehört zu einem anderen Kunden")
    if _is_cancelled(partial):
        raise DocumentError(f"Abschlagsrechnung {partial.number} ist storniert")
    if final := _active_final_invoice(partial):
        raise DocumentError(f"Abschlagsrechnung {partial.number} ist bereits in {final.number} abgezogen")
    if document.deductions.filter(source=partial).exists():
        raise DocumentError(f"Abschlagsrechnung {partial.number} ist bereits abgezogen")
    return [
        PrepaymentDeduction.objects.create(
            document=document,
            source=partial,
            tax_category=b.category,
            tax_rate=b.rate,
            net_amount=b.basis,
            tax_amount=b.tax,
        )
        for b in stored_totals(partial).breakdown
    ]


def remove_deduction(document: Document, partial: Document) -> None:
    _require_draft(document)
    document.deductions.filter(source=partial).delete()


def _partial_lines(quote: Document, *, percent: Decimal | None, net_amount: Decimal | None) -> list[dict]:
    """Split the requested share over the quote's tax treatments (proportional to their net amounts)."""
    lang = Lang(quote.language)
    title = lang.title(quote.doc_type)
    if (percent is None) == (net_amount is None):
        raise DocumentError("Entweder einen Prozentsatz oder einen Nettobetrag angeben")
    groups: dict[str, Decimal] = {}
    for line, result in zip(quote.lines.all(), stored_totals(quote).lines, strict=True):
        groups[line.tax_treatment] = groups.get(line.tax_treatment, Decimal("0")) + result.net_amount
    factor = Decimal("1") - Decimal(quote.document_discount_percent) / 100
    groups = {treatment: net * factor for treatment, net in groups.items()}
    total = sum(groups.values(), Decimal("0"))
    if total <= 0:
        raise DocumentError(f"{quote.get_doc_type_display()} {quote.number} hat keinen positiven Nettobetrag")
    if percent is not None:
        if not Decimal("0") < percent <= Decimal("100"):
            raise DocumentError("Der Abschlag muss zwischen 0 und 100 % liegen")
        share = percent / 100
        label = lang("down_payment_percent", percent=lang.quantity(percent), title=title, number=quote.number)
    else:
        if not Decimal("0") < net_amount <= total:
            raise DocumentError(f"Der Abschlag muss zwischen 0 und {total.quantize(CENT)} € (netto) liegen")
        share = net_amount / total
        label = lang("down_payment", title=title, number=quote.number)
    lines, remaining = [], (total * share).quantize(CENT)
    treatments = sorted(groups, key=lambda t: groups[t])
    for index, treatment in enumerate(treatments):
        # rounding difference goes into the largest group so the parts add up to the requested amount
        amount = remaining if index == len(treatments) - 1 else (groups[treatment] * share).quantize(CENT)
        remaining -= amount
        suffix = f" ({lang.treatment(treatment)})" if len(groups) > 1 else ""
        lines.append(
            {
                "text": label + suffix,
                "quantity": Decimal("1"),
                "unit_code": "LS",
                "unit_price": amount,
                "tax_treatment": TaxTreatment(treatment),
            }
        )
    return lines


def _require_basis(basis: Document) -> Document:
    """A finalized quote or order confirmation, freshly loaded."""
    basis = Document.objects.select_related("company", "customer").get(pk=basis.pk)
    if basis.doc_type not in BASIS_TYPES or basis.status != Document.Status.FINALIZED:
        raise DocumentError("Nur aus festgeschriebenen Angeboten oder Auftragsbestätigungen")
    return basis


def _related_basis_ids(basis: Document) -> set[int]:
    """Quote and its order confirmations belong to the same order (Abschläge may hang on either)."""
    quote_id = basis.parent_id if basis.doc_type == Type.ORDER_CONFIRMATION and basis.parent_id else basis.pk
    confirmations = Document.objects.filter(parent_id=quote_id, doc_type=Type.ORDER_CONFIRMATION)
    return {quote_id, basis.pk, *confirmations.values_list("pk", flat=True)}


def open_partials_for(basis: Document) -> list[Document]:
    ids = _related_basis_ids(basis)
    return [p for p in eligible_partial_invoices(basis.company, basis.customer) if p.parent_id in ids]


def create_delivery_note(basis: Document, *, issue_date: dt.date, created_by=None) -> Document:
    """Lieferschein as a draft copy of a finalized quote, order confirmation or invoice (no prices printed)."""
    basis = Document.objects.select_related("company", "customer").get(pk=basis.pk)
    if basis.doc_type not in DELIVERY_BASES or basis.status != Document.Status.FINALIZED:
        raise DocumentError(
            "Ein Lieferschein entsteht aus einem festgeschriebenen Angebot, Auftrag oder einer Rechnung"
        )
    with transaction.atomic():
        note = create_draft(
            basis.company,
            Type.DELIVERY_NOTE,
            basis.customer,
            issue_date=issue_date,
            service_date=basis.service_date,
            service_period=(
                (basis.service_period_start, basis.service_period_end) if basis.service_period_start else None
            ),
            created_by=created_by,
            language=basis.language,
            parent=basis,
        )
        _copy_lines(basis, note)
    return note


def create_order_confirmation(
    quote: Document,
    *,
    issue_date: dt.date,
    created_by=None,
    origin: Document.Origin = Document.Origin.UI,
    idempotency_key: str = "",
) -> Document:
    """Auftragsbestätigung as a draft copy of a finalized quote."""
    quote = _require_basis(quote)
    if quote.doc_type != Type.QUOTE:
        raise DocumentError("Eine Auftragsbestätigung entsteht aus einem Angebot")
    with transaction.atomic():
        confirmation = create_draft(
            quote.company,
            Type.ORDER_CONFIRMATION,
            quote.customer,
            issue_date=issue_date,
            service_date=quote.service_date,
            service_period=(
                (quote.service_period_start, quote.service_period_end) if quote.service_period_start else None
            ),
            created_by=created_by,
            origin=origin,
            idempotency_key=idempotency_key,
            language=quote.language,
            intro_text=quote.intro_text,
            closing_text=quote.closing_text,
            document_discount_percent=quote.document_discount_percent,
            parent=quote,
        )
        _copy_lines(quote, confirmation)
    return confirmation


def create_partial_invoice(
    quote: Document,
    *,
    issue_date: dt.date,
    percent: Decimal | None = None,
    net_amount: Decimal | None = None,
    service_date: dt.date | None = None,
    service_period: tuple[dt.date, dt.date] | None = None,
    created_by=None,
    origin: Document.Origin = Document.Origin.UI,
    idempotency_key: str = "",
) -> Document:
    """Abschlagsrechnung over a share of a finalized quote (one position per tax treatment)."""
    quote = _require_basis(quote)
    with transaction.atomic():
        partial = create_draft(
            quote.company,
            Type.PARTIAL_INVOICE,
            quote.customer,
            issue_date=issue_date,
            service_date=service_date,
            service_period=service_period,
            created_by=created_by,
            origin=origin,
            idempotency_key=idempotency_key,
            language=quote.language,
            parent=quote,
        )
        for line in _partial_lines(quote, percent=percent, net_amount=net_amount):
            add_line(partial, **line)
    return partial


def create_final_invoice(
    quote: Document,
    *,
    issue_date: dt.date,
    service_date: dt.date | None = None,
    service_period: tuple[dt.date, dt.date] | None = None,
    created_by=None,
    origin: Document.Origin = Document.Origin.UI,
    idempotency_key: str = "",
) -> Document:
    """Schlussrechnung over the whole quote, deducting every open Abschlagsrechnung for it."""
    quote = _require_basis(quote)
    with transaction.atomic():
        final = create_draft(
            quote.company,
            Type.FINAL_INVOICE,
            quote.customer,
            issue_date=issue_date,
            service_date=service_date,
            service_period=service_period,
            created_by=created_by,
            origin=origin,
            idempotency_key=idempotency_key,
            language=quote.language,
            intro_text=quote.intro_text,
            closing_text=quote.closing_text,
            document_discount_percent=quote.document_discount_percent,
            parent=quote,
        )
        _copy_lines(quote, final)
        partials = open_partials_for(quote)
        if not partials:
            raise DocumentError(
                f"Zu {quote.get_doc_type_display()} {quote.number} gibt es keine offene Abschlagsrechnung"
            )
        for partial in partials:
            add_deduction(final, partial)
    return final


# --- retention --------------------------------------------------------------------------------


def redact_party_snapshot(document: Document, role: PartySnapshot.Role) -> PartySnapshot:
    """Remove personal data after the retention period; the locked document keeps the hash."""
    snapshot = PartySnapshot.objects.get(document=document, role=role)
    snapshot.data = {"redacted": True}
    snapshot.redacted_at = timezone.now()
    snapshot.save(update_fields=["data", "redacted_at"])
    return snapshot
