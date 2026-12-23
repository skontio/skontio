"""Projekte: track time and turn it into an invoice draft."""

from __future__ import annotations

from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from skontio.crm.models import Customer
from skontio.crm.services import CUSTOMER_ROLES
from skontio.documents.services import DocumentError
from skontio.projects import services
from skontio.projects.models import Project, TimeEntry
from skontio.web.support import company_view


class ProjectForm(forms.ModelForm):
    class Meta:
        model = Project
        fields = ["customer", "name", "hourly_rate", "tax_treatment", "rounding_minutes", "budget_hours", "closed"]
        labels = {"customer": "Kunde"}

    def __init__(self, *args, company, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["customer"].queryset = Customer.objects.filter(
            company=company, role__in=CUSTOMER_ROLES, archived_at__isnull=True
        )
        if self.instance.pk:  # billed time belongs to its customer
            self.fields["customer"].disabled = self.instance.entries.filter(document__isnull=False).exists()


@company_view
def project_list(request):
    projects = Project.objects.filter(company=request.company).select_related("customer")
    rows = []
    for project in projects.prefetch_related("entries"):
        open_minutes = 0
        for entry in project.entries.all():
            entry.project = project
            if entry.billable and entry.document_id is None and entry.started_at is None:
                open_minutes += services.billed_minutes(entry)
        rows.append((project, services.hours(open_minutes)))
    context = {"rows": rows, "running": services.running(request.company, request.user)}
    return render(request, "web/projects/list.html", context)


@company_view
def project_form(request, pk: int | None = None):
    project = get_object_or_404(Project, pk=pk, company=request.company) if pk else None
    instance = project or Project(company=request.company)
    form = ProjectForm(request.POST or None, instance=instance, company=request.company)
    if request.method == "POST" and form.is_valid():
        return redirect(f"/projekte/{form.save().pk}/")
    return render(request, "web/projects/form.html", {"form": form, "project": project})


@company_view
def project_detail(request, pk: int):
    project = get_object_or_404(Project.objects.select_related("customer"), pk=pk, company=request.company)
    if request.method == "POST":
        action = request.POST.get("aktion")
        try:
            if action == "start":
                services.start_timer(project, description=request.POST.get("description", ""), user=request.user)
            elif action == "stop":
                if entry := services.running(request.company, request.user):
                    services.stop_timer(entry)
            elif action == "eintragen":
                description = request.POST.get("description", "").strip()
                day = forms.DateField().clean(request.POST.get("day", ""))
                if not description:
                    raise services.ProjectError("Bitte eine Tätigkeit angeben")
                TimeEntry.objects.create(
                    project=project,
                    day=day,
                    minutes=services.parse_duration(request.POST.get("duration", "")),
                    description=description[:300],
                    billable=request.POST.get("billable") == "1",
                    created_by=request.user,
                )
            elif action == "abrechnen":
                ids = [int(v) for v in request.POST.getlist("eintrag") if v.isdigit()]
                draft = services.create_invoice(project, ids, user=request.user)
                return redirect(f"/dokumente/{draft.pk}/")
        except (services.ProjectError, DocumentError) as exc:
            messages.error(request, str(exc))
        except forms.ValidationError:
            messages.error(request, "Bitte ein gültiges Datum angeben")
        return redirect(f"/projekte/{pk}/")

    entries = list(project.entries.select_related("document"))
    total = open_minutes = 0
    rows = []
    for entry in entries:
        entry.project = project
        total += entry.minutes
        is_open = entry.billable and entry.document is None and entry.started_at is None
        billed = services.billed_minutes(entry) if entry.billable else 0
        open_minutes += billed if is_open else 0
        rows.append((entry, services.hours(billed), is_open, services.releasable(entry)))
    open_hours = services.hours(open_minutes)
    context = {
        "project": project,
        "rows": rows,
        "total_hours": services.hours(total),
        "open_hours": open_hours,
        "open_net": (open_hours * project.hourly_rate).quantize(project.hourly_rate),
        "running": services.running(request.company, request.user),
        "today": timezone.localdate(),
    }
    return render(request, "web/projects/detail.html", context)


@require_POST
@company_view
def entry_change(request, pk: int):
    entry = get_object_or_404(TimeEntry, pk=pk, project__company=request.company)
    action = request.POST.get("aktion")
    if action == "loeschen" and entry.document is None:
        entry.delete()
    elif action == "freigeben" and services.releasable(entry):
        entry.document = None
        entry.save(update_fields=["document"])
    else:
        messages.error(request, "Das geht bei diesem Eintrag nicht.")
    return redirect(f"/projekte/{entry.project_id}/")
