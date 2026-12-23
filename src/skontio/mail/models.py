from django.conf import settings
from django.db import models


class MailLog(models.Model):
    """Versandprotokoll: who sent which document version to whom, and whether it worked."""

    class Status(models.TextChoices):
        SENT = "sent", "Versendet"
        FAILED = "failed", "Fehlgeschlagen"

    document = models.ForeignKey("documents.Document", on_delete=models.PROTECT, related_name="mail_logs")
    to = models.JSONField()
    cc = models.JSONField(default=list)
    subject = models.CharField(max_length=300)
    message_id = models.CharField(max_length=300, blank=True, default="")
    status = models.CharField(max_length=10, choices=Status.choices)
    error = models.TextField(blank=True, default="")
    attachments = models.JSONField(default=list)  # [{"name": ..., "sha256": ...}]
    sent_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    sent_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-sent_at"]
        verbose_name = "Versandprotokoll"
        verbose_name_plural = "Versandprotokolle"

    def __str__(self) -> str:
        return f"{self.document} → {', '.join(self.to)} ({self.status})"


class Broadcast(models.Model):
    """Rundnachricht: one text, sent to every chosen customer as a separate mail by the worker."""

    company = models.ForeignKey("core.Company", on_delete=models.PROTECT, related_name="broadcasts")
    subject = models.CharField("Betreff", max_length=200)
    body = models.TextField("Text")
    # an uploaded HTML file replaces the generated layout; ``body`` is then the plain-text part
    html = models.TextField(blank=True, default="")
    queued_at = models.DateTimeField(null=True, blank=True)  # None: a draft, the worker leaves it alone
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        verbose_name = "Rundnachricht"
        verbose_name_plural = "Rundnachrichten"

    def __str__(self) -> str:
        return self.subject


class BroadcastAttachment(models.Model):
    broadcast = models.ForeignKey(Broadcast, on_delete=models.CASCADE, related_name="attachments")
    blob = models.ForeignKey("archive.Blob", on_delete=models.PROTECT, related_name="+")
    filename = models.CharField(max_length=200)

    class Meta:
        ordering = ["pk"]

    def __str__(self) -> str:
        return self.filename


class BroadcastRecipient(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "wartet"
        SENDING = "sending", "wird gesendet"
        SENT = "sent", "versendet"
        FAILED = "failed", "fehlgeschlagen"

    broadcast = models.ForeignKey(Broadcast, on_delete=models.CASCADE, related_name="recipients")
    customer = models.ForeignKey("crm.Customer", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    name = models.CharField(max_length=200)
    email = models.EmailField()
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name", "pk"]
        indexes = [models.Index(fields=["status"])]
        constraints = [models.UniqueConstraint(fields=["broadcast", "email"], name="uniq_broadcast_email")]

    def __str__(self) -> str:
        return f"{self.broadcast} → {self.email}"
