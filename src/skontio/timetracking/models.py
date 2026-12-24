from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models


class TimeSettings(models.Model):
    """One hourly rate for all customers, set on the time tracking page."""

    class Rounding(models.IntegerChoices):
        NONE = 1, "minutengenau"
        SIX = 6, "auf 6 Minuten"
        QUARTER = 15, "auf 15 Minuten"
        HALF = 30, "auf 30 Minuten"
        HOUR = 60, "auf volle Stunden"

    company = models.OneToOneField("core.Company", on_delete=models.PROTECT, related_name="time_settings")
    hourly_rate = models.DecimalField(
        "Stundensatz netto (€)", max_digits=10, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    rounding_minutes = models.PositiveSmallIntegerField(
        "Jeden Eintrag aufrunden", choices=Rounding.choices, default=Rounding.QUARTER
    )

    def __str__(self) -> str:
        return f"{self.hourly_rate} €/h"


class TimeEntry(models.Model):
    company = models.ForeignKey("core.Company", on_delete=models.PROTECT, related_name="time_entries")
    customer = models.ForeignKey("crm.Customer", on_delete=models.PROTECT, related_name="time_entries")
    started_at = models.DateTimeField("Zeitpunkt")
    minutes = models.PositiveIntegerField("Minuten")
    description = models.CharField("Was wurde getan", max_length=300)
    tags = models.JSONField(default=list, blank=True)
    # deleting a draft frees its entries again
    document = models.ForeignKey(
        "documents.Document", null=True, blank=True, on_delete=models.SET_NULL, related_name="time_entries"
    )
    # the position that charges this entry: removing it frees the entry
    line = models.ForeignKey(
        "documents.DocumentLine", null=True, blank=True, on_delete=models.SET_NULL, related_name="time_entries"
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-started_at", "-pk"]
        verbose_name = "Zeiteintrag"
        verbose_name_plural = "Zeiteinträge"

    def __str__(self) -> str:
        return f"{self.started_at:%d.%m.%Y %H:%M} {self.description}"


class Task(models.Model):
    """Something to do for a customer. Open until a time entry says it was done."""

    company = models.ForeignKey("core.Company", on_delete=models.PROTECT, related_name="tasks")
    customer = models.ForeignKey("crm.Customer", on_delete=models.PROTECT, related_name="tasks")
    title = models.CharField("Aufgabe", max_length=200)
    # deleting the time entry reopens its tasks
    entry = models.ForeignKey(TimeEntry, null=True, blank=True, on_delete=models.SET_NULL, related_name="tasks")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "pk"]
        verbose_name = "Aufgabe"
        verbose_name_plural = "Aufgaben"

    def __str__(self) -> str:
        return self.title
