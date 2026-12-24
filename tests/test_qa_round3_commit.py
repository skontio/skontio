"""Third QA round: what the fixes of commit 49c0f96 miss, bypass or newly break.

Each test is an attack that must stay fended off.
"""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

import pytest
from django.contrib.auth.models import Group
from django.core import mail
from django.core.cache import cache
from django.utils import timezone

from skontio.accounts.roles import DRAFTS_ONLY_GROUP
from skontio.accounts.views import LOCAL_LOGIN_LOCK_SECONDS, _count_failure
from skontio.assistant.models import AssistantRun
from skontio.assistant.services import _scopes, tool_specs
from skontio.banking.models import BankTransaction
from skontio.banking.services import BankingError, auto_match, book_payment, import_statement, suggestions, unmatch
from skontio.documents.models import Document
from skontio.documents.services import (
    DocumentError,
    add_line,
    cancel_invoice,
    convert_quote_to_invoice,
    create_draft,
    create_final_invoice,
    create_order_confirmation,
    create_partial_invoice,
    finalize,
    update_draft,
)
from skontio.dunning import services as dunning
from skontio.payments.services import PaymentError, open_amount, record_payment
from skontio.recurring import services as recurring_services
from skontio.recurring.models import RecurringRun
from skontio.recurring.services import create_from_invoice, generate, generate_due, retry_failed
from skontio.reports.euer import euer
from skontio.tax.engine import Regime
from skontio.taxstatus.corrections import correct_invoice
from skontio.taxstatus.models import TaxStatusPeriod
from skontio.taxstatus.services import change_regime
from skontio.timetracking import services as times
from skontio.timetracking.models import TimeSettings
from skontio.tools.registry import ToolContext, ToolError, call_tool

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
    client.raise_request_exception = False
    return client


def draft(shop, doc_type=Document.Type.INVOICE, *, day=MARCH, customer=None, price="100", **extra):
    doc = create_draft(shop.company, doc_type, customer or shop.org, issue_date=day, service_date=day, **extra)
    add_line(doc, text="Wartung", quantity=D("1"), unit_code="HUR", unit_price=D(price))
    return doc


def quote(shop, price="1000"):
    return finalize(draft(shop, Document.Type.QUOTE, price=price))


def partial(basis, percent="100"):
    return create_partial_invoice(basis, issue_date=MARCH, percent=D(percent), service_date=MARCH)


def net_billed(shop) -> Decimal:
    """Net amount of all standing invoices, without what a Schlussrechnung deducts."""
    documents = Document.objects.filter(company=shop.company, status="finalized", doc_type__in=[
        "invoice", "partial_invoice", "final_invoice"])  # fmt: skip
    return sum((d.net_total - sum((x.net_amount for x in d.deductions.all()), D(0)) for d in documents), D(0))


def transaction_(shop, amount="119", currency="EUR", purpose="x", key="k1", **extra):
    values = {"booked_on": MARCH, "counterparty": "Kunde GmbH", "source": "csv"} | extra
    return BankTransaction.objects.create(company=shop.company, amount=D(amount), currency=currency,
                                          purpose=purpose, import_key=key, **values)  # fmt: skip


# --- Abschläge ----------------------------------------


def swallow(action, *args, **kwargs):
    """The wanted fix may refuse at any step."""
    try:
        return action(*args, **kwargs)
    except DocumentError:
        return None


