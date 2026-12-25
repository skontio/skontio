"""Review of the fixes for QA findings 1–6: what they miss, what they newly break, and the parts without a test.

Regression tests: each one stands for behaviour that holds or a bug that was found and fixed.
"""

from __future__ import annotations

import datetime as dt
import io
from decimal import Decimal

import pytest
from django.core import mail
from django.core.management import call_command
from django.utils import timezone

from skontio.crm.models import Customer
from skontio.crm.services import create_customer
from skontio.documents.models import Document
from skontio.documents.services import (
    DocumentError,
    add_line,
    cancel_invoice,
    create_draft,
    finalize,
    update_draft,
    validation_problems,
)
from skontio.mail.services import send_document
from skontio.numbering.models import NumberSequence
from skontio.ops.scheduler import _recurring
from skontio.recurring import services as recurring_services
from skontio.recurring.models import RecurringRun
from skontio.recurring.services import create_from_invoice, generate, generate_due, retry_failed
from skontio.tax.engine import Regime
from skontio.taxstatus.models import TaxStatusPeriod
from skontio.taxstatus.services import change_regime
from skontio.tools.registry import ToolError, call_tool

D = Decimal
MARCH = dt.date(2026, 3, 1)
APRIL = dt.date(2026, 4, 1)
LOCMEM = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
BROKEN = {"default": {"BACKEND": "tests.test_mail.FailingBackend"}}


@pytest.fixture(autouse=True)
def _mail(settings):
    settings.MAILERS = LOCMEM
    settings.DEFAULT_FROM_EMAIL = "rechnung@example.org"


@pytest.fixture
def web(client, shop):
    client.force_login(shop.user)
    client.raise_request_exception = False
    return client


def draft(shop, *, day=MARCH, customer=None, **line):
    doc = create_draft(shop.company, Document.Type.INVOICE, customer or shop.org, issue_date=day, service_date=day)
    if "gross_unit_price" not in line:
        line.setdefault("unit_price", D("100"))
    add_line(doc, text="Wartung", quantity=D("1"), unit_code="HUR", **line)
    return doc


def series(shop, name="Hosting", source=None, start=MARCH, **extra):
    return create_from_invoice(source or finalize(draft(shop)), name=name, interval=1, start_date=start, **extra)


def failed_run(shop, settings, **extra):
    """An invoice of a series with automatic delivery that was finalized, but could not be mailed."""
    s = series(shop, auto_send=True, **extra)
    settings.MAILERS = BROKEN
    generate_due(shop.company, today=MARCH, auto_send=True)
    settings.MAILERS = LOCMEM
    run = RecurringRun.objects.select_related("document").get(recurring=s)
    assert run.document.status == Document.Status.FINALIZED and run.send_failed_at
    return s, run


def broken_series(shop, name="A kaputt", **extra):
    """Its customer became a supplier only: no invoice can be created any more."""
    customer = create_customer(shop.company, name="Alt", street="W 1", postcode="2", city="K", email="b@kunde.example")
    s = series(shop, name=name, source=finalize(draft(shop, customer=customer)), **extra)
    Customer.objects.filter(pk=customer.pk).update(role=Customer.Role.SUPPLIER)
    return s


def small_business(shop, *, until=None):
    """Kleinunternehmer since January; with ``until`` the limit was exceeded on that day (§ 19 UStG)."""
    Reason = TaxStatusPeriod.Reason
    change_regime(shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1), Reason.RETURN_TO_SMALL_BUSINESS)
    if until:
        change_regime(shop.company, Regime.STANDARD, until, Reason.THRESHOLD_CURRENT_YEAR)


def edit_data(web, s, **overrides):
    """What the browser sends: every field of the page as rendered, then the changes of the user."""
    page = web.get(f"/wiederkehrend/{s.pk}/bearbeiten/")
    form, formset = page.context["form"], page.context["formset"]
    data = {}
    for f in (form, formset.management_form, *formset.forms):
        for bound in f:
            value = bound.value()
            if value is True:
                data[bound.html_name] = "on"
            elif value not in (None, False):
                data[bound.html_name] = str(bound.field.widget.format_value(value) or "") if not isinstance(
                    value, str | Decimal | int) else str(value)  # fmt: skip
    return data | overrides


