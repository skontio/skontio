"""Third QA round: files from outside – Papierkram export, CSV, bank statements, receipt mailbox and inbox.

All fixtures are invented. Each test is an attack that must stay fended off.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import struct
import zipfile
from decimal import Decimal
from email.message import EmailMessage

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from skontio.banking.models import BankTransaction
from skontio.banking.parsers import StatementError, parse_camt053, parse_csv, parse_mt940
from skontio.banking.services import BankingError, auto_match, import_statement
from skontio.crm.models import Customer
from skontio.documents.models import Document
from skontio.documents.services import add_line, create_draft, finalize
from skontio.expenses import mailbox
from skontio.expenses.models import PendingReceipt, ReceiptMail
from skontio.imports.papierkram import PapierkramError, import_papierkram
from skontio.inbox.models import IncomingInvoice
from skontio.payments.models import Payment
from skontio.payments.services import open_amount, paid_amount
from skontio.web import transfer
from tests.test_import_papierkram import FILES, export

D = Decimal
MARCH = dt.date(2026, 3, 1)
CONTACTS = "Name;Kontaktart;Kunden-/Lieferantennr.;Straße (Post);PLZ (Post);Stadt (Post);Land (Post)\n"
INVOICES = "Rechnungsnr.;Betreff;Kundennummer;Datum;Status;Typ;Netto;USt.;Brutto;Bezahlt\n"
PAYMENTS = "Buchung;Kundennummer;Rechnungsnummer;Belegnummer;Datum;Betrag\n"


@pytest.fixture
def web(client, shop):
    client.force_login(shop.user)
    client.raise_request_exception = False
    return client


@pytest.fixture
def empty(db, django_user_model):
    """A fresh installation: the usual moment for a move."""
    from skontio.core.models import Company
    from skontio.tax.engine import Regime
    from skontio.taxstatus.services import start_regime

    company = Company.objects.create(name="Neu", street="W", postcode="1", city="S", tax_number="1/2/3",
                                     iban="DE02120300000000202051")  # fmt: skip
    start_regime(company, Regime.SMALL_BUSINESS, dt.date(2025, 1, 1))
    return company


def contact(number, name="Musterverein e.V."):
    return f"{name};Kunde;{number};Hauptstr. 1;12345;Musterstadt;Deutschland\n"


def invoice_row(number, customer="K-00001", amount="100,00", paid="0,00", day="02.02.2026", status="Offen"):
    return f"{number};Pflege;{customer};{day};{status};Rechnung;{amount};0,00;{amount};{paid}\n"


# --- Papierkram ----------------------------------------


class TestPapierkramContent:
    def test_contacts_in_any_order(self, empty):
        """Papierkram and Skontio both number K-00001 …; the export need not be sorted by number."""
        report = import_papierkram(empty, export({"Kontakte.csv": CONTACTS + contact("K-00002", "Zwei GmbH")
                                                  + contact("K-00001", "Eins GmbH")}))  # fmt: skip
        assert report.ok and set(Customer.objects.values_list("number", flat=True)) == {"K-00001", "K-00002"}

    def test_contact_without_number_between_numbered_ones(self, empty):
        rows = contact("", "Ohne Nummer GmbH") + contact("K-00001", "Eins GmbH")
        report = import_papierkram(empty, export({"Kontakte.csv": CONTACTS + rows}))
        assert report.ok and Customer.objects.count() == 2

    def test_two_equal_payments_on_one_day_are_both_taken_over(self, empty):
        report = import_papierkram(empty, export({
            "Kontakte.csv": CONTACTS + contact("K-00001"),
            "Rechnungen.csv": INVOICES + invoice_row("R-00001", paid="100,00", status="Bezahlt"),
            "Zahlungseingänge.csv": PAYMENTS + 'x;K-00001;R-00001;"";2026-02-05;50,00\n' * 2,
        }))  # fmt: skip
        assert report.ok
        assert paid_amount(Document.objects.get(number="R-00001")) == D("100.00")

    def test_second_import_does_not_book_payments_twice(self, empty):
        files = {"Kontakte.csv": CONTACTS + contact("K-00001"), "Rechnungen.csv": INVOICES + invoice_row("R-00001"),
                 "Zahlungseingänge.csv": PAYMENTS + 'x;K-00001;R-00001;"";2026-02-05;50,00\n'}  # fmt: skip
        import_papierkram(empty, export(files))
        import_papierkram(empty, export(files))
        assert Payment.objects.count() == 1

    def test_yearly_numbers_are_continued_or_at_least_do_not_block_invoices(self, empty):
        """Papierkram allows RE-2026-0001 – exactly what Skontio would hand out first."""
        report = import_papierkram(empty, export({
            "Kontakte.csv": CONTACTS + contact("K-00001"),
            "Rechnungen.csv": INVOICES + invoice_row("RE-2026-0001") + invoice_row("RE-2026-0002"),
        }))  # fmt: skip
        assert report.ok
        doc = create_draft(empty, Document.Type.INVOICE, Customer.objects.get(), issue_date=MARCH, service_date=MARCH)
        add_line(doc, text="x", quantity=D("1"), unit_code="HUR", unit_price=D("1"))
        assert finalize(doc).number not in ("RE-2026-0001", "RE-2026-0002")

    def test_wrong_total_imports_nothing(self, empty):
        bad = "R-1;x;K-00001;02.02.2026;Offen;Rechnung;100,00;0,00;999,00;0,00\n"
        report = import_papierkram(empty, export({"Kontakte.csv": CONTACTS + contact("K-00001"),
                                                  "Rechnungen.csv": INVOICES + bad}))  # fmt: skip
        assert not report.ok and not Document.objects.exists() and not Customer.objects.exists()

    def test_payment_above_the_open_amount_imports_nothing(self, empty):
        report = import_papierkram(empty, export({
            "Kontakte.csv": CONTACTS + contact("K-00001"), "Rechnungen.csv": INVOICES + invoice_row("R-1"),
            "Zahlungseingänge.csv": PAYMENTS + 'x;K-00001;R-1;"";2026-02-05;500,00\n',
        }))  # fmt: skip
        assert not report.ok and not Payment.objects.exists()

    def test_html_and_formulas_stay_text(self, empty, client, django_user_model):
        client.force_login(django_user_model.objects.create_user("chef", is_staff=True))
        data = export({"Kontakte.csv": CONTACTS + contact("K-00001", "<script>alert(1)</script>")
                       + contact("K-00002", "=HYPERLINK(1)")})  # fmt: skip
        page = client.post("/einstellungen/umzug/papierkram/", {"export": SimpleUploadedFile("e.zip", data),
                                                                "aktion": "importieren"})  # fmt: skip
        assert b"<script>alert(1)" not in page.content
        assert "'=HYPERLINK" in client.get("/kunden/export.csv").content.decode("utf-8-sig")


def flip_flag(data: bytes, bit: int) -> bytes:
    """Set a general purpose flag in all local and central headers (bit 0: encrypted)."""
    raw = bytearray(data)
    for magic, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = raw.find(magic)
        while start >= 0:
            (flags,) = struct.unpack_from("<H", raw, start + offset)
            struct.pack_into("<H", raw, start + offset, flags | bit)
            start = raw.find(magic, start + 4)
    return bytes(raw)


def broken_archives():
    good = export(FILES)
    encrypted = flip_flag(good, 1)
    damaged = good.replace(b"Musterverein e.V.;Kunde", b"Musterverein e.X.;Kunde", 1)  # CRC no longer fits
    method = bytearray(good)
    for magic, offset in ((b"PK\x03\x04", 8), (b"PK\x01\x02", 10)):
        start = method.find(magic)
        while start >= 0:
            struct.pack_into("<H", method, start + offset, 99)
            start = method.find(magic, start + 4)
    long_field = export({"Kontakte.csv": CONTACTS + contact("K-1", "x" * 200_000)})
    return {"encrypted": encrypted, "damaged": damaged, "unknown-method": bytes(method), "long-field": long_field}


class TestPapierkramArchive:
    @pytest.mark.parametrize("kind", ["encrypted", "damaged", "unknown-method", "long-field"])
    def test_unreadable_archives_give_a_message(self, empty, kind):
        with pytest.raises(PapierkramError):
            import_papierkram(empty, broken_archives()[kind])

    def test_zip_bomb_is_refused(self, empty):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("Kontakte.csv", b"0" * (21 * 1024 * 1024))
        with pytest.raises(PapierkramError, match="20 MB"):
            import_papierkram(empty, buffer.getvalue())

    def test_paths_and_unknown_files_in_the_archive_are_harmless(self, empty):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("../../etc/Kontakte.csv", CONTACTS + contact("K-00001"))
            archive.writestr("evil.py", "raise SystemExit")
        assert import_papierkram(empty, buffer.getvalue()).ok

    def test_only_admins(self, client, shop, django_user_model):
        client.force_login(django_user_model.objects.create_user("aushilfe"))
        data = {"export": SimpleUploadedFile("e.zip", export()), "aktion": "importieren"}
        assert client.post("/einstellungen/umzug/papierkram/", data).status_code == 403


# --- CSV ----------------------------------------


class TestCsvImport:
    @pytest.mark.parametrize("price", ["1,234.50", "12,345.67"])
    def test_english_thousands_are_right_or_refused(self, shop, price):
        assert transfer.parse_amount(price) in (None, D(price.replace(",", "")))

    @pytest.mark.parametrize(("price", "value"), [("1234,50", "1234.50"), ("1.234,50", "1234.50"),
                                                  ("1234.50", "1234.50"), ("1.234", "1234")])  # fmt: skip
    def test_documented_spellings(self, price, value):
        assert transfer.parse_amount(price) == D(value)

    @pytest.mark.parametrize("data", [
        b"Name;Name\nA;B\n", b"\xff\xfeN\x00a\x00m\x00e\x00", b"Name\n" + b"x" * 200_000, b'Name\n"offen',
        "Name;Zahlungsziel\nA;٣٠\n".encode(), b"Name;Land\nA;d\n", b"Name;E-Mail\nA;x@y\n",
    ])  # fmt: skip
    def test_hostile_files_never_crash(self, web, data):
        upload = {"file": SimpleUploadedFile("k.csv", data)}
        assert web.post("/kunden/import/", upload).status_code < 500


# --- Bank ----------------------------------------


def camt(*entries, iban="DE02120300000000202051", kind="Stmt"):
    return (
        f"<Document><{kind}><Acct><Id><IBAN>{iban}</IBAN></Id></Acct>{''.join(entries)}</{kind}></Document>"
    ).encode()


def entry(amount="119.00", purpose="x", status="BOOK", mark="CRDT", currency="EUR", name="Kunde GmbH"):
    return (f'<Ntry><Amt Ccy="{currency}">{amount}</Amt><CdtDbtInd>{mark}</CdtDbtInd><Sts>{status}</Sts>'
            f"<BookgDt><Dt>2026-03-05</Dt></BookgDt><NtryDtls><TxDtls><RltdPties><Dbtr><Nm>{name}</Nm></Dbtr></RltdPties>"
            f"<RmtInf><Ustrd>{purpose}</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>")  # fmt: skip


class TestBankFiles:
    def invoice(self, shop):
        shop.company.auto_match_payments = True
        shop.company.save()
        doc = create_draft(shop.company, Document.Type.INVOICE, shop.org, issue_date=MARCH, service_date=MARCH)
        add_line(doc, text="x", quantity=D("1"), unit_code="HUR", unit_price=D("100"))
        return finalize(doc)

    def test_debit_marker_column_is_respected(self):
        """Classic export of the Volks- und Raiffeisenbanken: unsigned amount plus a column with S or H."""
        data = ('Buchungstag;Valuta;Auftraggeber/Empfänger;Verwendungszweck;Währung;Umsatz;Soll/Haben\n'
                "01.03.2026;01.03.2026;Vermieter;Miete;EUR;500,00;S\n"
                "02.03.2026;02.03.2026;Kunde;Rechnung;EUR;119,00;H\n").encode()  # fmt: skip
        assert [r.amount for r in parse_csv(data)] == [D("-500.00"), D("119.00")]

    def test_pending_camt_entries_are_not_booked_as_paid(self, shop):
        doc = self.invoice(shop)
        import_statement(shop.company, camt(entry(purpose=doc.number, status="PDNG"), kind="Rpt"))
        auto_match(shop.company)
        assert open_amount(doc) == D("119")

    def test_pending_csv_entries_are_not_booked_as_paid(self, shop):
        doc = self.invoice(shop)
        data = ("Auftragskonto;Buchungstag;Verwendungszweck;Betrag;Waehrung;Info\n"
                f"DE02120300000000202051;05.03.26;{doc.number};119,00;EUR;Umsatz vorgemerkt\n").encode()  # fmt: skip
        import_statement(shop.company, data)
        auto_match(shop.company)
        assert open_amount(doc) == D("119")

    def test_equal_lines_on_two_accounts_are_both_kept(self, shop):
        """Both accounts are charged the same fee on the same day."""
        fee = entry(amount="5.00", purpose="Kontoführung", mark="DBIT")
        import_statement(shop.company, camt(fee))
        import_statement(shop.company, camt(fee, iban="DE89370400440532013000"))
        assert BankTransaction.objects.count() == 2

    def test_one_file_with_two_accounts(self, shop):
        first, second = camt(entry(purpose="A")), camt(entry(purpose="B"), iban="DE89370400440532013000")
        data = first.replace(b"</Document>", b"") + second.replace(b"<Document>", b"")
        import_statement(shop.company, data)
        assert BankTransaction.objects.get(purpose="B").account.iban == "DE89370400440532013000"

    def test_thousands_without_cents(self):
        (row,) = parse_csv(b"Datum;Betrag\n01.03.2026;1.500\n")
        assert row.amount == D("1500")

    def test_same_statement_twice_adds_nothing(self, shop):
        import_statement(shop.company, camt(entry(), entry()))
        assert import_statement(shop.company, camt(entry(), entry())) == (0, 2)

    def test_batch_booking_keeps_the_total(self):
        batch = entry().replace("</NtryDtls>", "<TxDtls><RmtInf><Ustrd>zweite</Ustrd></RmtInf></TxDtls></NtryDtls>")
        assert [r.amount for r in parse_camt053(camt(batch))] == [D("119.00")]

    @pytest.mark.parametrize("data", [
        b'<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/passwd">]><Document><Stmt><Ntry><Amt Ccy="EUR">1</Amt>'
        b"<BookgDt><Dt>2026-03-01</Dt></BookgDt><AddtlNtryInf>&a;</AddtlNtryInf></Ntry></Stmt></Document>",
        b'<!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]><Document><Stmt><Ntry>'
        b'<Amt Ccy="EUR">1</Amt><BookgDt><Dt>2026-03-01</Dt></BookgDt><AddtlNtryInf>&b;</AddtlNtryInf></Ntry></Stmt>'
        b"</Document>",
    ])  # fmt: skip
    def test_entities_are_never_resolved(self, data):
        try:
            rows = parse_camt053(data)
        except StatementError:
            return
        assert all("root:" not in r.purpose and "aaaa" not in r.purpose for r in rows)

    @pytest.mark.parametrize("amount", ["NaN", "-5", "1e5", "9999999999999", "Infinity", "1,5"])
    def test_impossible_camt_amounts(self, shop, amount):
        with pytest.raises(BankingError):
            import_statement(shop.company, camt(entry(amount=amount)))
        assert not BankTransaction.objects.exists()

    @pytest.mark.parametrize("data", [
        b"Datum;Betrag\n01.03.2026;1_000\n", b"Datum;Betrag\n01.03.2026;NaN\n", b"Datum;Betrag\n31.02.2026;5\n",
        b"Datum;Betrag;Zweck\n01.03.2026;5;" + b"x" * 200_000, b":20:X\n:61:2602300228C5,NMSC\n", b"", b"<", b"<a/>",
        b":20:X\n:61:260301C5,NMSCx\n:86:" + b"?20" * 5000,
    ])  # fmt: skip
    def test_hostile_files_give_a_message(self, web, data):
        assert web.post("/bank/import/", {"statement": SimpleUploadedFile("b.csv", data)}).status_code < 500

    @pytest.mark.parametrize("data", [
        b"Datum;Betrag;Verwendungszweck\n01.03.2026;5,00;a\x00b\n",
        b":20:X\n:25:1\n:60F:C260301EUR0,\n:61:260301C5,NMSCx\n:86:a\x00b\n",
    ], ids=["csv", "mt940"])  # fmt: skip
    def test_nul_byte_is_no_server_error(self, web, data):
        assert web.post("/bank/import/", {"statement": SimpleUploadedFile("b.csv", data)}).status_code < 500

    def test_reversals_in_mt940(self):
        head = b":20:X\n:25:1\n:60F:C260301EUR0,\n"
        rows = parse_mt940(head + b":61:260301RC5,NMSCx\n:61:260301RD7,NMSCx\n")
        assert [r.amount for r in rows] == [D("-5"), D("7")]


# --- Beleg-Postfach und Eingang ----------------------------------------

UBL = """<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2">
<cbc:ID>{number}</cbc:ID><cbc:IssueDate>{day}</cbc:IssueDate><cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
<cac:TaxTotal><cbc:TaxAmount>{tax}</cbc:TaxAmount></cac:TaxTotal>
<cac:LegalMonetaryTotal><cbc:TaxExclusiveAmount>{net}</cbc:TaxExclusiveAmount>
<cbc:TaxInclusiveAmount>{gross}</cbc:TaxInclusiveAmount></cac:LegalMonetaryTotal>
<cac:InvoiceLine><cbc:InvoicedQuantity unitCode="HUR">{quantity}</cbc:InvoicedQuantity>
<cbc:LineExtensionAmount>{line}</cbc:LineExtensionAmount><cac:Item><cbc:Name>x</cbc:Name></cac:Item></cac:InvoiceLine>
</Invoice>"""


def ubl(**values) -> bytes:
    defaults = {
        "number": "L-1",
        "day": "2026-03-01",
        "tax": "19",
        "net": "100",
        "gross": "119",
        "quantity": "1",
        "line": "100",
    }
    return ('<?xml version="1.0"?>' + UBL.format(**(defaults | values))).encode()


def mail_with(*files, message_id="<a@b>", subject="Rechnung", sender="x@lieferant.example") -> bytes:
    message = EmailMessage()
    message["From"], message["Subject"], message["Message-ID"] = sender, subject, message_id
    message.set_content("Anbei")
    for name, data, (main, sub) in files:
        message.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return message.as_bytes()


IMPOSSIBLE = ["NaN", "sNaN", "Infinity", "1e30", "-1e13"]
PDF, XML = ("application", "pdf"), ("application", "xml")


class TestInbox:
    def upload(self, web, data, name="r.xml"):
        return web.post("/eingang/", {"file": SimpleUploadedFile(name, data)})

    def test_normal_invoice(self, web, shop):
        assert self.upload(web, ubl()).status_code == 302
        assert web.get(f"/eingang/{IncomingInvoice.objects.get().pk}/").status_code == 200

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            pytest.param(field, value)
            for field, values in {
                "gross": IMPOSSIBLE,
                "net": IMPOSSIBLE,
                "tax": IMPOSSIBLE,
                "quantity": IMPOSSIBLE[:3],
            }.items()
            for value in values
        ]
        + [("line", v) for v in IMPOSSIBLE]
        + [("quantity", "1e30"), ("quantity", "-1e13"), ("gross", "1E-400")],
    )
    def test_impossible_amounts_never_break_the_pages(self, web, shop, field, value):
        assert self.upload(web, ubl(**{field: value})).status_code < 500
        assert web.get("/eingang/").status_code == 200
        for incoming in IncomingInvoice.objects.all():
            assert web.get(f"/eingang/{incoming.pk}/").status_code == 200

    @pytest.mark.parametrize("day", ["0001-01-01", pytest.param("9999-12-31"), "2026-02-30", ""])
    def test_impossible_dates(self, web, shop, day):
        assert self.upload(web, ubl(day=day)).status_code < 500
        assert web.get("/eingang/").status_code == 200

    def test_external_entities_are_refused(self, web, shop):
        data = b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/passwd">]><a>&x;</a>'
        assert self.upload(web, data).status_code == 200 and not IncomingInvoice.objects.exists()

    def test_entity_in_utf16_is_not_resolved(self, web, shop):
        text = ubl(number="&x;").decode().replace('<?xml version="1.0"?>', '<?xml version="1.0" encoding="utf-16"?>'
               '<!DOCTYPE Invoice [<!ENTITY x SYSTEM "file:///etc/passwd">]>')  # fmt: skip
        self.upload(web, text.encode("utf-16"))
        assert not any("root:" in i.number for i in IncomingInvoice.objects.all())

    def test_html_in_the_invoice_is_escaped(self, web, shop):
        self.upload(web, ubl(number="&lt;script&gt;alert(1)&lt;/script&gt;"))
        page = web.get("/eingang/").content + web.get(f"/eingang/{IncomingInvoice.objects.get().pk}/").content
        assert b"<script>alert(1)" not in page

    def test_original_is_a_download_with_a_safe_name(self, web, shop):
        self.upload(web, ubl(), name='a"\r\nSet-Cookie: x=1.xml')
        response = web.get(f"/eingang/{IncomingInvoice.objects.get().pk}/original/")
        assert response["Content-Disposition"].startswith("attachment") and "Set-Cookie" not in response.headers


class TestMailbox:
    def test_broken_e_invoice_does_not_lose_the_other_receipts(self, shop):
        raw = mail_with(("a.xml", ubl(gross="1e30"), XML), ("b.pdf", b"%PDF-1.7 Beleg", PDF))
        mailbox.import_mail(shop.company, raw)
        assert PendingReceipt.objects.count() == 1

    @pytest.mark.parametrize("part", [
        pytest.param("subject"), "filename",
        pytest.param("message-id"),
    ])  # fmt: skip
    def test_nul_character_does_not_lose_the_receipt(self, shop, part):
        encoded = "=?utf-8?b?" + base64.b64encode(b"a\x00b.pdf").decode() + "?="
        raw = mail_with(("beleg.pdf", b"%PDF-1.7 Beleg", PDF))
        if part == "subject":
            raw = raw.replace(b"Subject: Rechnung", b"Subject: " + encoded.encode())
        elif part == "filename":
            raw = raw.replace(b'filename="beleg.pdf"', b"filename*=utf-8''a%00b.pdf")
        else:
            raw = raw.replace(b"<a@b>", encoded.encode())
        assert mailbox.import_mail(shop.company, raw) is not None
        assert PendingReceipt.objects.count() == 1

    def test_nul_in_the_name_of_an_e_invoice(self, shop):
        raw = mail_with(("r.xml", ubl(), XML)).replace(b'filename="r.xml"', b"filename*=utf-8''a%00b.xml")
        mailbox.import_mail(shop.company, raw)
        assert IncomingInvoice.objects.count() == 1

    @pytest.mark.parametrize(
        "sender",
        [
            "x@evil.example",
            "chef@firma.example.evil.example",
            "chef@sub.firma.example",
            "",
            '"chef@firma.example" <x@evil.example>',
        ],
    )
    def test_allowlist_is_not_fooled_by_look_alikes(self, shop, sender):
        raw = mail_with(("b.pdf", b"%PDF-1.7 Beleg", PDF), sender=sender or "x")
        mailbox.import_mail(shop.company, raw, allowed_senders=["firma.example"])
        assert not PendingReceipt.objects.exists()

    def test_refused_sender_cannot_block_a_later_real_mail(self, shop):
        """A stranger sends a mail with the Message-ID of a real one first."""
        kwargs = {"message_id": "<rechnung-4711@lieferant.example>"}
        mailbox.import_mail(
            shop.company, mail_with(sender="x@evil.example", **kwargs), allowed_senders=["lieferant.example"]
        )
        mailbox.import_mail(shop.company, mail_with(("b.pdf", b"%PDF-1.7 Beleg", PDF), **kwargs),
                            allowed_senders=["lieferant.example"])  # fmt: skip
        assert PendingReceipt.objects.count() == 1

    def test_disguised_files_are_not_filed(self, shop):
        raw = mail_with(("a.pdf", b"MZ\x00\x00", PDF), ("b.pdf", b"<html><script>1</script>", PDF),
                        ("c.svg", b"<?xml version='1.0'?><svg onload='1'/>", ("image", "svg+xml")))  # fmt: skip
        mailbox.import_mail(shop.company, raw)
        assert not PendingReceipt.objects.exists() and ReceiptMail.objects.count() == 1

    def test_at_most_ten_files_per_mail(self, shop):
        mailbox.import_mail(
            shop.company, mail_with(*[(f"{i}.pdf", b"%PDF-1.7 " + bytes([65 + i]), PDF) for i in range(15)])
        )
        assert PendingReceipt.objects.count() == 10
