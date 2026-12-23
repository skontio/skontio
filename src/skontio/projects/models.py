from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from skontio.tax.engine import TaxTreatment


class Project(models.Model):
    class Rounding(models.IntegerChoices):
        NONE = 1, "minutengenau"
        SIX = 6, "auf 6 Minuten"
        QUARTER = 15, "auf 15 Minuten"
        HALF = 30, "auf 30 Minuten"
        HOUR = 60, "auf volle Stunden"

    company = models.ForeignKey("core.Company", on_delete=models.PROTECT, related_name="projects")
    customer = models.ForeignKey("crm.Customer", on_delete=models.PROTECT, related_name="projects")
    name = models.CharField("Bezeichnung", max_length=120)
    hourly_rate = models.DecimalField(
        "Stundensatz netto (€)", max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    tax_treatment = models.CharField(
        "Steuer", max_length=20, choices=[(t.value, t.name) for t in TaxTreatment], default=TaxTreatment.STANDARD
    )
    rounding_minutes = models.PositiveSmallIntegerField(
        "Jeden Eintrag aufrunden", choices=Rounding.choices, default=Rounding.QUARTER
    )
    budget_hours = models.DecimalField("Budget (Stunden)", max_digits=8, decimal_places=2, null=True, blank=True)
    closed = models.BooleanField("Abgeschlossen", default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["closed", "name", "pk"]
        verbose_name = "Projekt"
        verbose_name_plural = "Projekte"

    def __str__(self) -> str:
        return self.name


class TimeEntry(models.Model):
    """Worked time. A running timer has ``started_at`` set and no minutes yet."""

    project = models.ForeignKey(Project, on_delete=models.PROTECT, related_name="entries")
    day = models.DateField("Datum")
    minutes = models.PositiveIntegerField("Minuten", default=0)
    description = models.CharField("Tätigkeit", max_length=300)
    billable = models.BooleanField("Abrechenbar", default=True)
    started_at = models.DateTimeField(null=True, blank=True)
    # deleting a draft frees its entries again
    document = models.ForeignKey(
        "documents.Document", null=True, blank=True, on_delete=models.SET_NULL, related_name="time_entries"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)

    class Meta:
        ordering = ["-day", "-pk"]
        verbose_name = "Zeiteintrag"
        verbose_name_plural = "Zeiteinträge"

    def __str__(self) -> str:
        return f"{self.day:%d.%m.%Y} {self.description}"