def edit(web, s, **overrides):
    response = web.post(f"/wiederkehrend/{s.pk}/bearbeiten/", edit_data(web, s, **overrides))
    assert response.status_code == 302, response.context["form"].errors
    s.refresh_from_db()
    return s


class TestCustomerUpdateGuard:
    def update(self, ctx, shop, **changes):
        return call_tool(ctx, "customer_update", {"customer_number": shop.org.number, **changes})

    @pytest.mark.parametrize("field", ["email", "name", "street", "postcode", "city", "country"])
    def test_every_delivery_field_is_closed(self, ctx, shop, field):
        series(shop, auto_send=True)
        before = getattr(shop.org, field)
        with pytest.raises(ToolError, match="automatisch"):
            self.update(ctx, shop, **{field: {"email": "x@evil.example", "country": "AT"}.get(field, "Neu")})
        shop.org.refresh_from_db()
        assert getattr(shop.org, field) == before

    def test_refusal_changes_nothing_else(self, ctx, shop):
        series(shop, auto_send=True)
        with pytest.raises(ToolError):
            self.update(ctx, shop, payment_terms_days=99, email="x@evil.example")
        shop.org.refresh_from_db()
        assert shop.org.payment_terms_days is None

    def test_pausing_over_mcp_first_does_not_open_it(self, ctx, shop):
        s = series(shop, auto_send=True)
        call_tool(ctx, "recurring_invoice_update", {"series_id": s.pk, "active": False})
        with pytest.raises(ToolError, match="automatisch"):
            self.update(ctx, shop, email="x@evil.example")

    def test_customers_without_automatic_delivery_stay_editable(self, ctx, shop):
        series(shop)
        self.update(ctx, shop, email="neu@kunde.example")
        shop.org.refresh_from_db()
        assert shop.org.email == "neu@kunde.example"

    @pytest.mark.parametrize(
        ("field", "value"), [("payment_terms_days", 120), ("vat_id", "ATU12345678"), ("buyer_reference", "FREMD-1")]
    )
    def test_other_invoice_contents_do_not_go_out_unseen(self, ctx, shop, field, value):
        series(shop, auto_send=True)
        try:
            self.update(ctx, shop, **{field: value})
        except ToolError:
            pass  # refusing is the wanted fix
        (doc,) = generate_due(shop.company, today=MARCH, auto_send=True)
        doc.refresh_from_db()
        assert len(mail.outbox) == 1
        buyer = doc.party_snapshots.get(role="buyer").data
        assert (buyer | {"payment_terms_days": (doc.due_date - doc.issue_date).days})[field] != value

    def test_refusal_does_not_confirm_guesses(self, ctx, shop):
        assert ctx.pseudonymise_persons
        series(shop, source=finalize(draft(shop, customer=shop.person)), auto_send=True)
        answers = []
        for guess in ("Max Falsch", "Erika Mustermann"):
            try:
                call_tool(ctx, "customer_update", {"customer_number": shop.person.number, "name": guess})
                answers.append("ok")
            except ToolError:
                answers.append("refused")
        assert answers[0] == answers[1]

    def test_ai_change_to_a_pending_draft_stops_the_delivery(self, ctx, shop):
        s = series(shop, auto_send=True)
        (doc,) = generate(s, today=MARCH, to_send=True)  # process died here
        call_tool(ctx, "draft_update", {"document_id": doc.pk, "intro_text": "KI"})
        retry_failed()
        doc.refresh_from_db()
        assert doc.status == Document.Status.DRAFT and mail.outbox == []


