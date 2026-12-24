"""Rundnachrichten: the same message to many customers – one mail each, so nobody sees the others.

The web request only stores the recipients; the worker sends them, so a slow SMTP server never
blocks the page. Each recipient is claimed before sending and never retried on its own: after a
crash a mail stays "wird gesendet" rather than arriving twice.
"""

from __future__ import annotations

import base64
import binascii
import html as htmllib
import re
import smtplib

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape, strip_tags

from skontio.archive.services import load, release, store
from skontio.attachments.services import AttachmentError, detect_mime
from skontio.crm.activities import log_activity
from skontio.crm.models import Activity, Customer
from skontio.crm.services import CUSTOMER_ROLES
from skontio.documents.layouts import default_template
from skontio.mail import logged
from skontio.mail.models import Broadcast, BroadcastAttachment, BroadcastRecipient
from skontio.mail.services import MAX_MAIL_BYTES, MailError, smtp_configured

BATCH = 10  # per worker tick (30 s): gentle enough for ordinary SMTP limits
PLACEHOLDER = "{name}"
MAX_HTML_BYTES = 2 * 1024 * 1024
PREVIEW_NAME = "Max Muster"  # stands in for {name} in the preview and the test mail
DATA_IMAGE = re.compile(r"data:image/(png|jpeg|gif|webp);base64,([A-Za-z0-9+/=\s]+)")


class _Mail(EmailMultiAlternatives):
    """Inline pictures belong to the HTML part (multipart/related), or clients list them as attachments."""

    inline: list = []

    def message(self, *args, **kwargs):
        message = super().message(*args, **kwargs)
        part = message.get_body(preferencelist=("html",))
        for cid, data, subtype in self.inline:
            part.add_related(data, "image", subtype, cid=f"<{cid}>", disposition="inline")
        return message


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


def _embed(html: str) -> tuple[str, list]:
    """Turn ``data:`` pictures into inline parts – Gmail and Outlook do not show them otherwise."""
    images = []

    def replace(match):
        try:
            data = base64.b64decode(match[2])
        except binascii.Error:
            return match[0]
        cid = f"bild{len(images) + 1}@skontio"
        images.append((cid, data, match[1]))
        return f"cid:{cid}"

    return DATA_IMAGE.sub(replace, html), images


