"""Second QA round, bookkeeping: numbers, cancellations, series, time billing and money across edges.

Each test is an attack that is fended off, either from the start or since the bug it found was fixed.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from django.core import mail
from django.db import DatabaseError, transaction
from django.utils import timezone

from skontio.banking.models import BankTransaction
from skontio.banking.services import auto_match, unmatch
from skontio.crm.models import Customer
from skontio.crm.services import create_customer
from skontio.documents.models import Document
from skontio.documents.services import (
    DocumentError,
    add_line,
    cancel_invoice,
    convert_quote_to_invoice,
    create_draft,
    create_partial_invoice,
    finalize,
    update_draft,
)
from skontio.dunning.models import DunningNotice
from skontio.dunning.services import create_notice, send_notice
from skontio.mail.services import MailError
from skontio.payments.models import Payment
from skontio.payments.services import open_amount, record_payment
from skontio.recurring.models import RecurringRun
from skontio.recurring.services import create_from_invoice, generate, generate_due, retry_failed
from skontio.tax.engine import Regime
from skontio.taxstatus.corrections import correct_invoice
from skontio.taxstatus.models import TaxStatusPeriod
from skontio.taxstatus.services import change_regime
from skontio.timetracking import services as times
from skontio.timetracking.models import TimeSettings
from skontio.tools.registry import ToolError, call_tool

D = Decimal
MARCH = dt.date(2026, 3, 1)
LOCMEM = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
BROKEN = {"default": {"BACKEND": "tests.test_mail.FailingBackend"}}


@pytest.fixture(autouse=True)
def _mail(settings):
    settings.MAILERS = LOCMEM
    settings.DEFAULT_FROM_EMAIL = "rechnung@example.org"


def draft(shop, doc_type=Document.Type.INVOICE, day=MARCH, price="100", customer=None, **line):
    dates = {"service_date": day} if doc_type == Document.Type.INVOICE else {}
    doc = create_draft(shop.company, doc_type, customer or shop.org, issue_date=day, **dates)
    add_line(doc, text="Wartung", quantity=D("1"), unit_code="HUR", unit_price=D(price), **line)
    return doc


def series(shop, name="Hosting", source=None, **extra):
    return create_from_invoice(source or finalize(draft(shop)), name=name, interval=1, start_date=MARCH, **extra)


class TestNumbers:
    def test_a_typo_in_the_year_does_not_block_all_further_invoices(self, shop):
        today = timezone.localdate()
        try:
            finalize(draft(shop, day=today.replace(year=today.year + 36, day=1)))
        except DocumentError:
            pass  # refusing is the wanted fix
        assert finalize(draft(shop, day=today)).number

    def test_invoice_dated_next_year_does_not_block_this_year(self, shop):
        today = timezone.localdate()
        with pytest.raises(DocumentError):  # written in advance: has to wait for the new year
            finalize(draft(shop, day=dt.date(today.year + 1, 1, 1)))
        assert finalize(draft(shop, day=today)).number

    def test_refused_finalizing_leaves_no_gap(self, shop):
        first = finalize(draft(shop))
        empty = create_draft(shop.company, Document.Type.INVOICE, shop.org, issue_date=MARCH, service_date=MARCH)
        with pytest.raises(DocumentError):
            finalize(empty)
        second = finalize(draft(shop))
        assert int(second.number[-3:]) == int(first.number[-3:]) + 1

    def test_year_change_starts_again_and_old_year_is_closed(self, shop):
        finalize(draft(shop, day=dt.date(2025, 12, 31)))
        new = finalize(draft(shop, day=dt.date(2026, 1, 1)))
        assert "2026" in new.number and int(new.number[-3:]) == 1
        with pytest.raises(Exception, match="kann nicht mehr nummeriert"):
            finalize(draft(shop, day=dt.date(2025, 12, 31)))

    def test_huge_amounts_are_refused_not_crashed(self, shop):
        doc = draft(shop)
        doc.lines.update(quantity=D("9999999999"), unit_price=D("9999999999"))
        with pytest.raises(DocumentError):
            finalize(doc)


class TestImmutability:
    @pytest.mark.parametrize("change", [{"gross_total": 1}, {"number": "X"}, {"issue_date": dt.date(2020, 1, 1)},
                                        {"status": "draft"}, {"customer_id": None}])  # fmt: skip
    def test_bulk_update_past_the_model_is_stopped_by_the_database(self, shop, change):
        doc = finalize(draft(shop))
        with pytest.raises(DatabaseError), transaction.atomic():
            Document.objects.filter(pk=doc.pk).update(**change)

    def test_lines_and_rows_cannot_be_deleted(self, shop):
        doc = finalize(draft(shop))
        for rows in (doc.lines.all(), Document.objects.filter(pk=doc.pk)):
            with pytest.raises(Exception), transaction.atomic():  # noqa: B017 – trigger or model guard
                rows._raw_delete(rows.db)
        assert doc.lines.count() == 1


class TestSeries:
    def test_cancelled_invoice_is_not_mailed_by_the_retry(self, shop, settings):
        s = series(shop, auto_send=True)
        settings.MAILERS = BROKEN
        (doc,) = generate_due(shop.company, today=MARCH, auto_send=True)
        doc.refresh_from_db()
        assert doc.status == Document.Status.FINALIZED and RecurringRun.objects.get(recurring=s).send_failed_at
        cancel_invoice(doc, issue_date=MARCH, reason="falsch")
        settings.MAILERS = LOCMEM
        retry_failed()
        assert mail.outbox == []

    def test_paused_series_is_not_mailed_by_the_retry(self, shop, settings):
        s = series(shop, auto_send=True)
        settings.MAILERS = BROKEN
        generate_due(shop.company, today=MARCH, auto_send=True)
        s.active = False
        s.save()
        settings.MAILERS = LOCMEM
        retry_failed()
        assert mail.outbox == []

    def test_series_keeps_the_document_discount(self, shop):
        source = draft(shop)
        update_draft(source, document_discount_percent=D("20"))
        source = finalize(source)
        (doc,) = generate(series(shop, source=source), today=MARCH)
        assert finalize(doc).gross_total == source.gross_total

    def test_series_keeps_the_labor_share(self, shop):
        source = finalize(draft(shop, customer=shop.person, labor_percent=D("100")))
        (doc,) = generate(series(shop, source=source), today=MARCH)
        assert doc.lines.get().labor_percent == D("100")

    def test_one_broken_series_does_not_stop_the_others(self, shop):
        broken = create_customer(shop.company, name="A", street="W 1", postcode="2", city="K", email="b@kunde.example")
        series(shop, name="A kaputt", source=finalize(draft(shop, customer=broken)))
        series(shop, name="B gesund")
        broken.role = Customer.Role.SUPPLIER
        broken.save()
        try:
            generate_due(shop.company, today=MARCH, auto_send=True)
        except Exception:  # noqa: BLE001 – reporting the failure at the end is fine
            pass
        assert RecurringRun.objects.filter(recurring__name="B gesund").exists()

    def test_crash_between_finalizing_and_sending_is_noticed(self, shop, monkeypatch):
        series(shop, auto_send=True)

        def crash(*args, **kwargs):
            raise RuntimeError("Prozess beendet")

        with monkeypatch.context() as patch:
            patch.setattr("skontio.recurring.services.send_document", crash)
            try:
                generate_due(shop.company, today=MARCH, auto_send=True)
            except RuntimeError:
                pass
        run = RecurringRun.objects.select_related("document").get()
        assert run.document.status == Document.Status.FINALIZED
        generate_due(shop.company, today=MARCH, auto_send=True)  # the scheduler's next attempts
        retry_failed()
        assert len(mail.outbox) == 1

    def test_same_day_twice_creates_one_invoice(self, shop):
        series(shop)
        assert len(generate_due(shop.company, today=MARCH)) == 1
        assert generate_due(shop.company, today=MARCH) == []


class TestTimeBilling:
    @pytest.fixture
    def billed(self, shop):
        TimeSettings.objects.create(company=shop.company, hourly_rate=D("80"))
        entry = times.add_entry(
            shop.company, shop.org, started_at=timezone.make_aware(dt.datetime(2026, 3, 2, 9)), duration="1:00",
            description="Besuch", tags="", user=shop.user,
        )  # fmt: skip
        doc = times.create_invoice(shop.company, shop.org, [entry.pk], user=shop.user)
        invoice = finalize(doc)
        entry.refresh_from_db()
        return entry, invoice

    def test_hours_on_a_corrected_invoice_stay_billed(self, shop, billed):
        entry, invoice = billed
        change_regime(
            shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1), TaxStatusPeriod.Reason.RETURN_TO_SMALL_BUSINESS,
            confirmed_by=shop.user,
        )  # fmt: skip
        finalize(correct_invoice(invoice, keep="net", issue_date=invoice.issue_date))
        entry.refresh_from_db()
        assert not times.releasable(entry)  # the replacement charges this hour already

    def test_hours_on_a_valid_invoice_stay_billed(self, shop, billed, client):
        entry, _ = billed
        assert not times.releasable(entry)
        with pytest.raises(times.TimeError):
            times.create_invoice(shop.company, shop.org, [entry.pk])

    def test_cancelled_invoice_frees_the_hours_once(self, shop, billed):
        entry, invoice = billed
        cancel_invoice(invoice, issue_date=invoice.issue_date, reason="x")
        assert times.releasable(entry)
        times.release(entry)
        assert not times.releasable(entry)
        times.create_invoice(shop.company, shop.org, [entry.pk])
        with pytest.raises(times.TimeError):
            times.create_invoice(shop.company, shop.org, [entry.pk])


class TestCorrection:
    def test_correction_keeps_group_and_labor_share(self, shop):
        source = finalize(draft(shop, customer=shop.person, labor_percent=D("100"), group="Bad"))
        change_regime(
            shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1), TaxStatusPeriod.Reason.RETURN_TO_SMALL_BUSINESS,
            confirmed_by=shop.user,
        )  # fmt: skip
        line = correct_invoice(source, keep="net", issue_date=MARCH).lines.get()
        assert (line.labor_percent, line.group) == (D("100"), "Bad")

    def test_second_cancellation_is_refused(self, shop):
        doc = finalize(draft(shop))
        cancel_invoice(doc, issue_date=MARCH, reason="x")
        with pytest.raises(DocumentError):
            cancel_invoice(doc, issue_date=MARCH, reason="x")


class TestPartialInvoices:
    @pytest.fixture
    def quote(self, shop):
        return finalize(draft(shop, Document.Type.QUOTE, price="1000"))

    def test_quote_with_partial_is_not_charged_in_full_again(self, shop, quote):
        finalize(create_partial_invoice(quote, percent=D("50"), issue_date=MARCH, service_date=MARCH))
        try:
            full = finalize(convert_quote_to_invoice(quote, issue_date=MARCH, service_date=MARCH))
        except DocumentError:
            return
        assert full.deductions.exists()

    def test_partials_do_not_exceed_the_quote(self, shop, quote):
        finalize(create_partial_invoice(quote, percent=D("80"), issue_date=MARCH, service_date=MARCH))
        with pytest.raises(DocumentError):
            finalize(create_partial_invoice(quote, percent=D("80"), issue_date=MARCH, service_date=MARCH))

    def test_mcp_same_key_gives_the_same_draft(self, ctx, quote):
        args = {"quote_number": quote.number, "idempotency_key": "wandeln-0001", "service_date": "2026-03-01"}
        call_tool(ctx, "quote_to_invoice_draft", args)
        call_tool(ctx, "quote_to_invoice_draft", args)
        assert Document.objects.filter(parent=quote).count() == 1

    def test_mcp_key_is_not_reusable_for_another_type(self, ctx, quote):
        args = {"quote_number": quote.number, "idempotency_key": "wandeln-0001"}
        call_tool(ctx, "quote_to_invoice_draft", {**args, "service_date": "2026-03-01"})
        with pytest.raises(ToolError):
            call_tool(ctx, "order_confirmation_draft_create", args)


class TestMoney:
    def test_no_reminder_for_a_cancelled_invoice(self, shop):
        doc = finalize(draft(shop))
        notice = create_notice(doc, issued_on=dt.date(2026, 5, 1))
        cancel_invoice(doc, issue_date=dt.date(2026, 5, 2), reason="x")
        with pytest.raises((DocumentError, MailError, ValueError)):
            send_notice(notice, to=["a@kunde.example"], subject="Mahnung", body="x")
        assert mail.outbox == []

    def test_no_reminder_for_a_paid_invoice(self, shop):
        doc = finalize(draft(shop))
        notice = create_notice(doc, issued_on=dt.date(2026, 5, 1))
        record_payment(doc, doc.gross_total, dt.date(2026, 5, 2))
        with pytest.raises((DocumentError, MailError, ValueError)):
            send_notice(notice, to=["a@kunde.example"], subject="Mahnung", body="x")
        assert not DunningNotice.objects.filter(sent_at__isnull=False).exists()

    def booking(self, shop, invoice, currency="EUR", day=dt.date(2025, 12, 30)):
        shop.company.auto_match_payments = True
        shop.company.save()
        return BankTransaction.objects.create(
            company=shop.company, booked_on=day, amount=invoice.gross_total, purpose=invoice.number,
            counterparty="Kunde GmbH", import_key="k", source="csv", currency=currency,
        )  # fmt: skip

    def test_foreign_currency_is_not_booked_as_euro(self, shop):
        doc = finalize(draft(shop))
        self.booking(shop, doc, currency="CZK", day=dt.date(2026, 3, 5))
        auto_match(shop.company)
        assert open_amount(doc) == doc.gross_total

    def test_undoing_a_wrong_match_corrects_the_year_of_the_booking(self, shop):
        doc = finalize(draft(shop, day=dt.date(2025, 12, 1)))
        row = self.booking(shop, doc)
        assert auto_match(shop.company) == 1
        row.refresh_from_db()
        unmatch(row)
        total = sum(p.amount for p in Payment.objects.filter(document=doc, received_on__year=2025))
        assert total == 0  # otherwise 2025 keeps income that never existed and 2026 gets a negative one