class TestPendingDelivery:
    def test_crash_right_after_the_draft_is_made_up_for(self, shop):
        generate(series(shop, auto_send=True), today=MARCH, to_send=True)
        assert retry_failed() == 1
        assert [m.to for m in mail.outbox] == [["a@kunde.example"]]
        assert RecurringRun.objects.get().send_failed_at is None
        assert retry_failed() == 0 and len(mail.outbox) == 1

    def test_drafts_from_the_button_are_never_mailed_later(self, shop, web):
        series(shop, auto_send=True)
        web.post("/wiederkehrend/erzeugen/")
        assert RecurringRun.objects.exists() and not RecurringRun.objects.filter(send_failed_at__isnull=False).exists()
        retry_failed()
        assert mail.outbox == []

    def test_sent_by_hand_meanwhile_is_not_mailed_twice(self, shop, settings):
        _, run = failed_run(shop, settings)
        send_document(run.document, to=["a@kunde.example"], subject="Rechnung", body="x")
        assert retry_failed() == 0 and len(mail.outbox) == 1
        run.refresh_from_db()
        assert run.send_failed_at is None

    def test_finalized_by_hand_meanwhile_is_mailed_once(self, shop):
        s = series(shop, auto_send=True)
        (doc,) = generate(s, today=MARCH, to_send=True)
        finalize(doc)
        retry_failed()
        retry_failed()
        assert len(mail.outbox) == 1

    def test_retries_end_although_every_attempt_fails(self, shop, settings):
        _, run = failed_run(shop, settings)
        settings.MAILERS = BROKEN
        first = run.send_failed_at
        assert retry_failed(now=first + dt.timedelta(days=6)) == 1
        run.refresh_from_db()
        assert run.send_failed_at == first
        assert retry_failed(now=first + dt.timedelta(days=7, seconds=1)) == 0

    def test_retry_during_a_running_delivery_does_not_mail_twice(self, shop, monkeypatch):
        """``skontio recurring`` by hand while the worker starts its daily job; the mail server is slow."""
        series(shop, auto_send=True)
        waiting = [True]

        def slow(*args, **kwargs):
            if waiting:
                waiting.clear()
                retry_failed()  # the other process, before our mail has gone out
            return send_document(*args, **kwargs)

        monkeypatch.setattr(recurring_services, "send_document", slow)
        generate_due(shop.company, today=MARCH, auto_send=True)
        assert len(mail.outbox) == 1

    def test_pausing_does_not_forget_an_undelivered_invoice(self, shop, settings):
        s, run = failed_run(shop, settings)
        s.active = False
        s.save()
        retry_failed()
        assert mail.outbox == []
        s.active = True
        s.save()
        retry_failed()
        run.refresh_from_db()
        assert mail.outbox or run.send_failed_at  # delivered, or at least still shown as undelivered

    @pytest.mark.parametrize("how", ["sent", "cancelled"])
    def test_settled_by_hand_after_the_window_is_no_longer_shown_as_failed(self, shop, settings, web, how):
        _, run = failed_run(shop, settings)
        later = run.send_failed_at + dt.timedelta(days=8)
        if how == "sent":
            send_document(run.document, to=["a@kunde.example"], subject="Rechnung", body="x")
        else:
            cancel_invoice(run.document, issue_date=MARCH, reason="x")
        retry_failed(now=later)
        assert "Versand fehlgeschlagen" not in web.get("/wiederkehrend/").content.decode()

    def test_failure_after_a_crash_is_reported(self, shop):
        shop.user.email = "inhaber@example.org"
        shop.user.save()
        generate(series(shop, auto_send=True), today=MARCH, to_send=True)  # process died here
        Customer.objects.filter(pk=shop.org.pk).update(street="")
        retry_failed()
        assert RecurringRun.objects.get().send_failed_at
        assert [m.to for m in mail.outbox] == [["inhaber@example.org"]]

    def test_discarded_draft_is_gone_and_not_mailed(self, shop, web):
        (doc,) = generate(series(shop, auto_send=True), today=MARCH, to_send=True)
        assert web.post(f"/dokumente/{doc.pk}/loeschen/").status_code < 500
        retry_failed()
        assert mail.outbox == []


