"""Werkzeuge für den Alltag mit KI: Entwürfe überblicken und verwerfen, offene Bankumsätze sehen.

Bewusst nicht dabei: festschreiben, versenden, Zahlungen buchen, Firmendaten ändern – das bleibt bei Menschen.
"""

from __future__ import annotations

import re
from typing import Annotated

from pydantic import Field

from skontio.accounts.roles import drafts_only
from skontio.audit.services import record
from skontio.banking.models import BankTransaction
from skontio.banking.services import suggestions
from skontio.documents.models import Document
from skontio.tools.inputs import Input, Limit
from skontio.tools.registry import Out, ToolError, tool
from skontio.tools.views import customer_view, number, untrusted

AI_ORIGINS = {Document.Origin.MCP, Document.Origin.ASSISTANT}


class DraftListInput(Input):
    limit: Limit = 20


@tool(name="draft_list", title="Entwürfe auflisten", scope="drafts:read", input_model=DraftListInput)
def draft_list(ctx, args: DraftListInput) -> Out:
    """Offene Entwürfe (Angebote, Rechnungen …), neueste zuerst, mit Kunde, Datum und ob eine Prüfung aussteht.
    Einzelheiten liefert draft_validate bzw. document_preview_link."""
    drafts = Document.objects.filter(company=ctx.company, status=Document.Status.DRAFT).select_related("customer")
    return Out({
        "drafts": [
            {
                "document_id": d.pk, "type": d.doc_type, "customer": customer_view(d.customer, ctx),
                "issue_date": d.issue_date.isoformat() if d.issue_date else None, "origin": d.origin,
                "needs_human_review": bool(d.ai_review_required and not d.ai_reviewed_at), "lines": d.lines.count(),
            }
            for d in drafts.order_by("-pk")[: args.limit]
        ]
    })  # fmt: skip


class DiscardInput(Input):
    document_id: Annotated[int, Field(gt=0)]


@tool(
    name="draft_discard",
    title="KI-Entwurf verwerfen",
    scope="drafts:write",
    input_model=DiscardInput,
    read_only=False,
    idempotent=False,
)
def draft_discard(ctx, args: DiscardInput) -> Out:
    """Löscht einen Entwurf, den ein KI-Client angelegt hat und den noch kein Mensch geprüft hat. Entwürfe aus der
    Oberfläche und festgeschriebene Dokumente bleiben unberührt."""
    doc = Document.objects.filter(company=ctx.company, pk=args.document_id).first()
    if doc is None or doc.status != Document.Status.DRAFT:
        raise ToolError("Nur Entwürfe lassen sich verwerfen")
    if doc.origin not in AI_ORIGINS or doc.ai_reviewed_at is not None:
        raise ToolError("Nur ungeprüfte Entwürfe eines KI-Clients lassen sich verwerfen – den Rest in der Oberfläche")
    record("document.discard", company=ctx.company, entity="document", entity_id=doc.pk,
           data={"type": doc.doc_type})  # fmt: skip
    doc.delete()
    return Out({"discarded": args.document_id})


class BankInput(Input):
    limit: Limit = 20


# country -> length of its IBAN
IBAN_LENGTHS = dict(
    (entry[:2], int(entry[2:]))
    for entry in (
        "AD24 AT20 BE16 BG22 CH21 CY28 CZ24 DE22 DK18 EE20 ES24 FI18 FR27 GB22 GI23 GR27 HR21 HU28 IE22 IS26 "
        "IT27 LI21 LT20 LU20 LV21 MC27 MT31 NL18 NO15 PL28 PT25 RO24 SE24 SI19 SK24 SM27 TR26 "
        "AE23 AL28 AZ28 BA20 BH22 BR29 BY28 CR22 DO28 EG29 FO18 GE22 GL18 GT28 IL23 IQ23 IS26 JO30 KW30 KZ20 "
        "LB28 LC32 LY25 MD24 ME22 MK19 MR27 MU30 PK24 PS29 QA29 RS22 SA24 SC31 SV28 TL23 TN24 UA29 VA22 VG24 XK20"
    ).split()
)


IBAN_SHAPE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")


def mask_ibans(text: str) -> str:
    """Replace every valid IBAN, however it is spelled (spaces, hyphens, lower case, glued to other text)."""
    kept = [(i, c.upper()) for i, c in enumerate(text) if c.isascii() and c.isalnum()]
    compact = "".join(c for _, c in kept)
    spans, position = [], 0
    while position < len(compact):
        length = IBAN_LENGTHS.get(compact[position : position + 2])
        candidate = compact[position : position + length] if length else ""
        if len(candidate) == length and candidate[2:4].isdigit():
            digits = "".join(str(int(c, 36)) for c in candidate[4:] + candidate[:4])
            if int(digits) % 97 == 1:
                spans.append((kept[position][0], kept[position + length - 1][0] + 1))
                position += length
                continue
        position += 1
    for start, end in reversed(spans):
        text = text[:start] + "[IBAN]" + text[end:]
    # cut off or mistyped: the check digits fail, but it still looks like one (15 characters is the shortest IBAN)
    return IBAN_SHAPE.sub(_mask_shape, text)


def _mask_shape(match: re.Match) -> str:
    compact = match.group().replace(" ", "")
    # mostly digits: "RE260012 HOSTING MAERZ" has the shape as well
    mostly_digits = sum(c.isdigit() for c in compact) >= 0.6 * len(compact)
    return "[IBAN]" if len(compact) >= 15 and mostly_digits else match.group()


@tool(name="bank_open", title="Offene Bankumsätze", scope="reports:read", input_model=BankInput)
def bank_open(ctx, args: BankInput) -> Out:
    """Bankumsätze ohne Zuordnung mit Datum, Betrag, Verwendungszweck und passenden offenen Rechnungen.
    Zuordnen und Buchen geschieht in der Oberfläche; IBANs werden nie herausgegeben."""
    if ctx.user is not None and drafts_only(ctx.user):  # like the page /bank/
        raise ToolError("Bankumsätze sind für die Rolle „Nur Entwürfe“ gesperrt.")
    rows = BankTransaction.objects.filter(
        company=ctx.company, ignored=False, payment__isnull=True, expense__isnull=True
    ).order_by("-booked_on", "-pk")[: args.limit]
    return Out({
        "transactions": [
            {
                "booked_on": tx.booked_on.isoformat(), "amount": number(tx.amount),
                "purpose": untrusted(mask_ibans(tx.purpose), 140),
                "counterparty": None if ctx.pseudonymise_persons else untrusted(mask_ibans(tx.counterparty)),
                "suggestions": [
                    {"invoice": s.target.number, "amount": number(s.amount), "reason": s.reason}
                    for s in suggestions(tx) if isinstance(s.target, Document)
                ],
            }
            for tx in rows
        ]
    })  # fmt: skip
