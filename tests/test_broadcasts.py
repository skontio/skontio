"""Rundnachrichten: one mail per customer, queued by the web request and sent by the worker."""

from __future__ import annotations

import pytest
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile

from skontio.archive.models import Blob
from skontio.crm.models import Customer
from skontio.crm.services import set_tags
from skontio.mail import broadcasts
from skontio.mail.models import Broadcast, BroadcastRecipient
from skontio.mail.services import MailError


@pytest.fixture(autouse=True)
def mail_settings(settings):
    settings.MAILERS = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
    settings.DEFAULT_FROM_EMAIL = "rechnung@example.org"


def _draft(shop, customers, body="Hallo {name},\n\n- eins <b>\n- zwei", **extra):
    return broadcasts.save_draft(shop.company, subject="Info", body=body, customers=customers, user=shop.user, **extra)


def _queue(shop, customers, **extra):
    draft = _draft(shop, customers, **extra)
    broadcasts.queue(draft)
    return draft


def test_each_customer_gets_an_own_mail_with_their_name(shop):
    _queue(shop, [shop.org, shop.person])
    assert mail.outbox == []  # the web request only queues
    assert broadcasts.send_pending() == 2
    assert sorted(m.to for m in mail.outbox) == [["a@kunde.example"], ["erika@privat.example"]]
    first = next(m for m in mail.outbox if m.to == ["a@kunde.example"])
    assert first.body.startswith("Hallo Kunde GmbH,")
    assert "<li>eins &lt;b&gt;</li>" in first.alternatives[0][0]
    assert not first.cc and not first.bcc
    assert shop.org.activities.filter(text__contains="Rundnachricht").exists()
    assert broadcasts.send_pending() == 0


def test_shared_address_is_used_once_and_empty_selection_is_refused(shop):
    shop.person.email = "A@kunde.example"
    shop.person.save()
    assert _queue(shop, [shop.org, shop.person]).recipients.count() == 1
    with pytest.raises(MailError):
        _queue(shop, [])


def test_suppliers_archived_and_without_address_are_not_offered(shop):
    shop.org.role = Customer.Role.SUPPLIER
    shop.org.save()
    shop.person.email = ""
    shop.person.save()
    assert list(broadcasts.candidates(shop.company)) == []


def test_a_failing_mail_is_recorded_and_not_retried(shop, settings):
    _queue(shop, [shop.org])
    settings.MAILERS = {"default": {"BACKEND": "tests.test_mail.FailingBackend"}}
    broadcasts.send_pending()
    recipient = BroadcastRecipient.objects.get()
    assert recipient.status == BroadcastRecipient.Status.FAILED and "abgelehnt" in recipient.error
    assert broadcasts.send_pending() == 0


def test_a_draft_is_not_sent(shop):
    _draft(shop, [shop.org])
    assert broadcasts.send_pending() == 0 and mail.outbox == []


def test_html_file_and_attachment_arrive(shop):
    picture = b'<img src="data:image/png;base64,aGFsbG8=">'
    html = b"<html><head><style>p{}</style></head><body><p>Hi {name}</p>" + picture + b"</body></html>"
    draft = _queue(shop, [shop.org], body="", html=html, files=[("Info.pdf", b"%PDF-1.4 x")])
    assert draft.body == "Hi {name}"
    broadcasts.send_pending()
    sent = mail.outbox[0]
    assert sent.body == "Hi Kunde GmbH" and "Hi Kunde GmbH" in sent.alternatives[0][0]
    message = sent.message()
    assert [p.get_content_type() for p in message.walk()] == [
        "multipart/mixed",
        "multipart/alternative",
        "text/plain",
        "multipart/related",
        "text/html",
        "image/png",
        "application/pdf",
    ]
    assert "cid:bild1@skontio" in message.get_body(("html",)).get_content()


def test_forbidden_attachment_saves_nothing_and_discard_removes_the_draft(shop):
    with pytest.raises(MailError):
        _draft(shop, [shop.org], files=[("x.exe", b"MZ\x00\x00")])
    assert not Broadcast.objects.exists()
    draft = _draft(shop, [shop.org], files=[("a.pdf", b"%PDF-1.4 y")])
    broadcasts.discard(draft)
    assert not Broadcast.objects.exists() and not Blob.objects.exists()


def test_compose_check_send_and_history(shop, client):
    client.force_login(shop.user)
    upload = SimpleUploadedFile("Info.pdf", b"%PDF-1.4 z")
    data = {"subject": "Info", "body": "Hallo", "kunden": [shop.org.pk], "anhaenge": upload}
    response = client.post("/rundnachrichten/neu/", data)
    url = response["Location"]
    assert response.status_code == 302 and "Jetzt an 1 Kunden senden" in client.get(url).content.decode()
    assert client.get(url + "bearbeiten/").status_code == 200
    assert broadcasts.send_pending() == 0
    client.post(url, {"aktion": "senden"})
    assert broadcasts.send_pending() == 1
    assert "1 von 1 versendet" in client.get("/rundnachrichten/").content.decode()
    assert client.get(url + "bearbeiten/").status_code == 404
    attachment = Broadcast.objects.get().attachments.get()
    assert client.get(f"{url}datei/{attachment.pk}/").content == b"%PDF-1.4 z"


def test_tags_are_set_on_the_customer_and_pick_the_recipients(shop, client):
    client.force_login(shop.user)
    page = f"/kunden/{shop.org.pk}/"
    data = {"kind": "org", "name": "Kunde GmbH", "country": "DE", "language": "de", "email": "a@kunde.example"}
    assert client.post(page, {**data, "tags": "Webhosting, NAS"}).status_code == 302
    set_tags(shop.person, ["webhosting"])
    tag = shop.person.tags.get()
    assert tag.name == "Webhosting" and shop.org.tags.count() == 2
    set_tags(shop.person, [])
    message = {"subject": "Hosting", "body": "Hallo", "tags": [tag.pk]}
    assert client.post("/rundnachrichten/neu/", message).status_code == 302
    assert [r.email for r in BroadcastRecipient.objects.all()] == ["a@kunde.example"]


def test_preview_shows_the_html_that_is_sent_but_cannot_act(shop, client):
    client.force_login(shop.user)
    html = b'<html><body style="color:red"><h1>Hallo {name}</h1><script>alert(1)</script></body></html>'
    draft = _draft(shop, [shop.org], html=html)
    assert f"/rundnachrichten/{draft.pk}/vorschau/" in client.get(f"/rundnachrichten/{draft.pk}/").content.decode()
    response = client.get(f"/rundnachrichten/{draft.pk}/vorschau/")
    assert "<h1>Hallo Max Muster</h1>" in response.content.decode()
    policy = response["Content-Security-Policy"]
    assert "sandbox" in policy and "default-src 'none'" in policy and "script-src" not in policy
    assert "frame-ancestors 'self'" in policy and response["X-Frame-Options"] == "SAMEORIGIN"


def test_preview_of_a_text_message_uses_the_mail_layout_and_needs_a_login(shop, client):
    draft = _draft(shop, [shop.org])
    url = f"/rundnachrichten/{draft.pk}/vorschau/"
    assert client.get(url).status_code == 302
    client.force_login(shop.user)
    page = client.get(url).content.decode()
    assert "<p>Hallo Max Muster,</p>" in page and "&lt;b&gt;" in page