class TestSeriesKeepsEverything:
    @pytest.fixture
    def gross(self, shop):
        source = draft(shop, customer=shop.person, gross_unit_price=D("99.90"), labor_percent=D("40"), group="Bad")
        update_draft(source, document_discount_percent=D("10"))
        return series(shop, source=finalize(source))

    def test_gross_price_group_labor_and_discount(self, shop, gross):
        (doc,) = generate(gross, today=MARCH)
        line = doc.lines.get()
        assert (line.gross_unit_price, line.group, line.labor_percent) == (D("99.90"), "Bad", D("40"))
        assert finalize(doc).gross_total == gross.source.gross_total

    def test_saving_the_page_unchanged_changes_nothing(self, web, gross):
        before = gross.lines.values().get()
        edit(web, gross)
        assert gross.lines.values().get() == before
        assert gross.document_discount_percent == D("10")

    def test_other_changes_keep_the_gross_price(self, shop, web, gross):
        edit(web, gross, **{"form-0-quantity": "2"})
        (doc,) = generate(gross, today=MARCH)
        assert doc.lines.get().gross_unit_price == D("99.90")
        update_draft(doc, document_discount_percent=D("0"))
        assert finalize(doc).gross_total == D("199.80")

    def test_new_net_price_replaces_the_gross_price(self, web, gross):
        edit(web, gross, **{"form-0-unit_price": "50"})
        line = gross.lines.get()
        assert (line.unit_price, line.gross_unit_price) == (D("50"), None)
        (doc,) = generate(gross, today=MARCH)
        assert doc.lines.get().unit_price == D("50")

    def test_edit_labor_share_and_discount(self, web, gross):
        edit(web, gross, **{"form-0-labor_percent": "75", "document_discount_percent": "5"})
        (doc,) = generate(gross, today=MARCH)
        assert (doc.lines.get().labor_percent, doc.document_discount_percent) == (D("75"), D("5"))

    def test_discount_can_be_set_to_zero(self, web, gross):
        assert edit(web, gross, document_discount_percent="0").document_discount_percent == 0

    @pytest.mark.parametrize("field", ["document_discount_percent", "form-0-labor_percent"])
    @pytest.mark.parametrize("value", ["-1", "100.01", "abc"])
    def test_impossible_percentages_are_refused(self, web, gross, field, value):
        response = web.post(f"/wiederkehrend/{gross.pk}/bearbeiten/", edit_data(web, gross, **{field: value}))
        assert response.status_code == 200
        gross.refresh_from_db()
        assert (gross.document_discount_percent, gross.lines.get().labor_percent) == (D("10"), D("40"))

    def test_emptied_discount_field_removes_the_discount(self, web, gross):
        assert edit(web, gross, document_discount_percent="").document_discount_percent == 0

    def test_edit_page_shows_the_gross_price(self, web, gross):
        assert "99,90" in web.get(f"/wiederkehrend/{gross.pk}/bearbeiten/").content.decode().replace("99.90", "99,90")

    def test_mcp_shows_the_amount_that_is_billed(self, ctx, shop, gross):
        small_business(shop)
        (view,) = call_tool(ctx, "recurring_invoice_list", {})["series"]
        (doc,) = generate(gross, today=MARCH)
        assert D(str(view["net_per_period"])) == finalize(doc).net_total


class TestGrossSeriesAcrossATaxChange:
    """The invoice for this period has to be split by a person – a draft to start from must still appear."""

    def test_net_series_still_gives_a_draft(self, shop):
        small_business(shop, until=dt.date(2026, 3, 15))
        s = series(shop)
        assert len(generate(s, today=APRIL)) == 2

    def test_gross_series_still_gives_a_draft(self, shop):
        small_business(shop, until=dt.date(2026, 3, 15))
        s = series(shop, source=finalize(draft(shop, gross_unit_price=D("119"))))
        generate_due(shop.company, today=APRIL)
        assert s.runs.count() == 2


class TestFutureYear:
    def test_continuous_numbers_may_be_dated_next_year(self, shop):
        year = timezone.localdate().year
        NumberSequence.objects.create(
            company=shop.company, doc_type="invoice", pattern="RE-{####}", reset=NumberSequence.Reset.NEVER
        )
        early = finalize(draft(shop, day=dt.date(year + 1, 1, 1)))
        assert early.number and finalize(draft(shop, day=timezone.localdate())).number

    def test_validation_names_everything_that_blocks_finalizing(self, shop):
        doc = draft(shop, day=dt.date(timezone.localdate().year + 1, 1, 1))
        with pytest.raises(DocumentError) as error:
            finalize(doc)
        assert "Belegdatum" in str(error.value)
        assert validation_problems(doc)

    def test_page_explains_the_refusal_and_keeps_the_draft(self, shop, web):
        doc = draft(shop, day=dt.date(timezone.localdate().year + 1, 1, 1))
        response = web.post(f"/dokumente/{doc.pk}/festschreiben/")
        assert response.status_code == 200 and "Das Belegdatum liegt im Jahr" in response.content.decode()
        doc.refresh_from_db()
        assert doc.status == Document.Status.DRAFT and doc.number is None

    @pytest.mark.parametrize("doc_type", [Document.Type.QUOTE, Document.Type.DELIVERY_NOTE])
    def test_other_sequences_are_protected_too(self, shop, doc_type):
        year = timezone.localdate().year
        doc = create_draft(shop.company, doc_type, shop.org, issue_date=dt.date(year + 1, 1, 1))
        add_line(doc, text="x", quantity=D("1"), unit_code="HUR", unit_price=D("1"))
        with pytest.raises(DocumentError, match="Belegdatum"):
            finalize(doc)

    def test_cancellation_dated_next_year_is_refused(self, shop):
        invoice = finalize(draft(shop))
        with pytest.raises(DocumentError, match="Belegdatum"):
            cancel_invoice(invoice, issue_date=dt.date(timezone.localdate().year + 1, 1, 1), reason="x")
        assert not Document.objects.filter(parent=invoice).exists()

    def test_draft_from_a_closed_year_gets_a_message(self, shop, web):
        finalize(draft(shop, day=dt.date(2026, 1, 2)))
        late = draft(shop, day=dt.date(2025, 12, 31))
        assert web.post(f"/dokumente/{late.pk}/festschreiben/").status_code < 500


