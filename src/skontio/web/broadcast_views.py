"""Rundnachricht: write a draft, check it, send it – and see what went out before."""

from __future__ import annotations

from collections import Counter

from django.contrib import messages
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.csp import CSP
from django.utils.http import content_disposition_header
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.csp import csp_override

from skontio.archive.services import load
from skontio.mail import broadcasts
from skontio.mail.models import Broadcast, BroadcastRecipient
from skontio.mail.services import MailError, smtp_configured
from skontio.web.support import company_view, db_id, full_access


@company_view
@full_access
def broadcast_list(request):
    history = Broadcast.objects.filter(company=request.company).annotate(
        total=Count("recipients", distinct=True),
        sent=Count("recipients", filter=Q(recipients__status=BroadcastRecipient.Status.SENT), distinct=True),
        failed=Count("recipients", filter=Q(recipients__status=BroadcastRecipient.Status.FAILED), distinct=True),
        files=Count("attachments", distinct=True),
    )[:200]
    return render(request, "web/broadcasts/list.html", {"history": history})


@company_view
@full_access
def broadcast_edit(request, pk: int | None = None):
    draft = None
    if pk is not None:
        draft = get_object_or_404(Broadcast, pk=pk, company=request.company, queued_at__isnull=True)
    customers = list(broadcasts.candidates(request.company).prefetch_related("tags"))
    everyone = request.POST.get("alle") == "1"
    if request.method == "POST":
        chosen = set(request.POST.getlist("kunden"))
        chosen_tags = set(request.POST.getlist("tags"))
        selected = [
            c for c in customers if everyone or str(c.pk) in chosen or chosen_tags & {str(t.pk) for t in c.tags.all()}
        ]
        upload = request.FILES.get("html_datei")
        try:
            saved = broadcasts.save_draft(
                request.company,
                draft=draft,
                subject=request.POST.get("subject", ""),
                body=request.POST.get("body", ""),
                customers=selected,
                user=request.user,
                # one byte over the limit is enough to refuse a huge file without reading it
                html=upload.read(broadcasts.MAX_HTML_BYTES + 1) if upload else None,
                remove_html=request.POST.get("html_entfernen") == "1",
                files=[(f.name, f.read()) for f in request.FILES.getlist("anhaenge")],
                remove=[i for v in request.POST.getlist("entfernen") if (i := db_id(v))],
            )
        except MailError as exc:
            messages.error(request, str(exc))
        else:
            return redirect(f"/rundnachrichten/{saved.pk}/")
        subject, body = request.POST.get("subject", ""), request.POST.get("body", "")
        chosen = {c.pk for c in selected}
    else:
        subject = draft.subject if draft else ""
        body = draft.body if draft else "Hallo {name},\n\n"
        chosen = set(draft.recipients.values_list("customer_id", flat=True)) if draft else set()
    context = {
        "draft": draft,
        "customers": customers,
        "tags": sorted(Counter(t for c in customers for t in c.tags.all()).items(), key=lambda i: i[0].name.lower()),
        "chosen": chosen,
        "everyone": everyone,
        "subject": subject,
        "body": body,
        "attachments": draft.attachments.all() if draft else [],
    }
    return render(request, "web/broadcasts/edit.html", context)


@company_view
@full_access
def broadcast_detail(request, pk: int):
    broadcast = get_object_or_404(Broadcast, pk=pk, company=request.company)
    if request.method == "POST" and not broadcast.queued_at:
        action = request.POST.get("aktion")
        try:
            if action == "test":
                address = request.user.email or request.company.email
                broadcasts.send_test(broadcast, email=address)
                messages.success(request, f"Testmail an {address} verschickt.")
            elif action == "senden":
                broadcasts.queue(broadcast)
                messages.success(request, "Die Nachricht wird jetzt verschickt. Den Stand siehst du hier.")
            elif action == "verwerfen":
                broadcasts.discard(broadcast)
                return redirect("/rundnachrichten/")
        except MailError as exc:
            messages.error(request, str(exc))
        return redirect(f"/rundnachrichten/{pk}/")
    context = {
        "broadcast": broadcast,
        "recipients": broadcast.recipients.all(),
        "attachments": broadcast.attachments.select_related("blob"),
        "smtp": smtp_configured(),
    }
    return render(request, "web/broadcasts/detail.html", context)


# The mail is foreign HTML: no scripts, no forms, no access to Skontio – only styles and pictures.
PREVIEW_CSP = {
    "default-src": [CSP.NONE],
    "style-src": [CSP.UNSAFE_INLINE],
    "img-src": ["data:", "https:"],
    "sandbox": True,  # no allow-… token; an empty list would drop the directive
    "frame-ancestors": [CSP.SELF],
}


@csp_override(PREVIEW_CSP)
@xframe_options_sameorigin
@company_view
@full_access
def broadcast_preview(request, pk: int):
    broadcast = get_object_or_404(Broadcast, pk=pk, company=request.company)
    response = HttpResponse(broadcasts.preview_html(broadcast))
    response["Referrer-Policy"] = "no-referrer"  # pictures loaded from elsewhere learn nothing about Skontio
    return response


@company_view
@full_access
def broadcast_file(request, pk: int, file_pk: int):
    broadcast = get_object_or_404(Broadcast, pk=pk, company=request.company)
    attachment = get_object_or_404(broadcast.attachments.select_related("blob"), pk=file_pk)
    response = HttpResponse(load(attachment.blob), content_type=attachment.blob.mime)
    response["Content-Disposition"] = content_disposition_header(True, attachment.filename)
    return response
