"""Bankumsätze: import without duplicates, suggest matches, book with one confirmation.

Suggestions only – a payment is recorded (or an expense marked paid) when a person confirms.
Incoming money is matched to open invoices by invoice number in the purpose (strong), by exact
open amount, and by customer name; outgoing money to unpaid expenses with the same amount.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import re
from collections import Counter
from dataclasses import dataclass, replace
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from skontio.audit.services import record
from skontio.banking.models import BankAccount, BankRule, BankTransaction
from skontio.banking.parsers import Row, StatementError, currency_code, own_account, parse_statement
from skontio.documents.models import INVOICE_TYPES, Document
from skontio.expenses.models import Expense
from skontio.expenses.services import update_expense
from skontio.payments.models import Payment
from skontio.payments.services import open_amount, record_payment, reverse_payment
from skontio.recurring.models import RecurringInvoice, RecurringRun

MAX_BYTES = 10 * 1024 * 1024


class BankingError(ValueError):
    pass


def _key(row: Row, occurrence: int) -> str:
    raw = "|".join([row.booked_on.isoformat(), str(row.amount), row.currency, row.counterparty, row.iban, row.purpose])
    return hashlib.sha256(f"{raw}|{occurrence}".encode()).hexdigest()


def _drop_currency_suffix(company, iban: str) -> None:
    """Up to 0.8.1 an MT940 ``:25:<IBAN>EUR`` made an account "<IBAN>EUR". It is the same account."""
    for old in BankAccount.objects.filter(company=company, iban__in=[iban + c for c in ("EUR", "USD", "CHF", "GBP")]):
        current = BankAccount.objects.filter(company=company, iban=iban).first()
        if current is None:
            old.iban = iban
            old.save(update_fields=["iban"])
        else:
            BankTransaction.objects.filter(account=old).update(account=current)


def account_for(company, data: bytes, account: BankAccount | None, own: str = "") -> BankAccount:
    """The own account a statement belongs to: the chosen one (must match the file's IBAN), the one
    with the file's IBAN (created if new), or – if the file names none – the only account there is."""
    own = own or own_account(data)
    if own:
        _drop_currency_suffix(company, own)
        if account is not None:
            account.refresh_from_db()
    if account is not None:
        if account.company_id != company.id:
            raise BankingError("Unbekanntes Konto.")
        if own and account.iban and own != account.iban:
            raise BankingError(f"Die Datei gehört zum Konto {own}, nicht zu „{account.name}“.")
        if own and not account.iban:
            account.iban = own
            account.save(update_fields=["iban"])
        return account
    if own:
        found, created = BankAccount.objects.get_or_create(
            company=company, iban=own, defaults={"name": f"Konto …{own[-4:]}"}
        )
        return found
    accounts = list(BankAccount.objects.filter(company=company, active=True)[:2])
    if len(accounts) == 1:
        return accounts[0]
    if not accounts:
        iban = (company.iban or "").replace(" ", "").upper()
        return BankAccount.objects.get_or_create(company=company, iban=iban, defaults={"name": "Girokonto"})[0]
    raise BankingError("Die Datei nennt kein Konto – bitte beim Import das Konto auswählen.")


def _identity(row: Row) -> tuple:
    return (row.booked_on, row.amount, row.currency, row.counterparty, row.iban, row.purpose)


class _KnownKeys:
    """Which rows of a statement are stored already.

    The key is made of the line and its repetition count, without the account. A line that is equal on another
    account therefore gets the account mixed in. Imports of earlier versions counted over all accounts of a file,
    stored everything on the first one and kept "€" as currency; those rows are recognised too.
    """

    def __init__(self, company, accounts: dict[str, BankAccount], rows: list[Row]):
        self.existing: dict[str, set[tuple]] = {}
        stored = BankTransaction.objects.filter(company=company)
        for key, pk, iban in stored.values_list("import_key", "account_id", "account__iban"):
            self.existing.setdefault(key, set()).add((pk, iban or ""))
        # keys that each account of this file has itself
        self.claimed: dict[int, set[str]] = {}
        self.span: dict[int, tuple] = {}  # first and last booking day of each account in this file
        per_account: Counter = Counter()
        for row in rows:
            target = accounts[row.account]
            first, last = self.span.get(target.pk, (row.booked_on, row.booked_on))
            self.span[target.pk] = (min(first, row.booked_on), max(last, row.booked_on))
            per_account[row.account, _identity(row)] += 1
            for variant in self._spellings(row):
                self.claimed.setdefault(target.pk, set()).add(_key(variant, per_account[row.account, _identity(row)]))
        self.per_account: Counter = Counter()
        self.overall: Counter = Counter()

    @staticmethod
    def _spellings(row: Row) -> list[Row]:
        return [row, replace(row, currency="€")] if row.currency == "EUR" else [row]

    def add(self, key: str, account: BankAccount) -> None:
        self.existing.setdefault(key, set()).add((account.pk, account.iban))

    def _here(self, key: str, target: BankAccount) -> bool:
        return any(
            pk is None or pk == target.pk or bool(iban) != bool(target.iban) or (iban and iban == target.iban)
            for pk, iban in self.existing.get(key, ())
        )

    def _misfiled(self, key: str, target: BankAccount, day) -> bool:
        return any(
            pk != target.pk
            and pk in self.claimed
            and self.span[pk][0] <= day <= self.span[pk][1]
            and key not in self.claimed[pk]
            for pk, _ in self.existing.get(key, ())
        )

    def new_key(self, row: Row, target: BankAccount) -> str | None:
        """The key to store the row under, or None if it is known."""
        self.per_account[row.account, _identity(row)] += 1
        self.overall[_identity(row)] += 1
        occurrence = self.per_account[row.account, _identity(row)]
        other = target.iban or f"account:{target.pk}"
        for variant in self._spellings(row):
            key = _key(variant, occurrence)
            # "account:<pk>": stored while the account had no IBAN yet
            suffixed = (hashlib.sha256(f"{key}|{o}".encode()).hexdigest() for o in (other, f"account:{target.pk}"))
            if self._here(key, target) or any(k in self.existing for k in suffixed):
                return None
            overall = _key(variant, self.overall[_identity(row)])
            if any(self._misfiled(k, target, row.booked_on) for k in (key, overall)):
                return None
        key = _key(row, occurrence)
        return hashlib.sha256(f"{key}|{other}".encode()).hexdigest() if key in self.existing else key


def import_statement(company, data: bytes, *, user=None, account: BankAccount | None = None) -> tuple[int, int]:
    """Return (new, already known). Identical lines inside one file are kept apart by their count."""
    if len(data) > MAX_BYTES:
        raise BankingError("Die Datei ist größer als 10 MB.")
    try:
        source, rows = parse_statement(data)
    except StatementError as exc:
        raise BankingError(str(exc)) from exc
    created = known = 0
    with transaction.atomic():
        accounts = {own: account_for(company, data, account, own) for own in dict.fromkeys(r.account for r in rows)}
        if not rows:
            account_for(company, data, account)
        known_keys = _KnownKeys(company, accounts, rows)
        for row in rows:
            target = accounts[row.account]
            key = known_keys.new_key(row, target)
            if key is None:
                known += 1
                continue
            BankTransaction.objects.create(
                company=company,
                account=target,
                booked_on=row.booked_on,
                amount=row.amount,
                currency=row.currency,
                counterparty=row.counterparty,
                iban=row.iban,
                purpose=row.purpose,
                import_key=key,
                source=source,
                imported_by=user,
            )
            known_keys.add(key, target)
            created += 1
        record(
            "bank.import", actor=user, company=company,
            data={"source": source, "new": created, "known": known, "accounts": [a.pk for a in accounts.values()]},
        )  # fmt: skip
    return created, known


@dataclass(frozen=True)
class Suggestion:
    target: Document | Expense
    amount: Decimal
    reason: str
    score: int


def _compact(value: str) -> str:
    return re.sub(r"[\s\-_/]", "", value).upper()


def suggestions(tx: BankTransaction, limit: int = 3) -> list[Suggestion]:
    if tx.done:
        return []
    if tx.amount > 0:
        purpose, counterparty = _compact(tx.purpose), tx.counterparty.lower()
        found = []
        invoices = (
            Document.objects.filter(company=tx.company, doc_type__in=INVOICE_TYPES, status=Document.Status.FINALIZED)
            .exclude(children__doc_type=Document.Type.CANCELLATION)
            .select_related("customer")
        )
        for invoice in invoices:
            if tx.currency and invoice.currency != currency_code(tx.currency):
                continue
            due = open_amount(invoice)
            if due <= 0:
                continue
            score, reasons = 0, []
            if invoice.number and _compact(invoice.number) in purpose:
                score += 10
                reasons.append("Rechnungsnummer im Verwendungszweck")
            if due == tx.amount:
                score += 5
                reasons.append("Betrag passt genau")
            if invoice.customer and invoice.customer.name.lower() in counterparty:
                score += 2
                reasons.append("Kundenname")
            if score >= 5 and tx.amount <= due:
                found.append(Suggestion(invoice, due, ", ".join(reasons), score))
        # the oldest open invoice first: standing orders usually pay the oldest month
        return sorted(found, key=lambda s: (-s.score, _age(s.target)))[:limit]
    expenses = Expense.objects.filter(
        company=tx.company, paid_on__isnull=True, cancelled_at__isnull=True, gross_amount=-tx.amount
    ).order_by("receipt_date")
    return [Suggestion(e, e.gross_amount, "Betrag passt, noch unbezahlt", 5) for e in expenses[:limit]]


def _claim_open(tx: BankTransaction) -> None:
    """Lock the transaction and look again: a second click or another request may have assigned it."""
    fresh = BankTransaction.objects.select_for_update().get(pk=tx.pk)
    if fresh.done:
        raise BankingError("Dieser Umsatz ist bereits zugeordnet.")


def book_payment(tx: BankTransaction, invoice: Document, *, user=None) -> Payment:
    if tx.done:
        raise BankingError("Dieser Umsatz ist bereits zugeordnet.")
    if tx.amount <= 0 or invoice.company_id != tx.company_id:
        raise BankingError("Nur Zahlungseingänge lassen sich einer Rechnung zuordnen.")
    if tx.currency and currency_code(tx.currency) != invoice.currency:
        raise BankingError(f"Der Umsatz ist in {tx.currency}, die Rechnung in {invoice.currency}.")
    with transaction.atomic():
        _claim_open(tx)
        payment = record_payment(
            invoice,
            tx.amount,
            tx.booked_on,
            method=Payment.Method.BANK_TRANSFER,
            note=f"Bankumsatz: {tx.counterparty} {tx.purpose}"[:300],
            created_by=user,
        )
        tx.payment = payment
        tx.save(update_fields=["payment"])
        _learn_payer(tx, invoice, user=user)
        record(
            "bank.match",
            actor=user,
            company=tx.company,
            entity="document",
            entity_id=invoice.pk,
            data={"transaction": tx.pk, "amount": str(tx.amount)},
        )
    return payment


def _number_in(number: str, purpose: str) -> bool:
    """The invoice number as a whole in the purpose: RE-2026-1 must not match RE-2026-10."""
    chars = [c for c in number.upper() if c.isalnum()]
    if not chars:
        return False
    pattern = r"[\s\-_/.]*".join(re.escape(c) for c in chars)  # banks and payers add or drop separators
    return re.search(rf"(?<![0-9A-Z]){pattern}(?![0-9])", purpose.upper()) is not None


def normalise_iban(value: str) -> str:
    return re.sub(r"\s", "", value or "").upper()


def series_of(invoice: Document) -> RecurringInvoice | None:
    """The recurring invoice (Abo, Dauerauftrag) an invoice was generated from, if any."""
    run = RecurringRun.objects.filter(document=invoice).select_related("recurring").first()
    if run:
        return run.recurring
    return RecurringInvoice.objects.filter(source=invoice).order_by("pk").first()


def _age(invoice: Document) -> tuple:
    """Which month an invoice is for: caught-up recurring invoices share their issue date, not their period."""
    day = invoice.service_period_start or invoice.service_date or invoice.issue_date or dt.date.max
    return day, invoice.number or ""


def _oldest_open_of_payer(company, iban: str) -> Document | None:
    """Dauerauftrag: the oldest open invoice of the series this IBAN pays."""
    series = RecurringInvoice.objects.filter(company=company, payer_iban=iban)
    candidates = Document.objects.filter(
        Q(pk__in=RecurringRun.objects.filter(recurring__in=series).values("document"))
        | Q(pk__in=series.exclude(source=None).values("source")),
        status=Document.Status.FINALIZED,
    ).exclude(children__doc_type=Document.Type.CANCELLATION)
    return next((invoice for invoice in sorted(candidates, key=_age) if open_amount(invoice) > 0), None)


def auto_match(company, *, transactions=None) -> int:
    """Book incoming payments that are unambiguous; everything else stays a suggestion. Two rules:

    1. Invoice number in the purpose, amount equal to what is open, exactly one such invoice.
    2. Dauerauftrag: no invoice number in the purpose, the payer's IBAN is known for a recurring invoice,
       and the amount equals what is open on the **oldest** open invoice of that series.

    Only when the company switched it on."""
    if not company.auto_match_payments:
        return 0
    open_tx = BankTransaction.objects.filter(
        company=company, amount__gt=0, ignored=False, payment__isnull=True, expense__isnull=True
    )
    if transactions is not None:
        open_tx = open_tx.filter(pk__in=[tx.pk for tx in transactions])
    invoices = list(
        Document.objects.filter(company=company, doc_type__in=INVOICE_TYPES, status=Document.Status.FINALIZED)
        .exclude(children__doc_type=Document.Type.CANCELLATION)
        .exclude(number="")
    )
    booked = 0
    for tx in open_tx.order_by("booked_on", "pk"):
        same_currency = [inv for inv in invoices if inv.currency == currency_code(tx.currency or inv.currency)]
        numbered = [inv for inv in same_currency if _number_in(inv.number, tx.purpose)]
        if numbered:  # the payer named an invoice: only that rule applies
            matches = [inv for inv in numbered if open_amount(inv) == tx.amount]
            target, rule = (matches[0], "number") if len(matches) == 1 else (None, "")
        else:
            oldest = _oldest_open_of_payer(company, normalise_iban(tx.iban)) if tx.iban else None
            target, rule = (oldest, "standing_order") if oldest and open_amount(oldest) == tx.amount else (None, "")
        if target is None or target.currency != currency_code(tx.currency or target.currency):
            continue
        with transaction.atomic():
            book_payment(tx, target, user=None)
            tx.auto_matched = True
            tx.save(update_fields=["auto_matched"])
            record(
                "bank.auto_match", company=company, entity="document", entity_id=target.pk,
                data={"transaction": tx.pk, "amount": str(tx.amount), "rule": rule},
            )  # fmt: skip
        booked += 1
    return booked


def unmatch(tx: BankTransaction, *, user=None) -> None:
    """Take back an assignment to an invoice: counter-booking (GoBD), the transaction is open again."""
    if tx.payment_id is None:
        raise BankingError("Dieser Umsatz ist keiner Rechnung zugeordnet.")
    with transaction.atomic():
        payment = tx.payment
        # dated like the booking it takes back, so that the income of that year is right again
        reverse_payment(payment, reason="Zuordnung des Bankumsatzes zurückgenommen", on=payment.received_on,
                        created_by=user)  # fmt: skip
        tx.payment, tx.auto_matched = None, False
        tx.save(update_fields=["payment", "auto_matched"])
        record(
            "bank.unmatch", actor=user, company=tx.company, entity="document", entity_id=payment.document_id,
            data={"transaction": tx.pk, "amount": str(tx.amount)},
        )  # fmt: skip


def _learn_payer(tx: BankTransaction, invoice: Document, *, user=None) -> None:
    """First payment for a recurring invoice: remember who pays it (Dauerauftrag)."""
    iban = normalise_iban(tx.iban)
    series = series_of(invoice)
    if not iban or series is None or series.payer_iban:
        return
    series.payer_iban = iban
    series.save(update_fields=["payer_iban"])
    record("recurring.payer_learned", actor=user, company=tx.company, entity="recurring_invoice",
           entity_id=series.pk, data={"iban": iban})  # fmt: skip


def link_expense(tx: BankTransaction, expense: Expense, *, user=None) -> Expense:
    if tx.done:
        raise BankingError("Dieser Umsatz ist bereits zugeordnet.")
    if tx.amount >= 0 or expense.company_id != tx.company_id:
        raise BankingError("Nur Abbuchungen lassen sich einer Ausgabe zuordnen.")
    with transaction.atomic():
        _claim_open(tx)
        if expense.paid_on is None:
            update_expense(expense, user=user, paid_on=tx.booked_on)
        tx.expense = expense
        tx.save(update_fields=["expense"])
        record(
            "bank.match",
            actor=user,
            company=tx.company,
            entity="expense",
            entity_id=expense.pk,
            data={"transaction": tx.pk, "amount": str(tx.amount)},
        )
    return expense


def ignore(tx: BankTransaction, *, user=None) -> None:
    """Private or irrelevant line (e.g. own transfer) – kept, but no longer offered for matching."""
    tx.ignored = not tx.ignored
    tx.save(update_fields=["ignored"])
    record(
        "bank.ignore" if tx.ignored else "bank.unignore",
        actor=user,
        company=tx.company,
        data={"transaction": tx.pk},
    )


# --- Zuordnungsregeln -----------------------------------------------------------------------------

RULE_TEXT = 100


def create_rule(company, *, user=None, **fields) -> BankRule:
    allowed = {"counterparty_contains", "purpose_contains", "direction", "action", "category", "supplier"}
    if set(fields) - allowed:
        raise BankingError("Unbekannte Felder.")
    rule = BankRule(company=company, **fields)
    rule.counterparty_contains = " ".join(rule.counterparty_contains.split())[:RULE_TEXT]
    rule.purpose_contains = " ".join(rule.purpose_contains.split())[:RULE_TEXT]
    rule.supplier = " ".join(rule.supplier.split())[:200]
    if not (rule.counterparty_contains or rule.purpose_contains):
        raise BankingError("Bitte Gegenpartei oder Verwendungszweck angeben – eine leere Regel passt auf alles.")
    if rule.direction not in BankRule.Direction.values or rule.action not in BankRule.Action.values:
        raise BankingError("Unbekannte Richtung oder Aktion.")
    if rule.action == BankRule.Action.EXPENSE:
        if rule.category not in Expense.Category.values:
            raise BankingError("Bitte eine Kategorie für die Ausgabe wählen.")
        if rule.direction == BankRule.Direction.IN:
            raise BankingError("Ausgaben passen nur zu Ausgängen.")
    else:
        rule.category, rule.supplier = "", ""
    rule.save()
    record(
        "bank.rule_create", actor=user, company=company, entity="bank_rule", entity_id=rule.pk, data={"rule": str(rule)}
    )
    return rule


def rule_for(tx: BankTransaction, rules: list[BankRule]) -> BankRule | None:
    """The first rule that matches an open transaction (rules are checked in the order they were made)."""
    if tx.done:
        return None
    return next((rule for rule in rules if rule.matches(tx)), None)


def apply_ignore_rules(company, *, user=None) -> int:
    """Ignore every open transaction an ignore rule matches (a person clicked the button)."""
    rules = list(BankRule.objects.filter(company=company))
    count = 0
    with transaction.atomic():
        open_tx = BankTransaction.objects.select_for_update().filter(
            company=company, ignored=False, payment__isnull=True, expense__isnull=True
        )
        for tx in open_tx:
            rule = rule_for(tx, rules)
            if rule is not None and rule.action == BankRule.Action.IGNORE:
                tx.ignored = True
                tx.save(update_fields=["ignored"])
                count += 1
        if count:
            record("bank.rules_applied", actor=user, company=company, data={"ignored": count})
    return count