class TestOneBrokenSeries:
    def test_button_names_the_series_customer_and_reason(self, shop, web):
        broken_series(shop)
        series(shop, name="B gesund", start=timezone.localdate())
        page = web.post("/wiederkehrend/erzeugen/", follow=True).content.decode()
        assert "Nicht angelegt: „A kaputt“ (Alt): Alt ist nur als Lieferant angelegt" in page
        assert "1 Entwurf/Entwürfe angelegt" in page

    def test_button_does_not_say_nothing_is_due_when_all_fail(self, shop, web):
        broken_series(shop)
        page = web.post("/wiederkehrend/erzeugen/", follow=True).content.decode()
        assert "Nicht angelegt" in page and "Nichts fällig" not in page and "Entwürfe angelegt" not in page

    def test_series_name_in_the_message_is_escaped(self, shop, web):
        broken_series(shop, name="<script>alert(1)</script>")
        page = web.post("/wiederkehrend/erzeugen/", follow=True).content.decode()
        assert "&lt;script&gt;alert(1)" in page and "<script>alert(1)" not in page

    def test_worker_tells_the_admins(self, shop):
        shop.user.email = "inhaber@example.org"
        shop.user.save()
        broken_series(shop, auto_send=True)
        generate_due(shop.company, today=MARCH, auto_send=True)
        (note,) = mail.outbox
        assert note.to == ["inhaber@example.org"] and "„A kaputt“ (Alt)" in note.body

    def test_unusable_start_date_does_not_stop_the_others(self, shop):
        series(shop, name="A kaputt", start=dt.date(9999, 12, 1))
        series(shop, name="B gesund")
        try:
            generate_due(shop.company, today=MARCH, auto_send=True)
        except Exception:  # noqa: BLE001 – reporting the failure at the end is fine
            pass
        assert RecurringRun.objects.filter(recurring__name="B gesund").exists()

    def test_button_of_a_single_series_gives_a_message(self, shop, web):
        s = broken_series(shop)
        assert web.post(f"/wiederkehrend/{s.pk}/erzeugen/").status_code < 500

    def test_drafts_made_before_the_failure_are_reported(self, shop, monkeypatch):
        shop.user.email = "inhaber@example.org"
        shop.user.save()
        series(shop)
        add = recurring_services._add_series_line
        calls = []

        def second_period_fails(*args):
            calls.append(args)
            if len(calls) > 1:
                raise DocumentError("April geht nicht")
            add(*args)

        monkeypatch.setattr(recurring_services, "_add_series_line", second_period_fails)
        generate_due(shop.company, today=APRIL, auto_send=True)
        (run,) = RecurringRun.objects.all()
        assert any(f"/dokumente/{run.document_id}/" in m.body for m in mail.outbox)

    @pytest.mark.parametrize("how", ["job", "command"])
    def test_failure_is_visible_without_an_admin_address(self, shop, how):
        broken_series(shop)
        if how == "job":  # shown by `skontio doctor worker`
            output = _recurring()
        else:
            out = io.StringIO()
            call_command("recurring", stdout=out, stderr=out)
            output = out.getvalue()
        assert "A kaputt" in output or "nicht angelegt" in output
