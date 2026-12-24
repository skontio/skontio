"""Zeiten: book time per customer and turn the open entries into an invoice draft."""

from __future__ import annotations

import re

from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from skontio.crm.models import Customer
from skontio.crm.services import CUSTOMER_ROLES
from skontio.documents.services import DocumentError
from skontio.timetracking import services
from skontio.timetracking.models import Task, TimeEntry, TimeSettings
from skontio.web.support import company_view

ID = re.compile(r"[0-9]{1,12}")


class SettingsForm(forms.ModelForm):
    class Meta:
        model = TimeSettings
        fields = ["hourly_rate", "rounding_minutes"]


def _customers(company):
    return Customer.objects.filter(company=company, role__in=CUSTOMER_ROLES, archived_at__isnull=True)


def _add(request, customer) -> None:
    try:
        started_at = forms.DateTimeField().clean(request.POST.get("started_at", ""))
        services.add_entry(
            request.company,
            customer,
            started_at=started_at,
            duration=request.POST.get("duration", ""),
            description=request.POST.get("description", ""),
            tags=request.POST.get("tags", ""),
            task_ids=_ids(request, "aufgabe"),
            user=request.user,
        )
        messages.success(request, f"Zeit für {customer.name} gebucht.")
    except services.TimeError as exc:
        messages.error(request, str(exc))
    except forms.ValidationError:
        messages.error(request, "Bitte Datum und Uhrzeit angeben")


def _add_task(request, customer) -> None:
    try:
        services.add_task(request.company, customer, request.POST.get("title", ""), user=request.user)
    except services.TimeError as exc:
        messages.error(request, str(exc))


def _ids(request, name: str) -> list[int]:
    return [int(v) for v in request.POST.getlist(name) if ID.fullmatch(v)]


def _form_context(company) -> dict:
    return {"now": services.now_minute(), "used_tags": services.used_tags(company)}


@company_view
def time_overview(request):
    company = request.company
    current = TimeSettings.objects.filter(company=company).first()
    settings_form = SettingsForm(instance=current or TimeSettings(company=company))
    if request.method == "POST" and request.POST.get("aktion") == "einstellungen":
        settings_form = SettingsForm(request.POST, instance=current or TimeSettings(company=company))
        if settings_form.is_valid():
            settings_form.save()
            messages.success(request, "Stundensatz gespeichert.")
            return redirect("/zeiten/")
    elif request.method == "POST":
        value = request.POST.get("customer", "")
        customer = _customers(company).filter(pk=value).first() if ID.fullmatch(value) else None
        if customer is None:
            messages.error(request, "Bitte einen Kunden wählen")
        elif request.POST.get("aktion") == "aufgabe":
            _add_task(request, customer)
        else:
            _add(request, customer)
        return redirect("/zeiten/")

    step = current.rounding_minutes if current else TimeSettings.Rounding.QUARTER
    totals: dict = {}
    for entry in services.open_entries(company).select_related("customer"):
        totals[entry.customer] = totals.get(entry.customer, 0) + services.billed_minutes(entry.minutes, step)
    rows = [
        (customer, services.hours(minutes), services.hours(minutes) * current.hourly_rate if current else None)
        for customer, minutes in sorted(totals.items(), key=lambda i: -i[1])
    ]
    task_counts: dict = {}
    for task in services.open_tasks(company).select_related("customer"):
        task_counts[task.customer] = task_counts.get(task.customer, 0) + 1
    context = {"rows": rows, "task_counts": sorted(task_counts.items(), key=lambda i: i[0].name),
               "customers": _customers(company), "settings_form": settings_form,
               "rate": current, **_form_context(company)}  # fmt: skip
    return render(request, "web/times/overview.html", context)


@company_view
def time_customer(request, pk: int):
    customer = get_object_or_404(Customer, pk=pk, company=request.company)
    if request.method == "POST":
        if request.POST.get("aktion") == "abrechnen":
            ids = _ids(request, "eintrag")
            try:
                draft = services.create_invoice(request.company, customer, ids, user=request.user)
                return redirect(f"/dokumente/{draft.pk}/")
            except (services.TimeError, DocumentError) as exc:
                messages.error(request, str(exc))
        elif request.POST.get("aktion") == "aufgabe":
            _add_task(request, customer)
        else:
            _add(request, customer)
        return redirect(f"/zeiten/kunde/{pk}/")

    current = TimeSettings.objects.filter(company=request.company).first()
    step = current.rounding_minutes if current else TimeSettings.Rounding.QUARTER
    tag = request.GET.get("tag", "")
    entries = list(TimeEntry.objects.filter(company=request.company, customer=customer)
                   .select_related("document").prefetch_related("tasks"))  # fmt: skip
    if tag:
        entries = [e for e in entries if tag in e.tags]
    rows, open_minutes = [], 0
    for entry in entries:
        billed = services.billed_minutes(entry.minutes, step)
        open_minutes += billed if entry.document is None else 0
        rows.append((entry, services.hours(billed), services.releasable(entry)))
    open_hours = services.hours(open_minutes)
    tasks = services.open_tasks(request.company).filter(customer=customer)
    context = {"customer": customer, "tasks": tasks, "rows": rows, "tag": tag, "open_hours": open_hours,
               "open_net": open_hours * current.hourly_rate if current else None,
               "rate": current, **_form_context(request.company)}  # fmt: skip
    return render(request, "web/times/customer.html", context)


@require_POST
@company_view
def time_entry_change(request, pk: int):
    entry = get_object_or_404(TimeEntry, pk=pk, company=request.company)
    action = request.POST.get("aktion")
    if action == "loeschen" and entry.document is None:
        entry.delete()
    elif action == "freigeben" and services.releasable(entry):
        services.release(entry)
    else:
        messages.error(request, "Das geht bei diesem Eintrag nicht.")
    return redirect(f"/zeiten/kunde/{entry.customer_id}/")


@require_POST
@company_view
def task_delete(request, pk: int):
    """Only open tasks: a done one belongs to the record of its time entry."""
    task = get_object_or_404(Task, pk=pk, company=request.company, entry__isnull=True)
    task.delete()
    return redirect(f"/zeiten/kunde/{task.customer_id}/")