def text_from_html(html: str) -> str:
    """The plain-text part for an uploaded HTML file."""
    text = re.sub(r"(?is)<(head|style|script)\b.*?</\1\s*>", "", html)
    text = re.sub(r"(?i)<li\b[^>]*>", "- ", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", text)
    text = htmllib.unescape(strip_tags(text))
    lines = [line.strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _own_layout(company, text: str) -> str:
    template = default_template(company)
    logo = ""
    if template and template.logo:
        data = base64.b64encode(load(template.logo)).decode("ascii")
        logo = (
            f'<p style="text-align:center"><img src="data:{template.logo.mime};base64,{data}" '
            f'alt="{escape(company.name)}" style="max-width:200px;max-height:80px"></p>'
        )
    return (
        '<!DOCTYPE html><html><body style="font-family:Arial,sans-serif;font-size:15px;line-height:1.5">'
        f'<div style="max-width:600px;margin:0 auto">{logo}{_paragraphs(text)}</div></body></html>'
    )


def _html(broadcast: Broadcast, name: str) -> str:
    """The HTML part with pictures still as ``data:`` – shared by the mail and the preview."""
    if broadcast.html:
        return broadcast.html.replace(PLACEHOLDER, str(escape(name)))
    return _own_layout(broadcast.company, broadcast.body.replace(PLACEHOLDER, name))


def preview_html(broadcast: Broadcast) -> str:
    return _html(broadcast, PREVIEW_NAME)


def build_message(broadcast: Broadcast, *, name: str, email: str, files=None, test=False) -> EmailMultiAlternatives:
    company = broadcast.company
    text = broadcast.body.replace(PLACEHOLDER, name)
    html, images = _embed(_html(broadcast, name))
    message = _Mail(
        subject=f"[Test] {broadcast.subject}" if test else broadcast.subject,
        body=text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[email],
        reply_to=[company.email] if company.email else None,
    )
    message.inline = images
    message.attach_alternative(html, "text/html")
    for filename, content, mime in _files(broadcast) if files is None else files:
        message.attach(filename, content, mime)
    return message


def _files(broadcast: Broadcast) -> list[tuple[str, bytes, str]]:
    return [(a.filename, load(a.blob), a.blob.mime) for a in broadcast.attachments.select_related("blob")]


def _require_smtp() -> None:
    if not smtp_configured():
        raise MailError("Kein SMTP-Server eingerichtet (SKONTIO_SMTP_HOST, siehe docs/betrieb.md)")


def _read_html(data: bytes) -> str:
    if len(data) > MAX_HTML_BYTES:
        raise MailError("Die HTML-Datei ist größer als 2 MB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise MailError("Die HTML-Datei muss in UTF-8 gespeichert sein") from exc
    if "<" not in text or "\x00" in text:
        raise MailError("Das ist keine HTML-Datei")
    return text


@transaction.atomic
def save_draft(
    company,
    *,
    draft: Broadcast | None = None,
    subject: str,
    body: str,
    customers,
    user=None,
    html: bytes | None = None,
    remove_html: bool = False,
    files=(),
    remove=(),
) -> Broadcast:
    """Create or change a draft. ``files`` are (name, content) pairs, ``remove`` attachment ids."""
    if draft is not None and draft.pk:
        draft = Broadcast.objects.select_for_update().filter(pk=draft.pk).first()  # not what an old tab loaded
        if draft is None:
            raise MailError("Diese Nachricht gibt es nicht mehr")
    if draft is not None and (draft.company_id != company.pk or draft.queued_at):
        raise MailError("Diese Nachricht lässt sich nicht mehr ändern")
    draft = draft or Broadcast(company=company, created_by=user)
    subject, body = subject.strip(), body.replace("\r\n", "\n").strip()
    new_html = _read_html(html) if html is not None else ("" if remove_html else draft.html)
    if new_html and (html is not None or not body):
        body = body or text_from_html(new_html)
    if not subject or not body:
        raise MailError("Betreff und Text (oder eine HTML-Datei) sind nötig")
    if "\n" in subject or "\r" in subject:
        raise MailError("Der Betreff darf keine Zeilenumbrüche enthalten")
    recipients = {}
    for customer in customers:
        if customer.company_id != company.pk or not customer.email:
            continue
        # a shared address gets the message once
        recipients.setdefault(customer.email.lower(), customer)
    if not recipients:
        raise MailError("Bitte mindestens einen Kunden mit E-Mail-Adresse auswählen")

    draft.subject, draft.body, draft.html = subject, body, new_html
    draft.save()
    draft.recipients.all().delete()
    BroadcastRecipient.objects.bulk_create(
        BroadcastRecipient(broadcast=draft, customer=c, name=c.name, email=c.email) for c in recipients.values()
    )
    for attachment in draft.attachments.filter(pk__in=list(remove)).select_related("blob"):
        _remove(attachment)
    for filename, data in files:
        filename = filename.replace("\\", "/").rsplit("/", 1)[-1].replace("\r", "").replace("\n", "")[-200:]
        if not data:
            raise MailError(f"{filename}: die Datei ist leer")
        try:
            mime = detect_mime(data, filename)
        except AttachmentError as exc:
            raise MailError(f"{filename}: {exc}") from exc
        BroadcastAttachment.objects.create(broadcast=draft, filename=filename, blob=store(data, mime=mime))
    if sum(a.blob.size for a in draft.attachments.select_related("blob")) > MAX_MAIL_BYTES:
        raise MailError("Die Anhänge sind zusammen größer als 20 MB – das nehmen viele Mailserver nicht an.")
    return draft


def _remove(attachment: BroadcastAttachment) -> None:
    blob = attachment.blob
    attachment.delete()
    release(blob)  # keeps files that something else still uses


@transaction.atomic
def discard(draft: Broadcast) -> None:
    draft = Broadcast.objects.select_for_update().get(pk=draft.pk)
    if draft.queued_at:
        raise MailError("Versendete Nachrichten bleiben erhalten")
    for attachment in draft.attachments.select_related("blob"):
        _remove(attachment)
    draft.delete()


def send_test(draft: Broadcast, *, email: str) -> None:
    _require_smtp()
    if not email:
        raise MailError("Für die Testmail fehlt eine E-Mail-Adresse (in deinem Konto oder der Firma).")
    try:
        logged.send(build_message(draft, name=PREVIEW_NAME, email=email, test=True), kind=f"Testmail {draft.pk}")
    except (OSError, smtplib.SMTPException) as exc:
        raise MailError(f"Testmail fehlgeschlagen: {exc}") from exc


def queue(draft: Broadcast) -> None:
    """Release a draft to the worker – only once, even if the button is pressed twice."""
    _require_smtp()
    if Broadcast.objects.filter(pk=draft.pk, queued_at__isnull=True).update(queued_at=timezone.now()):
        logged.log.info("Rundnachricht %s freigegeben: %s Empfänger", draft.pk, draft.recipients.count())


def send_pending(limit: int = BATCH) -> int:
    """Send up to ``limit`` waiting mails; returns how many were handled. Called by the worker."""
    if not smtp_configured():
        return 0
    waiting = BroadcastRecipient.objects.filter(
        status=BroadcastRecipient.Status.PENDING, broadcast__queued_at__isnull=False
    )
    handled = 0
    for pk in list(waiting.order_by("pk").values_list("pk", flat=True)[:limit]):
        # the conditional update is the claim: a second worker gets 0 rows
        if not waiting.filter(pk=pk).update(status=BroadcastRecipient.Status.SENDING):
            continue
        recipient = BroadcastRecipient.objects.select_related("broadcast__company", "customer").get(pk=pk)
        broadcast = recipient.broadcast
        try:
            logged.send(
                build_message(broadcast, name=recipient.name, email=recipient.email),
                kind=f"Rundnachricht {broadcast.pk}",
            )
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