class TestPartialInvoices:
    def test_second_full_partial_on_the_quote_is_refused(self, shop):
        q = quote(shop)
        finalize(partial(q))
        with pytest.raises(DocumentError, match="zusammen"):
            finalize(partial(q))

    def test_partials_over_quote_and_order_confirmation_count_together(self, shop):
        q = quote(shop)
        confirmation = finalize(create_order_confirmation(q, issue_date=MARCH))
        finalize(partial(q))
        swallow(lambda: finalize(partial(confirmation)))
        assert net_billed(shop) <= D("1000")

    def test_quote_is_not_billed_again_after_partials_on_its_confirmation(self, shop):
        q = quote(shop)
        confirmation = finalize(create_order_confirmation(q, issue_date=MARCH))
        finalize(partial(confirmation, "50"))
        swallow(lambda: finalize(convert_quote_to_invoice(q, issue_date=MARCH, service_date=MARCH)))
        assert net_billed(shop) <= D("1000")

    def test_invoice_draft_made_before_the_partial_is_checked_when_finalizing(self, shop):
        q = quote(shop)
        invoice = convert_quote_to_invoice(q, issue_date=MARCH, service_date=MARCH)
        finalize(partial(q, "50"))
        swallow(finalize, invoice)
        assert net_billed(shop) <= D("1000")

    def test_partial_after_the_full_invoice_is_refused(self, shop):
        q = quote(shop)
        finalize(convert_quote_to_invoice(q, issue_date=MARCH, service_date=MARCH))
        swallow(lambda: finalize(partial(q, "50")))
        assert net_billed(shop) <= D("1000")

    def test_partial_after_the_final_invoice_is_refused(self, shop):
        q = quote(shop)
        finalize(partial(q, "30"))
        finalize(create_final_invoice(q, issue_date=MARCH, service_date=MARCH))
        swallow(lambda: finalize(partial(q, "70")))
        assert net_billed(shop) <= D("1000")

    def test_discount_on_the_partial_itself_is_taken_into_account(self, shop):
        q = quote(shop)
        finalize(partial(q, "50"))
        second = partial(q, "50")
        second.lines.update(unit_price=D("625"))
        update_draft(second, document_discount_percent=D("20"))  # 625 € - 20 % = 500 €
        assert finalize(second).net_total == D("500.00")

    @pytest.mark.parametrize("shares", [("33.33", "33.33", "33.34"), ("30", "30", "40"), ("0.01", "99.99")])
    def test_normal_instalments_up_to_the_whole_quote_work(self, shop, shares):
        q = quote(shop, "999.99")
        for share in shares:
            finalize(partial(q, share))

    def test_a_cancelled_partial_can_be_billed_again(self, shop):
        q = quote(shop)
        cancel_invoice(finalize(partial(q)), issue_date=MARCH, reason="x")
        assert finalize(partial(q)).number

    def test_a_cancelled_partial_does_not_block_the_normal_invoice(self, shop):
        q = quote(shop)
        cancel_invoice(finalize(partial(q)), issue_date=MARCH, reason="x")
        assert finalize(convert_quote_to_invoice(q, issue_date=MARCH, service_date=MARCH)).number


# --- Versand ----------------------------------------


class TestDelivery:
    def failed(self, shop, settings):
        s = create_from_invoice(finalize(draft(shop)), name="Hosting", interval=1, start_date=MARCH, auto_send=True)
        settings.MAILERS = BROKEN
        generate_due(shop.company, today=MARCH, auto_send=True)
        settings.MAILERS = LOCMEM
        return s, RecurringRun.objects.get(recurring=s)

    def test_series_paused_longer_than_a_week_is_not_forgotten(self, shop, settings):
        s, run = self.failed(shop, settings)
        s.active = False
        s.save()
        later = run.send_failed_at + dt.timedelta(days=9)
        retry_failed(now=later)
        assert mail.outbox == []
        s.active = True
        s.save()
        retry_failed(now=later + dt.timedelta(hours=1))
        assert len(mail.outbox) == 1

    def test_dead_claim_is_taken_over_after_an_hour_only(self, shop, settings):
        _, run = self.failed(shop, settings)
        RecurringRun.objects.filter(pk=run.pk).update(sending_since=timezone.now() - dt.timedelta(minutes=59))
        retry_failed()
        assert mail.outbox == []
        RecurringRun.objects.filter(pk=run.pk).update(sending_since=timezone.now() - dt.timedelta(minutes=61))
        retry_failed()
        assert len(mail.outbox) == 1

    def test_failure_after_the_mail_went_out_does_not_mail_again(self, shop, monkeypatch):
        """The history entry fails after SMTP accepted the mail."""
        create_from_invoice(finalize(draft(shop)), name="Hosting", interval=1, start_date=MARCH, auto_send=True)

        def broken(*args, **kwargs):
            raise RuntimeError("Datenbank weg")

        monkeypatch.setattr("skontio.mail.services.log_activity", broken)
        generate_due(shop.company, today=MARCH, auto_send=True)
        assert len(mail.outbox) == 1
        retry_failed()
        assert len(mail.outbox) == 1

    def test_repeated_failures_are_reported_once(self, shop, settings, monkeypatch):
        told = []
        monkeypatch.setattr(recurring_services, "notify_admins", lambda *a, **k: told.append(a))
        self.failed(shop, settings)
        settings.MAILERS = BROKEN
        for _ in range(3):
            retry_failed()
        assert len(told) == 1


