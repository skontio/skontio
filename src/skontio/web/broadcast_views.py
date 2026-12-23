"""Rundnachricht: write once, pick customers, check, send."""

from __future__ import annotations

from django.contrib import messages
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render

from skontio.mail import broadcasts
from skontio.mail.models import Broadcast, BroadcastRecipient
from skontio.mail.services import MailError, smtp_configured
from skontio.web.support import company_view, full_access


@company_view
@full_access
def broadcast_new(request):
    customers = list(broadcasts.candidates(request.company).prefetch_related("tags"))
    subject, body = request.POST.get("subject", ""), request.POST.get("body", "")
    chosen = set(request.POST.getlist("kunden"))
    everyone = request.POST.get("alle") == "1"
    selected = customers if everyone else [c for c in customers if str(c.pk) in chosen]
    action = request.POST.get("aktion")
    confirm = False
    if request.method == "POST":
        try:
            if action == "test":
                address = request.user.email or request.company.email
                broadcasts.send_test(request.company, subject=subject, body=body, email=address)
                messages.success(request, f"Testmail an {address} verschickt.")
            elif action == "senden":
                broadcast = broadcasts.queue(
                    request.company, subject=subject, body=body, customers=selected, user=request.user
                )
                messages.success(request, "Die Nachricht wird jetzt verschickt. Den Stand siehst du hier.")
                return redirect(f"/rundnachrichten/{broadcast.pk}/")
            elif not selected:
                messages.error(request, "Bitte mindestens einen Kunden auswählen.")
            elif not subject.strip() or not body.strip():
                messages.error(request, "Betreff und Text sind nötig.")
            else:
                confirm = True
        except MailError as exc:
            messages.error(request, str(exc))
    context = {
        "customers": customers,
        "selected": selected,
        "chosen": {c.pk for c in selected},
        "everyone": everyone,
        "subject": subject,
        "body": body or "Hallo {name},\n\n",
        "confirm": confirm,
        "smtp": smtp_configured(),
        "history": Broadcast.objects.filter(company=request.company).annotate(
            total=Count("recipients"),
            sent=Count("recipients", filter=Q(recipients__status=BroadcastRecipient.Status.SENT)),
            failed=Count("recipients", filter=Q(recipients__status=BroadcastRecipient.Status.FAILED)),
        )[:50],
    }
    return render(request, "web/broadcasts/new.html", context)


@company_view
@full_access
def broadcast_detail(request, pk: int):
    broadcast = get_object_or_404(Broadcast, pk=pk, company=request.company)
    context = {"broadcast": broadcast, "recipients": broadcast.recipients.all()}
    return render(request, "web/broadcasts/detail.html", context)
