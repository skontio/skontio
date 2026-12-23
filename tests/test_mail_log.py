"""Every outgoing mail shows up in the log, without full addresses or contents."""

from __future__ import annotations

import logging
import smtplib

import pytest
from django.core.mail import EmailMessage

from skontio.mail import broadcasts, logged


@pytest.fixture(autouse=True)
def mail_settings(settings):
    settings.MAILERS = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
    settings.DEFAULT_FROM_EMAIL = "rechnung@example.org"


def test_addresses_are_shortened():
    assert logged.masked("Erika <erika@privat.example>, b@x.de") == "Erika <e***@privat.example>, b***@x.de"


def test_broadcast_leaves_one_line_per_mail_without_subject(shop, caplog):
    draft = broadcasts.save_draft(shop.company, subject="Geheim", body="Hallo {name}", customers=[shop.person])
    with caplog.at_level(logging.INFO, logger="skontio.mail"):
        broadcasts.queue(draft)
        broadcasts.send_pending()
    assert f"Rundnachricht {draft.pk} freigegeben: 1" in caplog.text
    assert f"art=Rundnachricht {draft.pk} an=e***@privat.example" in caplog.text
    assert "erika@" not in caplog.text and "Geheim" not in caplog.text


def test_failure_is_logged_without_the_address_and_passed_on(caplog, monkeypatch):
    def refuse(self, *args, **kwargs):
        raise smtplib.SMTPRecipientsRefused({"erika@privat.example": (550, b"no")})

    monkeypatch.setattr(EmailMessage, "send", refuse)
    with caplog.at_level(logging.INFO, logger="skontio.mail"), pytest.raises(smtplib.SMTPException):
        logged.send(EmailMessage("s", "b", to=["erika@privat.example"]), kind="Test")
    assert "Mail nicht verschickt: art=Test an=e***@privat.example" in caplog.text
    assert "erika@" not in caplog.text