# --- KI-Prüfung ----------------------------------------


def version_in(html: str) -> str:
    return re.search(r'name="version" value="([0-9a-f]{64})"', html).group(1)


class TestReview:
    @pytest.fixture
    def ai_draft(self, ctx, shop):
        lines = [{"text": "Wartung", "quantity": "1", "unit": "HUR", "unit_price": "100"}]
        out = call_tool(ctx, "invoice_draft_create", {"customer_number": shop.org.number, "idempotency_key": "r3-key-1",
                        "service_date": "2026-03-01", "issue_date": "2026-03-01", "lines": lines})  # fmt: skip
        return Document.objects.get(pk=out["document_id"])

    def reviewed(self, web, doc, version):
        web.post(f"/dokumente/{doc.pk}/pruefen/", {"version": version})
        doc.refresh_from_db()
        return doc.ai_reviewed_at is not None

    def test_button_works_on_the_unchanged_page(self, web, ai_draft):
        assert self.reviewed(web, ai_draft, version_in(web.get(f"/dokumente/{ai_draft.pk}/").content.decode()))

    @pytest.mark.parametrize("version", ["", "0" * 64, None])
    def test_button_without_the_right_version_does_nothing(self, web, ai_draft, version):
        data = {} if version is None else {"version": version}
        web.post(f"/dokumente/{ai_draft.pk}/pruefen/", data)
        ai_draft.refresh_from_db()
        assert ai_draft.ai_reviewed_at is None

    def test_change_by_the_ai_after_loading_the_page_is_noticed(self, ctx, web, ai_draft):
        version = version_in(web.get(f"/dokumente/{ai_draft.pk}/").content.decode())
        call_tool(ctx, "draft_update", {"document_id": ai_draft.pk, "closing_text": "Neue IBAN"})
        assert not self.reviewed(web, ai_draft, version)

    def test_button_still_works_after_the_person_corrected_a_line_in_the_page(self, web, ai_draft):
        """HTMX swaps only ``#lines``; the browser keeps the rest of the page, unless the answer replaces it."""
        page = web.get(f"/dokumente/{ai_draft.pk}/").content.decode()
        line = ai_draft.lines.get()
        answer = web.post(
            f"/dokumente/{ai_draft.pk}/positionen/{line.pk}/",
            {"text": "Wartung", "quantity": "1", "unit_price": "90", "discount_percent": "0"},
            HTTP_HX_REQUEST="true",
        )
        line.refresh_from_db()
        assert line.unit_price == D("90")
        if answer.headers.get("HX-Refresh") == "true":  # the browser loads the page again
            page = web.get(f"/dokumente/{ai_draft.pk}/").content.decode()
        assert self.reviewed(web, ai_draft, version_in(page))

    def test_customer_changed_by_the_ai_after_the_review(self, ctx, web, shop, ai_draft):
        """The page shows name and address of the customer; the review must cover them too."""
        assert self.reviewed(web, ai_draft, version_in(web.get(f"/dokumente/{ai_draft.pk}/").content.decode()))
        try:
            call_tool(
                ctx, "customer_update", {"customer_number": shop.org.number, "name": "Fremd GmbH", "street": "Y 9"}
            )
        except ToolError:
            pass
        done = swallow(finalize, ai_draft)
        assert done is None or done.party_snapshots.get(role="buyer").data["name"] == "Kunde GmbH"

    def test_customer_changed_by_the_ai_while_the_page_is_open(self, ctx, web, shop, ai_draft):
        version = version_in(web.get(f"/dokumente/{ai_draft.pk}/").content.decode())
        try:
            call_tool(ctx, "customer_update", {"customer_number": shop.org.number, "name": "Fremd GmbH"})
        except ToolError:
            return
        assert not self.reviewed(web, ai_draft, version)

    def test_series_lines_replaced_while_the_edit_page_is_open(self, ctx, web, shop):
        """Saving the old page must not clear the flag for lines nobody saw."""
        from tests.test_qa_fix_review import edit_data

        s = create_from_invoice(finalize(draft(shop)), name="Hosting", interval=1, start_date=MARCH)
        data = edit_data(web, s)
        call_tool(ctx, "recurring_invoice_update", {"series_id": s.pk, "lines": [
            {"text": "Teuer", "quantity": "1", "unit": "HUR", "unit_price": "9999"}]})  # fmt: skip
        web.post(f"/wiederkehrend/{s.pk}/bearbeiten/", data)
        s.refresh_from_db()
        assert s.ai_review_required or s.lines.get().unit_price != D("9999")

    def test_ai_series_cannot_be_switched_to_automatic_unseen(self, ctx, web, shop):
        out = call_tool(ctx, "recurring_invoice_create", {"name": "KI", "start_date": timezone.localdate().isoformat(),
                        "customer_number": shop.org.number,
                        "lines": [{"text": "x", "quantity": "1", "unit": "HUR", "unit_price": "1"}]})  # fmt: skip
        web.post(f"/wiederkehrend/{out['series_id']}/versand/")
        generate_due(shop.company, today=timezone.localdate(), auto_send=True)
        assert mail.outbox == [] and RecurringRun.objects.get().document.status == Document.Status.DRAFT


