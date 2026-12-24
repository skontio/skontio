"""Fourth QA round, documents: gaps and regressions of the fixes in 736521f..bdd5062.

Each test must stay green.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from django.core import mail
from django.utils import timezone

from skontio.documents.models import Document
from skontio.documents.services import (
    DocumentError,
    add_line,
    cancel_invoice,
    confirm_ai_review,
    convert_quote_to_invoice,
    create_draft,
    create_final_invoice,
    create_order_confirmation,
    create_partial_invoice,
    finalize,
    seal_imported,
)
from skontio.dunning import services as dunning
from skontio.numbering.models import NumberSequence
from skontio.payments.services import open_amount, record_payment
from skontio.recurring.models import RecurringRun
from skontio.recurring.services import create_from_invoice, generate_due, retry_failed
from skontio.tax.engine import Regime
from skontio.taxstatus.corrections import correct_invoice
from skontio.taxstatus.models import TaxStatusPeriod
from skontio.taxstatus.services import change_regime
from skontio.tools.registry import call_tool

D = Decimal
MARCH = dt.date(2026, 3, 1)
LOCMEM = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
BROKEN = {"default": {"BACKEND": "tests.test_mail.FailingBackend"}}


@pytest.fixture(autouse=True)
def _mail(settings):
    settings.MAILERS = LOCMEM
    settings.DEFAULT_FROM_EMAIL = "rechnung@example.org"


@pytest.fixture
def web(client, shop):
    client.force_login(shop.user)
    return client


def line(doc, price, quantity="1", discount="0"):
    return add_line(doc, text="Arbeit", quantity=D(quantity), unit_code="HUR", unit_price=D(price),
                    discount_percent=D(discount))  # fmt: skip


def draft(shop, *prices, doc_type=Document.Type.INVOICE, discount="0", **extra):
    doc = create_draft(shop.company, doc_type, shop.org, issue_date=MARCH, service_date=MARCH, **extra)
    for price in prices:
        line(doc, price, discount=discount)
    return doc


def quote(shop, *prices, **extra):
    return finalize(draft(shop, *(prices or ("1000",)), doc_type=Document.Type.QUOTE, **extra))


def invoice_from(basis, *keep):
    """An invoice made from the quote; with ``keep`` only these positions stay on it."""
    doc = convert_quote_to_invoice(basis, issue_date=MARCH, service_date=MARCH)
    if keep:
        doc.lines.exclude(position__in=keep).delete()
    return doc


def partial(basis, percent):
    return create_partial_invoice(basis, issue_date=MARCH, percent=D(percent), service_date=MARCH)


def final(basis):
    return create_final_invoice(basis, issue_date=MARCH, service_date=MARCH)


class TestOverbilling:
    @pytest.mark.parametrize("kind", ["partials", "invoices"])
    def test_order_confirmation_above_the_quote_can_be_billed(self, shop, kind):
        """Offered 1000 €, ordered and confirmed 1500 €."""
        confirmation = create_order_confirmation(quote(shop), issue_date=MARCH)
        line(confirmation, "500")
        confirmation = finalize(confirmation)
        assert confirmation.net_total == D("1500")
        if kind == "partials":
            finalize(partial(confirmation, "50"))
            assert finalize(partial(confirmation, "50")).number
        else:
            finalize(invoice_from(confirmation, 1))
            assert finalize(invoice_from(confirmation, 2)).number

    def test_tax_status_correction_of_two_invoices_for_one_quote(self, shop):
        q = quote(shop, "500", "500")
        first, second = finalize(invoice_from(q, 1)), finalize(invoice_from(q, 2))
        change_regime(shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1),
                      TaxStatusPeriod.Reason.RETURN_TO_SMALL_BUSINESS)  # fmt: skip
        for invoice in (first, second):
            finalize(correct_invoice(invoice, keep="gross", issue_date=timezone.localdate()))

    def test_quote_with_discounted_lines_split_over_two_invoices(self, shop):
        q = quote(shop, *["10.05"] * 12, discount="50")
        finalize(invoice_from(q, 1))
        assert finalize(invoice_from(q, *range(2, 13))).number

    def test_final_invoice_with_extra_work(self, shop):
        q = quote(shop)
        finalize(partial(q, "30"))
        doc = final(q)
        line(doc, "200")
        assert finalize(doc).net_total == D("1200")

    def test_final_invoice_cancelled_and_issued_again(self, shop):
        q = quote(shop)
        finalize(partial(q, "30"))
        cancel_invoice(finalize(final(q)), issue_date=MARCH, reason="x")
        assert finalize(final(q)).number

    def test_invoice_cancelled_and_issued_again(self, shop):
        q = quote(shop)
        cancel_invoice(finalize(invoice_from(q)), issue_date=MARCH, reason="x")
        assert finalize(invoice_from(q)).number

    def test_document_discount_split_over_two_invoices(self, shop):
        q = quote(shop, "333.33", "333.33", "333.34", document_discount_percent=D("7"))
        for position in (1, 2, 3):
            finalize(invoice_from(q, position))

    def test_part_delivery_then_partial_then_reduced_final_invoice(self, shop):
        q = quote(shop, "400", "600")
        finalize(invoice_from(q, 1))
        finalize(partial(q, "30"))
        doc = final(q)
        with pytest.raises(DocumentError, match="zusammen"):
            finalize(doc)
        doc.lines.filter(position=1).delete()
        assert finalize(doc).number

    def test_final_invoice_does_not_hide_a_second_full_invoice(self, shop):
        q = quote(shop)
        early = invoice_from(q)
        finalize(partial(q, "30"))
        finalize(final(q))
        with pytest.raises(DocumentError, match="zusammen"):
            finalize(early)


class TestNumbers:
    def test_imported_quote_does_not_tear_a_gap_into_the_invoice_numbers(self, shop):
        for kind in ("quote", "invoice"):
            NumberSequence.objects.create(company=shop.company, doc_type=kind, pattern="{YYYY}-{####}")
        seal_imported(draft(shop, "1", doc_type=Document.Type.QUOTE), number="2026-0001", source="Alt")
        assert finalize(draft(shop, "1")).number == "2026-0001"


class TestDunning:
    @pytest.fixture
    def invoice(self, shop):
        return finalize(draft(shop, "100"))

    def notice(self, invoice, days):
        return dunning.create_notice(invoice, issued_on=invoice.due_date + dt.timedelta(days=days))

    def send(self, notice):
        return dunning.send_notice(notice, to=["a@kunde.example"], subject="s", body="b")

    def test_unsent_letter_is_replaced_on_the_same_level(self, invoice):
        self.notice(invoice, 10)
        record_payment(invoice, D("19"), MARCH)
        assert self.notice(invoice, 11).level == 1

    def test_last_level_can_still_be_sent_after_a_part_payment(self, invoice):
        for days in (10, 30, 50):
            last = self.notice(invoice, days)
        record_payment(invoice, D("19"), MARCH)
        try:
            self.send(last)
        except dunning.DunningError:
            self.send(self.notice(invoice, 51))
        assert len(mail.outbox) == 1


class TestSeries:
    def test_old_paid_invoice_is_not_mailed_when_automatic_sending_comes_back(self, shop, settings):
        series = create_from_invoice(finalize(draft(shop, "100")), name="Hosting", interval=1, start_date=MARCH,
                                     auto_send=True)  # fmt: skip
        settings.MAILERS = BROKEN
        generate_due(shop.company, today=MARCH, auto_send=True)
        settings.MAILERS = LOCMEM
        run = RecurringRun.objects.get()
        series.auto_send = False  # the owner posts this one as a letter
        series.save()
        for day in range(1, 90):
            retry_failed(now=run.send_failed_at + dt.timedelta(days=day))
        record_payment(run.document, open_amount(Document.objects.get(pk=run.document_id)), MARCH)
        series.auto_send = True
        series.save()
        retry_failed(now=run.send_failed_at + dt.timedelta(days=90))
        assert mail.outbox == []


class TestReview:
    def test_kind_changed_by_the_ai_after_the_review(self, ctx, shop):
        doc = draft(shop, "100", origin=Document.Origin.MCP)
        confirm_ai_review(doc, shop.user)
        call_tool(ctx, "customer_update", {"customer_number": shop.org.number, "kind": "person"})
        with pytest.raises(DocumentError, match="Prüfung"):
            finalize(doc)

    def test_draft_made_by_hand_can_be_reviewed_after_the_ai_changed_the_customer(self, ctx, web, shop):
        import re

        doc = draft(shop, "100")
        call_tool(ctx, "customer_update", {"customer_number": shop.org.number, "city": "Bonn"})
        with pytest.raises(DocumentError, match="Prüfung"):
            finalize(doc)
        page = web.get(f"/dokumente/{doc.pk}/").content.decode()
        version = re.search(r'name="version" value="([0-9a-f]{64})"', page).group(1)
        web.post(f"/dokumente/{doc.pk}/pruefen/", {"version": version})
        assert finalize(doc).number

    def test_unrelated_customer_change_keeps_the_review(self, ctx, shop):
        doc = draft(shop, "100", origin=Document.Origin.MCP)
        confirm_ai_review(doc, shop.user)
        call_tool(ctx, "customer_update", {"customer_number": shop.org.number, "payment_terms_days": 30})
        assert finalize(doc).number
