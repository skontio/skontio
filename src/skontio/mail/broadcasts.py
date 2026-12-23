"""Rundnachrichten: the same message to many customers – one mail each, so nobody sees the others.

The web request only stores the recipients; the worker sends them, so a slow SMTP server never
blocks the page. Each recipient is claimed before sending and never retried on its own: after a
crash a mail stays "wird gesendet" rather than arriving twice.
"""

from __future__ import annotations

import smtplib
from email.mime.image import MIMEImage

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape

from skontio.archive.services import load
from skontio.crm.activities import log_activity
from skontio.crm.models import Activity, Customer
from skontio.crm.services import CUSTOMER_ROLES
from skontio.documents.layouts import default_template
from skontio.mail.models import Broadcast, BroadcastRecipient
from skontio.mail.services import MailError, smtp_configured

BATCH = 10  # per worker tick (30 s): gentle enough for ordinary SMTP limits
PLACEHOLDER = "{name}"
LOGO_CID = "logo"


def candidates(company):
    """Active customers with an e-mail address – suppliers only if they are customers too."""
    return (
        Customer.objects.filter(company=company, role__in=CUSTOMER_ROLES, archived_at__isnull=True)
        .exclude(email="")
        .order_by("name", "pk")
    )


def _paragraphs(text: str) -> str:
    """Plain text to HTML: blank lines separate blocks, blocks of "- " lines become lists."""
    blocks = []
    for block in text.replace("\r\n", "\n").split("\n\n"):
        lines = [line for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        if all(line.startswith("- ") for line in lines):
            items = "".join(f"<li>{escape(line[2:])}</li>" for line in lines)
            blocks.append(f"<ul>{items}</ul>")
        else:
            blocks.append(f"<p>{'<br>'.join(escape(line) for line in lines)}</p>")
    return "\n".join(blocks)


def build_message(company, *, subject: str, body: str, name: str, email: str) -> EmailMultiAlternatives:
    text = body.replace(PLACEHOLDER, name)
    message = EmailMultiAlternatives(
        subject=subject,
        body=text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[email],
        reply_to=[company.email] if company.email else None,
    )
    template = default_template(company)
    logo = ""
    if template and template.logo:
        image = MIMEImage(load(template.logo), _subtype=template.logo.mime.split("/")[1])
        image.add_header("Content-ID", f"<{LOGO_CID}>")
        image.add_header("Content-Disposition", "inline")
        message.attach(image)
        logo = (
            f'<p style="text-align:center"><img src="cid:{LOGO_CID}" alt="{escape(company.name)}" '
            'style="max-width:200px;max-height:80px"></p>'
        )
        message.mixed_subtype = "related"
    message.attach_alternative(
        '<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;font-size:15px;line-height:1.5">'
        f'<div style="max-width:600px;margin:0 auto">{logo}{_paragraphs(text)}</div></body></html>',
        "text/html",
    )
    return message


def _check(subject: str, body: str) -> tuple[str, str]:
    subject, body = subject.strip(), body.strip()
    if not subject or not body:
        raise MailError("Betreff und Text sind nötig")
    if "\n" in subject or "\r" in subject:
        raise MailError("Der Betreff darf keine Zeilenumbrüche enthalten")
    if not smtp_configured():
        raise MailError("Kein SMTP-Server eingerichtet (SKONTIO_SMTP_HOST, siehe docs/betrieb.md)")
    return subject, body


def send_test(company, *, subject: str, body: str, email: str) -> None:
    subject, body = _check(subject, body)
    if not email:
        raise MailError("Für die Testmail fehlt eine E-Mail-Adresse (in deinem Konto oder der Firma).")
    try:
        build_message(company, subject=f"[Test] {subject}", body=body, name="Max Muster", email=email).send()
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(f"Testmail fehlgeschlagen: {exc}") from exc


@transaction.atomic
def queue(company, *, subject: str, body: str, customers, user=None) -> Broadcast:
    subject, body = _check(subject, body)
    recipients = {}
    for customer in customers:
        if customer.company_id != company.pk or not customer.email:
            continue
        # a shared address gets the message once
        recipients.setdefault(customer.email.lower(), customer)
    if not recipients:
        raise MailError("Bitte mindestens einen Kunden mit E-Mail-Adresse auswählen")
    broadcast = Broadcast.objects.create(company=company, subject=subject, body=body, created_by=user)
    BroadcastRecipient.objects.bulk_create(
        BroadcastRecipient(broadcast=broadcast, customer=c, name=c.name, email=c.email) for c in recipients.values()
    )
    return broadcast


def send_pending(limit: int = BATCH) -> int:
    """Send up to ``limit`` waiting mails; returns how many were handled. Called by the worker."""
    if not smtp_configured():
        return 0
    waiting = BroadcastRecipient.objects.filter(status=BroadcastRecipient.Status.PENDING)
    handled = 0
    for pk in list(waiting.order_by("pk").values_list("pk", flat=True)[:limit]):
        # the conditional update is the claim: a second worker gets 0 rows
        if not waiting.filter(pk=pk).update(status=BroadcastRecipient.Status.SENDING):
            continue
        recipient = BroadcastRecipient.objects.select_related("broadcast__company", "customer").get(pk=pk)
        broadcast = recipient.broadcast
        try:
            build_message(
                broadcast.company,
                subject=broadcast.subject,
                body=broadcast.body,
                name=recipient.name,
                email=recipient.email,
            ).send()
        except Exception as exc:  # noqa: BLE001 – one bad address must not stop the others
            recipient.status, recipient.error = BroadcastRecipient.Status.FAILED, f"{type(exc).__name__}: {exc}"[:2000]
        else:
            recipient.status, recipient.sent_at = BroadcastRecipient.Status.SENT, timezone.now()
        recipient.save(update_fields=["status", "error", "sent_at"])
        if recipient.status == BroadcastRecipient.Status.SENT and recipient.customer is not None:
            log_activity(
                recipient.customer,
                kind=Activity.Kind.EMAIL,
                text=f"Rundnachricht »{broadcast.subject}« an {recipient.email} gesendet",
                user=broadcast.created_by,
            )
        handled += 1
    return handled