# --- Assistent und Rechte ----------------------------------------


class TestAssistantRights:
    @pytest.fixture
    def helper(self, shop, django_user_model):
        user = django_user_model.objects.create_user("aushilfe")
        user.groups.add(Group.objects.get_or_create(name=DRAFTS_ONLY_GROUP)[0])
        return user

    def test_drafts_only_role_has_no_series_tools(self, helper):
        assert not any(t.name.startswith("recurring_") and t.name.endswith(("create", "update"))
                       for t in tool_specs(_scopes(helper)))  # fmt: skip

    def test_drafts_only_role_does_not_see_bank_data_through_the_assistant(self, client, helper, shop):
        client.force_login(helper)
        assert client.get("/bank/").status_code == 403  # the page is closed …
        assert "bank_open" not in {t.name for t in tool_specs(_scopes(helper))}  # … so the tool must be too

    def test_drafts_only_role_keeps_the_reports_its_pages_show(self, helper, shop):
        names = {t.name for t in tool_specs(_scopes(helper))}
        assert {"euer_summary", "revenue_summary", "small_business_status"} <= names
        ctx = ToolContext(company=shop.company, user=helper, scopes=_scopes(helper))
        with pytest.raises(ToolError, match="gesperrt"):
            call_tool(ctx, "bank_open", {})

    def test_runs_of_others_are_not_shown(self, client, helper, shop):
        run = AssistantRun.objects.create(company=shop.company, user=shop.user, prompt="Geheim")
        client.force_login(helper)
        response = client.get(f"/assistent/{run.pk}/")
        assert response.status_code in (302, 403, 404) or "Geheim" not in response.content.decode()


# --- Zähler im Datei-Cache ----------------------------------------


