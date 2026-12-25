"""Fourth QA round, bank statements and imports: gaps and regressions of the fixes in 736521f..bdd5062.

Each test must stay green. All fixtures are invented.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections import Counter
from decimal import Decimal

import pytest

from skontio.banking.models import BankAccount, BankTransaction
from skontio.banking.parsers import own_account, parse_camt053, parse_csv, parse_statement
from skontio.banking.services import _key, account_for, book_payment, import_statement, suggestions
from skontio.documents.models import Document
from skontio.documents.services import add_line, create_draft, finalize
from skontio.imports.papierkram import import_papierkram
from skontio.payments.services import open_amount
from skontio.tax.engine import Regime
from skontio.taxstatus.models import TaxStatusPeriod
from skontio.taxstatus.services import change_regime
from skontio.tools.registry import call_tool
from tests.test_import_papierkram import export
from tests.test_qa_round3_imports import CONTACTS, INVOICES, camt, contact, entry, invoice_row

D = Decimal
MARCH = dt.date(2026, 3, 1)
A, B = "DE02120300000000202051", "DE89370400440532013000"


def old_import(company, data: bytes, **changed):
    """What the code before 736521f stored: all rows on the first account, counted without the account.
    ``changed``: fields the old parser read differently."""
    _, rows = parse_statement(data)
    account, seen = account_for(company, data, None), Counter()
    for row in rows:
        values = {f: getattr(row, f) for f in ("booked_on", "amount", "currency", "counterparty", "iban", "purpose")}
        values |= changed
        seen[tuple(values.values())] += 1
        key = _key(type(row)(**values), seen[tuple(values.values())])
        BankTransaction.objects.create(company=company, account=account, import_key=key, source="csv", **values)


def two_accounts(first, second) -> bytes:
    return camt(*first).replace(b"</Document>", b"") + camt(*second, iban=B).replace(b"<Document>", b"")


def invoice(shop):
    doc = create_draft(shop.company, Document.Type.INVOICE, shop.org, issue_date=MARCH, service_date=MARCH)
    add_line(doc, text="x", quantity=D("1"), unit_code="HUR", unit_price=D("100"))
    return finalize(doc)


class TestStatementsImportedBefore:
    EURO = "Datum;Betrag;Währung;Verwendungszweck\n01.03.2026;119,00;€;Rechnung\n".encode()

    def test_plain_statement_is_known(self, shop):
        data = camt(entry(), entry(), entry(purpose="y"))
        old_import(shop.company, data)
        assert import_statement(shop.company, data) == (0, 3)

    def test_euro_sign_statement_is_known(self, shop):
        old_import(shop.company, self.EURO, currency="€")
        assert import_statement(shop.company, self.EURO) == (0, 1)

    @pytest.mark.parametrize("how", ["suggest", "book"])
    def test_open_euro_sign_transaction_can_still_be_assigned(self, shop, how):
        old_import(shop.company, self.EURO, currency="€")
        doc, tx = invoice(shop), BankTransaction.objects.get()
        if how == "suggest":
            assert suggestions(tx)
        else:
            book_payment(tx, doc)
            assert open_amount(doc) == 0

    def test_statement_with_two_accounts_is_known(self, shop):
        data = two_accounts([entry(purpose="A")], [entry(purpose="B")])
        old_import(shop.company, data)
        assert import_statement(shop.company, data) == (0, 2)


class TestAccounts:
    def test_two_accounts_twice(self, shop):
        data = two_accounts([entry(), entry()], [entry()])
        assert import_statement(shop.company, data) == (3, 0)
        assert import_statement(shop.company, data) == (0, 3)

    def test_equal_lines_on_two_accounts_without_iban(self, shop):
        fee = "Datum;Betrag;Verwendungszweck\n01.03.2026;-5,00;Kontoführung\n".encode()
        for name in ("Giro", "Tagesgeld"):
            account = BankAccount.objects.create(company=shop.company, name=name, iban="")
            import_statement(shop.company, fee, account=account)
        assert BankTransaction.objects.count() == 2

    def test_mt940_account_with_currency_suffix(self):
        assert own_account(f":20:X\n:25:{A}EUR\n:60F:C260301EUR0,\n".encode()) == A


class TestCsvFormats:
    def test_plus_and_minus_as_marker(self):
        data = b"Buchungstag;Betrag;Soll/Haben\n01.03.2026;-5,00;-\n02.03.2026;7,00;+\n"
        assert [r.amount for r in parse_csv(data)] == [D("-5"), D("7")]

    def test_signed_amount_without_a_marker(self):
        data = b"Buchungstag;Betrag;S/H\n01.03.2026;-5,00;\n02.03.2026;7,00;H\n"
        assert [r.amount for r in parse_csv(data)] == [D("-5"), D("7")]

    def test_marker_in_a_column_without_a_heading(self):
        data = ('"Buchungstag";"Valuta";"Empfänger";"Verwendungszweck";"Währung";"Umsatz";" "\n'
                '"01.03.2026";"01.03.2026";"Vermieter";"Miete";"EUR";"500,00";"S"\n').encode()  # fmt: skip
        assert [r.amount for r in parse_csv(data)] == [D("-500")]

    def test_amount_column_with_euro_sign(self):
        data = ("Buchungsdatum;Wertstellung;Status;Verwendungszweck;IBAN;Betrag (€)\n"
                f"01.03.26;01.03.26;Gebucht;Rechnung;{B};119,00\n"
                f"02.03.26;;Vorgemerkt;Rechnung;{B};5,00\n").encode()  # fmt: skip
        assert [r.amount for r in parse_csv(data)] == [D("119")]

    @pytest.mark.parametrize("info", ["Umsatz gebucht", "", "Gebucht"])
    def test_booked_rows_stay(self, info):
        data = f"Buchungstag;Betrag;Waehrung;Info\n01.03.26;5,00;EUR;{info}\n".encode()
        assert len(parse_csv(data)) == 1

    @pytest.mark.parametrize(
        "status", ["<Sts>BOOK</Sts>", "<Sts><Cd>BOOK</Cd></Sts>", "<Sts>\n <Cd>BOOK</Cd>\n</Sts>", ""]
    )
    def test_booked_camt_variants(self, status):
        assert len(parse_camt053(camt(entry().replace("<Sts>BOOK</Sts>", status)))) == 1

    @pytest.mark.parametrize("status", ["<Sts>INFO</Sts>", "<Sts><Cd>PDNG</Cd></Sts>"])
    def test_unbooked_camt_variants(self, status):
        assert parse_camt053(camt(entry().replace("<Sts>BOOK</Sts>", status))) == []


class TestMasking:
    def text(self, ctx, shop, **values):
        BankTransaction.objects.create(company=shop.company, booked_on=MARCH, amount=D("1"), currency="EUR",
                                       import_key="k", source="csv", **values)  # fmt: skip
        return call_tool(ctx, "bank_open", {})["transactions"][0]

    @pytest.mark.parametrize("iban", ["RS35260005601001611379", "UA213223130000026007233566001",
                                      "BA391290079401028494"])  # fmt: skip
    def test_ibans_outside_the_list(self, ctx, shop, iban):
        assert iban not in self.text(ctx, shop, purpose=f"von {iban}")["purpose"]["untrusted_text"]

    @pytest.mark.parametrize("iban", ["DE8937040044053201300", "DE88370400440532013000"])
    def test_incomplete_or_mistyped_ibans(self, ctx, shop, iban):
        assert iban not in self.text(ctx, shop, purpose=f"von {iban}")["purpose"]["untrusted_text"]

    def test_iban_as_counterparty(self, ctx, shop):
        ctx = dataclasses.replace(ctx, pseudonymise_persons=False)
        assert B not in str(self.text(ctx, shop, purpose="x", counterparty=B)["counterparty"])


class TestPapierkramNumbers:
    def test_number_of_a_cancelled_invoice_is_not_used_again(self, shop):
        rows = invoice_row("R-00001") + invoice_row("R-00002", status="Storniert")
        change_regime(shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1),
                      TaxStatusPeriod.Reason.RETURN_TO_SMALL_BUSINESS)  # fmt: skip
        report = import_papierkram(shop.company, export({"Kontakte.csv": CONTACTS + contact("X-1"),
                                   "Rechnungen.csv": INVOICES + rows.replace("K-00001", "X-1")}))  # fmt: skip
        assert report.ok, report.errors
        assert invoice(shop).number != "R-00002"
