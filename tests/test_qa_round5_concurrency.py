"""Fifth QA round: the new lock in ``cancel_invoice`` against everything else that locks an order. Postgres only."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

from skontio.documents.models import Document
from skontio.documents.services import (
    cancel_invoice,
    create_final_invoice,
    create_partial_invoice,
    finalize,
)
from tests.test_qa_round3_concurrency import draft, firm, parallel, postgres_only  # noqa: F401
from tests.test_qa_round4_concurrency import no_deadlock

MARCH = dt.date(2026, 3, 1)
WHEN = {"issue_date": MARCH, "service_date": MARCH}


@postgres_only
def test_cancelling_partials_while_final_invoices_are_finalized(firm):  # noqa: F811
    def fresh(action, doc):
        return lambda: action(Document.objects.get(pk=doc.pk))

    def cancel(doc):
        return cancel_invoice(doc, issue_date=MARCH, reason="x")

    for _ in range(12):
        quote = finalize(draft(firm, Document.Type.QUOTE, "1000"))
        parts = [finalize(create_partial_invoice(quote, percent=Decimal("30"), **WHEN)) for _ in range(3)]
        finals = [create_final_invoice(quote, **WHEN) for _ in range(2)]
        no_deadlock(parallel(*[fresh(cancel, p) for p in reversed(parts)], *[fresh(finalize, f) for f in finals]))
        standing = [f for f in Document.objects.filter(pk__in=[f.pk for f in finals]) if f.status == "finalized"]
        assert len(standing) <= 1
        cancelled = [p for p in parts if p.children.filter(doc_type="cancellation").exists()]
        assert not (standing and cancelled)
        # cancel the final invoice while the other one is finalized
        if standing:
            other = next(f for f in finals if f.pk != standing[0].pk)
            no_deadlock(parallel(fresh(cancel, standing[0]), fresh(finalize, other), fresh(cancel, parts[0])))