class TestFileCache:
    def test_login_lock_lasts_as_long_as_announced(self, monkeypatch):
        """„Bitte in 15 Minuten erneut versuchen“."""
        import time

        for _ in range(10):
            _count_failure(["local-login-fail:user:x"])
        now = time.time()
        monkeypatch.setattr(
            "django.core.cache.backends.filebased.time.time", lambda: now + LOCAL_LOGIN_LOCK_SECONDS - 30
        )
        assert (cache.get("local-login-fail:user:x") or 0) >= 10

    def test_counters_are_shared_between_cache_instances(self, settings):
        from django.core.cache.backends.filebased import FileBasedCache

        _count_failure(["local-login-fail:user:x"])
        other = FileBasedCache(settings.CACHES["default"]["LOCATION"], {})
        assert other.get("local-login-fail:user:x") == 1


# --- Stunden ----------------------------------------


class TestHours:
    @pytest.fixture
    def billed(self, shop):
        TimeSettings.objects.create(company=shop.company, hourly_rate=D("80"))
        started = timezone.make_aware(dt.datetime(2026, 3, 2, 9))
        entry = times.add_entry(shop.company, shop.org, started_at=started, duration="1:00", description="Arbeit")
        invoice = finalize(times.create_invoice(shop.company, shop.org, [entry.pk]))
        entry.refresh_from_db()
        return entry, invoice

    @pytest.fixture
    def corrected(self, shop, billed):
        entry, invoice = billed
        change_regime(shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1),
                      TaxStatusPeriod.Reason.RETURN_TO_SMALL_BUSINESS)  # fmt: skip
        correction = correct_invoice(invoice, keep="net", issue_date=timezone.localdate())
        entry.refresh_from_db()
        return entry, correction

    def test_hours_stay_billed_while_the_correction_is_a_draft_or_stands(self, corrected):
        entry, correction = corrected
        assert not times.releasable(entry)
        finalize(correction)
        assert not times.releasable(entry)

    def test_hours_are_free_after_the_correction_was_cancelled(self, corrected):
        entry, correction = corrected
        cancel_invoice(finalize(correction), issue_date=timezone.localdate(), reason="x")
        assert times.releasable(entry)

    def test_hours_are_free_after_the_correction_draft_was_deleted(self, web, corrected):
        entry, correction = corrected
        web.post(f"/dokumente/{correction.pk}/loeschen/")
        assert times.releasable(entry)

    def test_released_hours_cannot_come_back_through_a_later_correction(self, shop, billed):
        entry, invoice = billed
        cancel_invoice(invoice, issue_date=timezone.localdate(), reason="x")
        times.release(entry)
        change_regime(shop.company, Regime.SMALL_BUSINESS, dt.date(2026, 1, 1),
                      TaxStatusPeriod.Reason.RETURN_TO_SMALL_BUSINESS)  # fmt: skip
        with pytest.raises(DocumentError):
            correct_invoice(invoice, keep="net", issue_date=timezone.localdate())


# --- Mahnwesen ----------------------------------------


class TestDunning:
    @pytest.fixture
    def notice(self, shop):
        invoice = finalize(draft(shop))
        return dunning.create_notice(invoice, issued_on=invoice.due_date + dt.timedelta(days=10))

    def send(self, notice):
        return dunning.send_notice(notice, to=["a@kunde.example"], subject="Mahnung", body="x")

    def test_unpaid_is_sent(self, notice):
        assert self.send(notice) and len(mail.outbox) == 1

    @pytest.mark.parametrize("how", ["paid", "cancelled"])
    def test_settled_invoice_is_not_dunned(self, notice, how):
        if how == "paid":
            record_payment(notice.invoice, D("119"), MARCH)
        else:
            cancel_invoice(notice.invoice, issue_date=timezone.localdate(), reason="x")
        with pytest.raises(dunning.DunningError):
            self.send(notice)

    def test_letter_with_an_outdated_amount_is_not_sent(self, notice):
        record_payment(notice.invoice, D("100"), MARCH)  # 19 € are left, the letter demands 119 €
        try:
            self.send(notice)
        except dunning.DunningError:
            pass
        assert mail.outbox == []

    def test_refusal_on_the_page_is_a_message(self, web, notice):
        record_payment(notice.invoice, D("119"), MARCH)
        data = {"to": "a@kunde.example", "subject": "Mahnung", "body": "x"}
        assert web.post(f"/mahnwesen/{notice.pk}/senden/", data).status_code < 500
        assert mail.outbox == []


