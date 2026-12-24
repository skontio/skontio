"""Fourth QA round: parallel requests on the locks added in 736521f. Postgres only, see test_qa_round3_concurrency."""

from __future__ import annotations

import datetime as dt
import threading
import time
from decimal import Decimal

from django.db import OperationalError

from skontio.banking.models import BankTransaction
from skontio.banking.services import book_payment, unmatch
from skontio.documents import services
from skontio.documents.models import Document
from skontio.documents.services import (
    cancel_invoice,
    convert_quote_to_invoice,
    create_final_invoice,
    create_order_confirmation,
    create_partial_invoice,
    finalize,
)
from skontio.payments.services import paid_amount
from tests.test_qa_round3_concurrency import draft, firm, parallel, postgres_only  # noqa: F401

D = Decimal
MARCH = dt.date(2026, 3, 1)


def no_deadlock(results):
    assert not [r for r in results if isinstance(r, OperationalError)], results


@postgres_only
class TestPostgres:
    def test_all_kinds_of_invoices_for_one_order_at_once(self, firm):  # noqa: F811
        """Over the quote and over its order confirmation, partial, normal and final invoices together."""
        quote = finalize(draft(firm, Document.Type.QUOTE, "1000"))
        confirmation = finalize(create_order_confirmation(quote, issue_date=MARCH))
        when = {"issue_date": MARCH, "service_date": MARCH}
        full = [convert_quote_to_invoice(basis, **when) for basis in (quote, confirmation)]
        finalize(create_partial_invoice(quote, percent=D("10"), **when))
        parts = [create_partial_invoice(basis, percent=D("50"), **when) for basis in (quote, confirmation)]
        drafts = [*full, *parts, create_final_invoice(confirmation, **when)]
        no_deadlock(parallel(*[lambda pk=d.pk: finalize(Document.objects.get(pk=pk)) for d in drafts]))
        standing = Document.objects.filter(status="finalized", doc_type__in=["invoice", "partial_invoice",
                                                                             "final_invoice"])  # fmt: skip
        total = sum(d.net_total - sum((x.net_amount for x in d.deductions.all()), D(0)) for d in standing)
        assert total <= D("1000")

    def test_final_invoice_while_its_partial_is_cancelled(self, firm, monkeypatch):  # noqa: F811
        """The final invoice is finalized between the check and the write of the cancellation."""
        quote = finalize(draft(firm, Document.Type.QUOTE, "1000"))
        when = {"issue_date": MARCH, "service_date": MARCH}
        partial = finalize(create_partial_invoice(quote, percent=D("30"), **when))
        final = create_final_invoice(quote, **when)
        real, cancelling = services._active_final_invoice, []

        def slow(document):
            found = real(document)
            if threading.get_ident() in cancelling:
                time.sleep(2)
            return found

        def cancel():
            cancelling.append(threading.get_ident())
            return cancel_invoice(Document.objects.get(pk=partial.pk), issue_date=MARCH, reason="x")

        def finish():
            time.sleep(0.5)
            return finalize(Document.objects.get(pk=final.pk))

        monkeypatch.setattr(services, "_active_final_invoice", slow)
        parallel(cancel, finish)
        final.refresh_from_db()
        assert not (final.status == "finalized" and partial.children.filter(doc_type="cancellation").exists())

    def test_booking_and_taking_back_at_once(self, firm):  # noqa: F811
        invoice = finalize(draft(firm))
        tx = BankTransaction.objects.create(company=firm.company, booked_on=MARCH, amount=D("30"), currency="EUR",
                                            import_key="k", source="csv")  # fmt: skip

        def again(action):
            return lambda: action(BankTransaction.objects.get(pk=tx.pk))

        for _ in range(5):
            no_deadlock(parallel(*[again(lambda t: book_payment(t, invoice)), again(unmatch)] * 3))
            tx.refresh_from_db()
            assert paid_amount(invoice) == (D("30") if tx.payment_id else D("0"))
