"""Fifth QA round: gaps and regressions of the fixes in 9a56b9e.

xfail: accepted limits, not to be fixed. All fixtures are invented.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from django.utils import timezone

from skontio.banking.models import BankAccount, BankTransaction
from skontio.banking.parsers import parse_csv, parse_statement
from skontio.banking.services import _key, auto_match, import_statement
from skontio.documents.models import Document
from skontio.documents.services import DocumentError, create_order_confirmation, finalize
from skontio.dunning import services as dunning
from skontio.payments.services import open_amount, record_payment, reverse_payment
from skontio.recurring.models import RecurringRun
from skontio.recurring.services import create_from_invoice, generate_due
from skontio.tax.engine import Regime
from skontio.taxstatus.corrections import correct_invoice
from skontio.taxstatus.models import TaxStatusPeriod
from skontio.taxstatus.services import change_regime
from skontio.tools.workbench import mask_ibans
from tests.test_qa_round3_imports import camt, entry
from tests.test_qa_round4_bank import A, B, old_import, two_accounts
from tests.test_qa_round4_documents import draft, invoice_from, line, partial, quote

D = Decimal
MARCH = dt.date(2026, 3, 1)


def confirm(basis, *keep, extra=None):
    doc = create_order_confirmation(basis, issue_date=MARCH)
    if keep:
        doc.lines.exclude(position__in=keep).delete()
    if extra:
        doc.lines.all().delete()
        line(doc, extra)
    return finalize(doc)


class TestOrdered:
    def test_two_part_orders_of_one_quote(self, shop):
        """Offered 400 + 600, ordered and confirmed one after the other, each billed in full."""
        q = quote(shop, "400", "600")
        first, second = confirm(q, 1), confirm(q, 2)
        finalize(invoice_from(first))
        assert finalize(invoice_from(second)).number

    def test_supplement_confirmed_separately_does_not_block_partials(self, shop):
        """1000 confirmed, later a supplement of 300; 50 % of the main order is due."""
        q = quote(shop)
        main = confirm(q)
        confirm(q, extra="300")
        assert finalize(partial(main, "50")).number

    def test_several_confirmations_are_not_added_up(self, shop):
        q = quote(shop)
        confirm(q, extra="1500")
        latest = confirm(q, extra="1200")
        finalize(partial(latest, "60"))
        finalize(partial(latest, "60"))  # 1440 of at most 1500
        with pytest.raises(DocumentError, match="zusammen"):
            finalize(partial(latest, "60"))

    @pytest.mark.xfail(strict=True, reason="accepted: needs a deliberate manual edit of a correction")
    def test_edited_correction_cannot_bill_more_than_ordered(self, shop):
        """Two invoices bill the whole quote; the correction of one is edited to 590 instead of 500 net."""
        q = quote(shop, "500", "500")
        first, _ = finalize(invoice_from(q, 1)), finalize(invoice_from(q, 2))
        change_regime(shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1),
                      TaxStatusPeriod.Reason.RETURN_TO_SMALL_BUSINESS)  # fmt: skip
        doc = correct_invoice(first, keep="net", issue_date=timezone.localdate())
        line(doc, "90")
        with pytest.raises(DocumentError, match="zusammen"):
            finalize(doc)


class TestBank:
    MT940 = (f":20:X\n:25:{A}EUR\n:28C:1/1\n:60F:C260301EUR0,\n:61:2603010301C119,00NTRFNONREF\n"
             f":86:166?20Miete Server?31{B}?32Kunde GmbH\n:62F:C260301EUR119,\n").encode()  # fmt: skip

    def stored_by_081(self, company):
        """0.8.1 took the currency for a part of the IBAN and created the account with it."""
        account = BankAccount.objects.create(company=company, iban=f"{A}EUR", name="Konto …1EUR")
        for row in parse_statement(self.MT940)[1]:
            BankTransaction.objects.create(
                company=company, account=account, booked_on=row.booked_on, amount=row.amount, currency=row.currency,
                counterparty=row.counterparty, iban=row.iban, purpose=row.purpose, source="mt940",
                import_key=_key(row, 1),
            )  # fmt: skip
        return account

    def test_mt940_with_currency_suffix_is_known(self, shop):
        self.stored_by_081(shop.company)
        assert import_statement(shop.company, self.MT940) == (0, 1)

    def test_mt940_with_currency_suffix_into_the_old_account(self, shop):
        account = self.stored_by_081(shop.company)
        assert import_statement(shop.company, self.MT940, account=account) == (0, 1)

    def test_mt940_imported_again_does_not_pay_the_next_invoice(self, shop):
        shop.company.auto_match_payments = True
        shop.company.save()
        series = create_from_invoice(finalize(draft(shop, "100")), name="Hosting", interval=1, start_date=MARCH)
        series.payer_iban = B
        series.save()
        generate_due(shop.company, today=MARCH)
        for run in RecurringRun.objects.all():
            if run.document.status != "finalized":
                finalize(run.document)
        invoices = list(Document.objects.filter(status="finalized", doc_type="invoice"))
        assert len(invoices) == 2
        self.stored_by_081(shop.company)
        auto_match(shop.company)
        assert sorted(open_amount(i) for i in invoices) == [D("0"), D("119")]
        import_statement(shop.company, self.MT940)
        auto_match(shop.company)
        assert sorted(open_amount(i) for i in invoices) == [D("0"), D("119")]

    @pytest.mark.parametrize("ibans", [(A, ""), ("", A)])
    @pytest.mark.xfail(strict=True, reason="accepted: without IBAN maybe the same account; a duplicate is worse")
    def test_equal_line_on_account_with_and_without_iban(self, shop, ibans):
        fee = "Datum;Betrag;Verwendungszweck\n31.03.2026;-5,00;Kontoführung\n".encode()
        for iban in ibans:
            account = BankAccount.objects.create(company=shop.company, name=f"K{iban}", iban=iban)
            import_statement(shop.company, fee, account=account)
        assert BankTransaction.objects.count() == 2

    def test_account_that_got_its_iban_later(self, shop):
        fee = "Datum;Betrag;Verwendungszweck\n31.03.2026;-5,00;Kontoführung\n".encode()
        first, second = (BankAccount.objects.create(company=shop.company, name=n, iban="") for n in "ab")
        import_statement(shop.company, fee, account=first)
        import_statement(shop.company, fee, account=second)
        first.iban, second.iban = A, B
        first.save(), second.save()
        assert import_statement(shop.company, fee, account=second) == (0, 1)

    def test_new_line_equal_to_an_older_one_on_the_other_account(self, shop):
        """A was imported alone up to today; the next file has both accounts, A only from the day after."""
        import_statement(shop.company, camt(entry()))
        later = entry(purpose="z").replace("2026-03-05", "2026-03-06")
        assert import_statement(shop.company, two_accounts([later], [entry()])) == (2, 0)

    def test_file_with_two_accounts_then_each_alone(self, shop):
        data = two_accounts([entry(), entry()], [entry()])
        import_statement(shop.company, data)
        assert import_statement(shop.company, camt(entry(), iban=B)) == (0, 1)
        assert import_statement(shop.company, camt(entry(), entry())) == (0, 2)
        assert import_statement(shop.company, camt(entry(), entry(), iban=B)) == (1, 1)

    def test_old_file_with_two_accounts_and_equal_lines(self, shop):
        data = two_accounts([entry(), entry()], [entry()])
        old_import(shop.company, data)
        assert import_statement(shop.company, data) == (0, 3)

    def test_nameless_column_with_other_text_is_no_marker(self):
        data = b"Buchungstag;Betrag;\n01.03.2026;5,00;S\n02.03.2026;7,00;X\n"
        assert [r.amount for r in parse_csv(data)] == [D("5"), D("7")]


class TestDunning:
    @pytest.fixture
    def invoice(self, shop):
        return finalize(draft(shop, "100"))

    def notice(self, invoice, days):
        return dunning.create_notice(invoice, issued_on=invoice.due_date + dt.timedelta(days=days))

    def test_letter_sent_by_post_then_part_payment_goes_on_to_the_next_level(self, invoice):
        self.notice(invoice, 10)  # printed and posted: Skontio has no way to record that
        record_payment(invoice, D("19"), MARCH)
        assert self.notice(invoice, 40).level == 2

    def test_last_letter_after_a_payment_was_taken_back(self, invoice):
        for days in (10, 30):
            self.notice(invoice, days)
        payment = record_payment(invoice, D("19"), MARCH)
        self.notice(invoice, 31)
        last = self.notice(invoice, 50)
        reverse_payment(payment, reason="falsch zugeordnet", on=MARCH)
        with pytest.raises(dunning.DunningError, match="neues Mahnschreiben"):
            dunning.send_notice(last, to=["a@kunde.example"], subject="s", body="b")
        assert self.notice(invoice, 51).level == 3

    def test_replaced_letter_is_not_mentioned_to_the_customer(self, invoice):
        old = self.notice(invoice, 10)
        record_payment(invoice, D("19"), MARCH)
        new = self.notice(invoice, 12)
        dunning.send_notice(new, to=["a@kunde.example"], subject="s", body="b")
        html = dunning.render_notice_html(self.notice(invoice, 40))
        assert f"({new.issued_on:%d.%m.%Y})" in html
        assert f"({old.issued_on:%d.%m.%Y})" not in html


@pytest.mark.parametrize("text", ["RE260012 HOSTING MAERZ", "RE260012 RECHNUNG VOM 01.03.", "KD10 4711 RECHNUNG 0815"])
def test_mask_leaves_invoice_numbers(text):
    assert mask_ibans(text) == text