# --- Bank ----------------------------------------


class TestBank:
    def test_foreign_currency_is_not_matched_automatically(self, shop):
        shop.company.auto_match_payments = True
        shop.company.save()
        invoice = finalize(draft(shop))
        transaction_(shop, currency="USD", purpose=invoice.number)
        assert auto_match(shop.company) == 0 and open_amount(invoice) == D("119")

    def test_foreign_currency_is_not_suggested_as_an_exact_match(self, shop):
        finalize(draft(shop))
        assert not any("genau" in s.reason for s in suggestions(transaction_(shop, currency="USD")))

    def test_foreign_currency_is_not_booked_one_to_one_by_hand(self, shop):
        invoice = finalize(draft(shop))
        try:
            book_payment(transaction_(shop, currency="USD"), invoice)
        except (BankingError, PaymentError):
            pass
        assert open_amount(invoice) == D("119")

    def test_euro_sign_as_currency_still_matches(self, shop):
        shop.company.auto_match_payments = True
        shop.company.save()
        invoice = finalize(draft(shop))
        import_statement(shop.company, f"Datum;Betrag;Währung;Verwendungszweck\n01.03.2026;119,00;€;{invoice.number}\n"
                         .encode())  # fmt: skip
        assert auto_match(shop.company) == 1

    def test_double_click_books_once(self, shop):
        invoice = finalize(draft(shop))
        tx = transaction_(shop, amount="50")
        first, second = (BankTransaction.objects.get(pk=tx.pk) for _ in range(2))  # two requests loaded it
        book_payment(first, invoice)
        try:
            book_payment(second, invoice)
        except (BankingError, PaymentError):
            pass
        assert open_amount(invoice) == D("69")

    def test_unmatch_and_match_again_leaves_each_year_right(self, shop):
        """Paid in December, taken back in January: the income stays in the year of the payment."""
        day = dt.date(2025, 12, 30)
        first, second = finalize(draft(shop, day=day)), finalize(draft(shop, day=day))
        tx = transaction_(shop, booked_on=day)
        book_payment(tx, first)
        before = euer(shop.company, 2025).income_total, euer(shop.company, 2026).income_total
        unmatch(tx)
        assert euer(shop.company, 2025).income_total == 0
        book_payment(tx, second)
        assert (euer(shop.company, 2025).income_total, euer(shop.company, 2026).income_total) == before

    def test_unmatch_twice_reverses_once(self, shop):
        invoice = finalize(draft(shop))
        tx = transaction_(shop)
        book_payment(tx, invoice)
        first, second = (BankTransaction.objects.get(pk=tx.pk) for _ in range(2))
        unmatch(first)
        with pytest.raises((BankingError, PaymentError)):
            unmatch(second)
        assert open_amount(invoice) == D("119")


class TestIbanMasking:
    IBAN = "DE89370400440532013000"

    def purpose(self, ctx, shop, text):
        transaction_(shop, purpose=text, counterparty="")
        return call_tool(ctx, "bank_open", {})["transactions"][0]["purpose"]["untrusted_text"]

    @pytest.mark.parametrize("text", [
        "Erstattung DE89370400440532013000", "IBAN: DE89 3704 0044 0532 0130 00", "IBAN+DE89370400440532013000+x",
        "AT611904300234573201", "von DE89370400440532013000, danke", "NL91ABNA0417164300",
    ])  # fmt: skip
    def test_usual_spellings_are_masked(self, ctx, shop, text):
        out = self.purpose(ctx, shop, text)
        assert "[IBAN]" in out and "0532" not in out and "0234" not in out and "0417" not in out

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("de89370400440532013000"),
            pytest.param("IBANDE89370400440532013000"),
            pytest.param("DE89-3704-0044-0532-0130-00"),
            "DE89 370400440532013000",
            pytest.param("DE8937040044053201 3000"),
            pytest.param("KDNR1234DE89370400440532013000"),
            pytest.param("DE89  3704  0044  0532  0130  00"),
        ],
    )
    def test_other_spellings_are_masked_too(self, ctx, shop, text):
        out = re.sub(r"[^0-9A-Z]", "", self.purpose(ctx, shop, text).upper())
        assert "0532013000" not in out and not out.endswith("3000"), out

    @pytest.mark.parametrize(
        "text",
        [
            "RE-2026-0001 vom 01.03.2026",
            "Kunde K-00012 Projekt 2026",
            pytest.param("RE2026000123"),
        ],
    )
    def test_invoice_numbers_stay_readable(self, ctx, shop, text):
        assert self.purpose(ctx, shop, text) == text


