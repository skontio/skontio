"""Rundnachrichten: one mail per customer, queued by the web request and sent by the worker."""

from __future__ import annotations

import pytest
from django.core import mail

from skontio.crm.models import Customer
from skontio.mail import broadcasts
from skontio.mail.models import BroadcastRecipient
from skontio.mail.services import MailError


@pytest.fixture(autouse=True)
def mail_settings(settings):
    settings.MAILERS = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
    settings.DEFAULT_FROM_EMAIL = "rechnung@example.org"


def _queue(shop, customers, body="Hallo {name},\n\n- eins <b>\n- zwei"):
    return broadcasts.queue(shop.company, subject="Info", body=body, customers=customers, user=shop.user)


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


def test_page_asks_before_sending(shop, client):
    client.force_login(shop.user)
    data = {"subject": "Info", "body": "Hallo", "kunden": [shop.org.pk], "aktion": "pruefen"}
    response = client.post("/rundnachrichten/", data)
    assert "Jetzt an 1 Kunden senden" in response.content.decode()
    assert not BroadcastRecipient.objects.exists()
    response = client.post("/rundnachrichten/", {**data, "aktion": "senden"})
    assert response.status_code == 302 and BroadcastRecipient.objects.count() == 1
    assert client.get(response["Location"]).status_code == 200
