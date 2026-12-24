from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from skontio.core.models import DOCUMENT_LANGUAGES
from skontio.tax.engine import TaxTreatment

PERCENT = [MinValueValidator(0), MaxValueValidator(100)]


class RecurringInvoice(models.Model):
    """Abo/Wartungsvertrag: creates an invoice draft per period. Never finalizes or sends by itself."""

    class Interval(models.IntegerChoices):
        MONTHLY = 1, "monatlich"
        QUARTERLY = 3, "vierteljährlich"
        HALF_YEARLY = 6, "halbjährlich"
        YEARLY = 12, "jährlich"

    company = models.ForeignKey("core.Company", on_delete=models.PROTECT, related_name="recurring_invoices")
    customer = models.ForeignKey("crm.Customer", on_delete=models.PROTECT, related_name="recurring_invoices")
    name = models.CharField("Bezeichnung", max_length=120)
    interval = models.PositiveSmallIntegerField("Rhythmus", choices=Interval.choices, default=Interval.MONTHLY)
    start_date = models.DateField("Erster Leistungszeitraum ab")
    end_date = models.DateField("Endet am", null=True, blank=True)
    in_advance = models.BooleanField("Im Voraus abrechnen", default=True)
    generated = models.PositiveIntegerField(default=0)  # number of periods created so far
    active = models.BooleanField("Aktiv", default=True)
    auto_send = models.BooleanField("Automatisch festschreiben und per E-Mail versenden", default=False)
    language = models.CharField(max_length=5, choices=DOCUMENT_LANGUAGES, default="de")
    template = models.ForeignKey(
        "documents.DocumentTemplate", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    # Dauerauftrag: learned from the first assigned payment; then payments from this IBAN are matched
    # automatically to the oldest open invoice of this series (banking.services.auto_match)
    payer_iban = models.CharField("IBAN des Zahlers", max_length=34, blank=True, default="")
    # the invoice this series was created from – often the first period, so it belongs to the series
    source = models.ForeignKey("documents.Document", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    document_discount_percent = models.DecimalField(
        "Gesamtrabatt %", max_digits=5, decimal_places=2, default=Decimal("0"), validators=PERCENT
    )
    intro_text = models.TextField("Einleitung", blank=True, default="")
    closing_text = models.TextField("Schlusstext", blank=True, default="")
    # set when an AI client created or changed the series: its drafts then need a human review
    ai_review_required = models.BooleanField(default=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "pk"]
        verbose_name = "Wiederkehrende Rechnung"
        verbose_name_plural = "Wiederkehrende Rechnungen"

    def __str__(self) -> str:
        return self.name


class RecurringLine(models.Model):
    recurring = models.ForeignKey(RecurringInvoice, on_delete=models.CASCADE, related_name="lines")
    position = models.PositiveIntegerField()
    item = models.ForeignKey("catalog.Item", null=True, blank=True, on_delete=models.PROTECT, related_name="+")
    text = models.CharField(max_length=300)
    description = models.TextField(blank=True, default="")
    quantity = models.DecimalField(max_digits=14, decimal_places=4)
    unit_code = models.CharField(max_length=8)
    unit_price = models.DecimalField(max_digits=14, decimal_places=4)
    tax_treatment = models.CharField(max_length=20, choices=[(t.value, t.name) for t in TaxTreatment])
    discount_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0"))
    labor_percent = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0"), validators=PERCENT)
    # set when the source line was entered as a gross price; then it wins over unit_price, as in documents
    gross_unit_price = models.DecimalField(max_digits=14, decimal_places=4, null=True, blank=True)
    group = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        ordering = ["recurring", "position"]

    def __str__(self) -> str:
        return self.text


class RecurringRun(models.Model):
    """One generated period – the unique constraint makes generation idempotent."""

    recurring = models.ForeignKey(RecurringInvoice, on_delete=models.PROTECT, related_name="runs")
    period_start = models.DateField()
    period_end = models.DateField()
    # CASCADE: a discarded draft takes its run along (finalized documents cannot be deleted at all)
    document = models.ForeignKey("documents.Document", on_delete=models.CASCADE, related_name="+")
    # set while the automatic delivery is outstanding (waiting or failed)
    send_failed_at = models.DateTimeField("Automatischer Versand fehlgeschlagen", null=True, blank=True)
    sending_since = models.DateTimeField(null=True, blank=True)  # claimed by the process that is mailing it
    failure_reported = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-period_start"]
        constraints = [
            models.UniqueConstraint(fields=["recurring", "period_start"], name="uniq_recurring_period"),
        ]

    def __str__(self) -> str:
        return f"{self.recurring} ab {self.period_start:%d.%m.%Y}"
