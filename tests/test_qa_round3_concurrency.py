"""Third QA round: real parallel requests. Postgres only – SQLite cannot flush finalized documents after the test
(see ``test_document_lock``) and serialises writers with BEGIN IMMEDIATE anyway.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core import mail
from django.db import connection

from skontio.accounts.views import _count_failure
from skontio.banking.models import BankTransaction
from skontio.banking.services import book_payment
from skontio.catalog.models import Unit
from skontio.crm.models import Customer
from skontio.documents.models import Document
from skontio.documents.services import add_line, create_draft, create_partial_invoice, finalize
from skontio.payments.services import paid_amount
from skontio.recurring import services as recurring_services
from skontio.recurring.models import RecurringRun
from skontio.recurring.services import create_from_invoice, generate_due, retry_failed
from tests.test_document_lock import make_company

D = Decimal
MARCH = dt.date(2026, 3, 1)
LOCMEM = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
BROKEN = {"default": {"BACKEND": "tests.test_mail.FailingBackend"}}
postgres_only = pytest.mark.skipif(connection.vendor != "postgresql", reason="needs Postgres")


def parallel(*actions) -> list:
    """Run all at once; returns results or exceptions."""
    barrier, results = threading.Barrier(len(actions)), [None] * len(actions)

    def worker(index, action):
        try:
            barrier.wait()
            results[index] = action()
        except Exception as exc:  # noqa: BLE001
            results[index] = exc
        finally:
            connection.close()

    threads = [threading.Thread(target=worker, args=pair) for pair in enumerate(actions)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


@pytest.fixture
def firm(transactional_db, settings):
    settings.MAILERS, settings.DEFAULT_FROM_EMAIL = LOCMEM, "rechnung@example.org"
    for code in ("HUR", "LS"):  # other transactional tests flush the seeded units
        Unit.objects.get_or_create(code=code, defaults={"label_de": code, "label_en": code})
    company = make_company("Parallel GmbH")
    customer = Customer.objects.create(company=company, number="K-1", name="Kunde GmbH", street="Weg 5",
                                       postcode="54321", city="Köln", email="a@kunde.example")  # fmt: skip
    return SimpleNamespace(company=company, customer=customer)


def draft(firm, doc_type=Document.Type.INVOICE, price="100"):
    doc = create_draft(firm.company, doc_type, firm.customer, issue_date=MARCH, service_date=MARCH)
    add_line(doc, text="Wartung", quantity=D("1"), unit_code="HUR", unit_price=D(price))
    return doc


@postgres_only
class TestPostgres:
    def failed(self, firm, settings):
        create_from_invoice(finalize(draft(firm)), name="Hosting", interval=1, start_date=MARCH, auto_send=True)
        settings.MAILERS = BROKEN
        generate_due(firm.company, today=MARCH, auto_send=True)
        settings.MAILERS = LOCMEM
        return RecurringRun.objects.get()

    def test_parallel_retries_send_one_mail(self, firm, settings, monkeypatch):
        self.failed(firm, settings)
        real = recurring_services.send_document

        def slow(*args, **kwargs):
            time.sleep(0.3)
            return real(*args, **kwargs)

        monkeypatch.setattr(recurring_services, "send_document", slow)
        assert not [r for r in parallel(*[retry_failed] * 6) if isinstance(r, Exception)]
        assert len(mail.outbox) == 1

    def test_parallel_schedulers_create_and_send_one_invoice(self, firm):
        create_from_invoice(finalize(draft(firm)), name="Hosting", interval=1, start_date=MARCH, auto_send=True)
        parallel(*[lambda: generate_due(firm.company, today=MARCH, auto_send=True)] * 6)
        assert RecurringRun.objects.count() == 1 and Document.objects.count() == 2
        assert len(mail.outbox) == 1

    def test_parallel_failures_are_reported_once(self, firm, settings, monkeypatch):
        run = self.failed(firm, settings)
        RecurringRun.objects.filter(pk=run.pk).update(failure_reported=False)
        told = []
        monkeypatch.setattr(recurring_services, "notify_admins", lambda *a, **k: told.append(a))
        settings.MAILERS = BROKEN
        parallel(*[retry_failed] * 6)
        assert len(told) == 1

    def test_parallel_partials_do_not_exceed_the_quote(self, firm):
        quote = finalize(draft(firm, Document.Type.QUOTE, "1000"))
        partials = [
            create_partial_invoice(quote, issue_date=MARCH, percent=D("60"), service_date=MARCH) for _ in range(4)
        ]
        parallel(*[lambda pk=p.pk: finalize(Document.objects.get(pk=pk)) for p in partials])
        assert Document.objects.filter(doc_type="partial_invoice", status="finalized").count() == 1

    def test_parallel_bookings_of_one_transaction(self, firm):
        invoice = finalize(draft(firm))
        tx = BankTransaction.objects.create(company=firm.company, booked_on=MARCH, amount=D("30"), currency="EUR",
                                            import_key="k", source="csv")  # fmt: skip
        parallel(
            *[lambda: book_payment(BankTransaction.objects.get(pk=tx.pk), Document.objects.get(pk=invoice.pk))] * 3
        )
        assert paid_amount(invoice) == D("30")


def test_parallel_failed_logins_are_all_counted(db):
    """Counter in the file cache: read, add one, write back – without a lock."""
    from django.core.cache import cache

    parallel(*[lambda: [_count_failure(["local-login-fail:user:x"]) for _ in range(20)]] * 8)
    assert cache.get("local-login-fail:user:x") == 160


def test_parallel_login_attempts_cannot_overrun_the_limit(db):
    """Checking first and counting afterwards let a whole burst of guesses through."""
    from skontio.accounts.views import LOCAL_LOGIN_FAILURES, _locked_out

    results = parallel(*[lambda: _locked_out(["local-login-fail:user:y"])] * 30)
    assert results.count(False) == LOCAL_LOGIN_FAILURES