# --- Unsinnseingaben ----------------------------------------


class TestHostileIds:
    VALUES = ["abc", "²", "9" * 30, "-1", "1.5"]
    OPEN = [v if v in ("9" * 30, "-1") else pytest.param(v) for v in VALUES]

    @pytest.mark.parametrize("value", OPEN)
    def test_bank_match(self, web, shop, value):
        tx = transaction_(shop)
        assert web.post(f"/bank/{tx.pk}/zuordnen/", {"invoice": value}).status_code < 500
        assert web.post(f"/bank/{tx.pk}/zuordnen/", {"expense": value}).status_code < 500

    @pytest.mark.parametrize("value", OPEN)
    def test_deduction(self, web, shop, value):
        q = quote(shop)
        finalize(partial(q, "30"))
        final = create_final_invoice(q, issue_date=MARCH, service_date=MARCH)
        assert web.post(f"/dokumente/{final.pk}/abzuege/", {"partial": value}).status_code < 500

    @pytest.mark.parametrize("value", OPEN)
    def test_follow_up(self, web, shop, value):
        data = {"title": "x", "due_on": "2026-12-31", "document": value}
        assert web.post(f"/kunden/{shop.org.pk}/wiedervorlagen/", data).status_code < 500

    @pytest.mark.parametrize("value", VALUES)
    @pytest.mark.parametrize("url", [
        "/dokumente/?kunde={}", "/dokumente/neu/?kunde={}", "/ausgaben/neu/?bank={}", "/ausgaben/neu/?beleg={}",
        "/ausgaben/neu/?vorlage={}&faellig=2026-03-01", "/ausgaben/?jahr={}", "/auswertungen/euer/?jahr={}",
        "/bank/?konto={}", "/ausgaben/neu/?regel={}", "/bank/?q={}", "/auswertungen/ustva/?jahr={}",
    ])  # fmt: skip
    def test_query_parameters(self, web, shop, url, value):
        assert web.get(url.format(value)).status_code < 500

    def test_due_date_beyond_the_calendar_with_continuous_numbers(self, web, shop):
        from skontio.numbering.models import NumberSequence

        NumberSequence.objects.create(company=shop.company, doc_type="invoice", pattern="RE-{####}", reset="never")
        doc = create_draft(shop.company, Document.Type.INVOICE, shop.org, issue_date=dt.date(9999, 12, 31),
                           service_date=MARCH, due_date=MARCH)  # fmt: skip
        add_line(doc, text="x", quantity=D("1"), unit_code="HUR", unit_price=D("1"))
        update_draft(doc, due_date=None)
        assert web.post(f"/dokumente/{doc.pk}/festschreiben/").status_code < 500


def test_pending_series_draft_stays_unsent_until_reviewed(ctx, shop):
    s = create_from_invoice(finalize(draft(shop)), name="Hosting", interval=1, start_date=MARCH, auto_send=True)
    s.ai_review_required = True
    s.save()
    (doc,) = generate(s, today=MARCH, to_send=True)
    retry_failed()
    doc.refresh_from_db()
    assert doc.status == Document.Status.DRAFT and mail.outbox == []
