"""The processing pipeline: claim, extract, decide, then post or escalate, with an audit trail.

Concurrency and retries are handled here:

* **Claiming** an email is a row lock plus a status change, so two workers handed the same email
  (a redelivered Celery message, a double webhook) cannot both process it. A claim expires after
  ``CLAIM_LEASE`` so a crashed worker does not strand the email.
* **The model call happens outside any transaction.** Holding a row lock across a network call
  of unknown length is how a slow provider turns into a database outage.
* **Posting** re-checks duplicates while holding a lock on the supplier row, so two copies of the
  same invoice arriving at once are serialised. The partial unique constraint on ``Invoice`` is
  the backstop if that is ever bypassed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from .decisions import (
    Amounts,
    Duplicate,
    Escalate,
    Post,
    check_duplicate,
    check_job,
    decide,
)
from .extraction import ExtractionFailed, Extractor, TransientExtractionError
from .models import (
    RESOLVABLE_REASONS,
    CostLine,
    DecisionEvent,
    Escalation,
    EscalationReason,
    InboundEmail,
    Invoice,
    Job,
    Supplier,
)

log = logging.getLogger(__name__)
CLAIM_LEASE = timedelta(minutes=10)
Status = InboundEmail.Status


class ResolutionRejected(Exception):
    """The reviewer's choice would break a safety rule. The escalation stays open."""


@dataclass(frozen=True)
class Outcome:
    status: str
    reason: str | None = None
    job_reference: str | None = None


def process_email(email_id: int, extractor: Extractor) -> Outcome:
    email = _claim(email_id)
    if email is None:
        current = InboundEmail.objects.get(pk=email_id)
        return _outcome_of(current)

    try:
        data = extractor.extract(
            message_id=email.message_id, subject=email.subject, body=email.body
        )
    except TransientExtractionError:
        # Give the claim back so the retry can take it, then let Celery back off and retry.
        InboundEmail.objects.filter(pk=email.pk, status=Status.PROCESSING).update(
            status=Status.RECEIVED, claimed_at=None
        )
        _event(email, "extract", "retry")
        raise
    except ExtractionFailed as exc:
        _event(email, "extract", "failed", {"error": str(exc)})
        with transaction.atomic():
            invoice = Invoice.objects.create(tenant=email.tenant, email=email, extracted={})
            return _escalate(email, invoice, Escalate(EscalationReason.EXTRACTION_FAILED, str(exc)))

    _event(email, "extract", "ok", {"is_invoice": data.is_invoice})
    if not data.is_invoice:
        _finish(email, Status.IGNORED)
        return Outcome(Status.IGNORED)

    with transaction.atomic():
        invoice = Invoice.objects.create(
            tenant=email.tenant,
            email=email,
            invoice_number=(data.invoice_number or "").strip(),
            invoice_date=_parse_date(data.invoice_date),
            currency=(data.currency or "").upper(),
            extracted=data.model_dump(),
        )
        decision = decide(email.tenant, email.from_address, data)
        _event(email, "decide", type(decision).__name__.lower(), _describe(decision))
        if isinstance(decision, Post):
            return _post(email, invoice, decision, posted_by="agent")
        if isinstance(decision, Duplicate):
            return _mark_duplicate(email, invoice, decision)
        return _escalate(email, invoice, decision)


# --- claiming ---------------------------------------------------------------------------------


def _claim(email_id: int) -> InboundEmail | None:
    now = timezone.now()
    with transaction.atomic():
        email = (
            InboundEmail.objects.select_for_update(
                of=("self",)
            )  # lock the email row, not the tenant
            .select_related("tenant")
            .filter(pk=email_id)
            .filter(
                Q(status=Status.RECEIVED)
                | Q(status=Status.PROCESSING, claimed_at__lt=now - CLAIM_LEASE)
            )
            .first()
        )
        if email is None:
            return None
        email.status = Status.PROCESSING
        email.claimed_at = now
        email.save(update_fields=["status", "claimed_at"])
    _event(email, "claim", "ok")
    return email


# --- outcomes ---------------------------------------------------------------------------------


def _post(
    email: InboundEmail, invoice: Invoice, decision: Post, *, posted_by: str, strict: bool = False
) -> Outcome:
    """Cost the invoice against the job. Caller must be inside a transaction.

    With ``strict`` (a reviewer's resolution), a failed re-check raises ``ResolutionRejected``
    instead of recording a new outcome, so the transaction rolls back and the escalation stays
    open for the reviewer to see why.
    """
    # Serialise postings per supplier, then re-check: the duplicate check in decide() ran
    # without a lock, and another worker may have posted the same invoice since.
    Supplier.objects.select_for_update().get(pk=decision.supplier.pk)
    again = check_duplicate(
        email.tenant, decision.supplier, invoice.invoice_number, decision.amounts
    )
    if again is not None and strict:
        raise ResolutionRejected(
            again.detail
            if isinstance(again, Escalate)
            else f"invoice {invoice.invoice_number} is already posted"
        )
    if isinstance(again, Duplicate):
        return _mark_duplicate(email, invoice, again)
    if isinstance(again, Escalate):
        return _escalate(email, invoice, again)

    job = Job.objects.select_for_update().get(pk=decision.job.pk)
    problem = check_job(job, decision.supplier)
    if problem is not None and strict:
        raise ResolutionRejected(problem.detail)
    if problem is not None:  # job changed state since decide() read it
        return _escalate(
            email,
            invoice,
            Escalate(
                problem.reason, problem.detail, decision.supplier, decision.amounts, [job.reference]
            ),
        )

    _fill_invoice(invoice, decision.supplier, decision.amounts)
    invoice.job = job
    invoice.match_strategy = decision.strategy
    invoice.status = Invoice.Status.POSTED
    try:
        with transaction.atomic():  # savepoint, so the constraint error does not poison the txn
            invoice.save()
    except IntegrityError:
        if strict:
            raise ResolutionRejected(
                f"invoice {invoice.invoice_number} is already posted"
            ) from None
        original = Invoice.objects.get(
            tenant=email.tenant,
            supplier=decision.supplier,
            invoice_number=invoice.invoice_number,
            status=Invoice.Status.POSTED,
        )
        invoice.status = Invoice.Status.PENDING
        return _mark_duplicate(email, invoice, Duplicate(decision.supplier, original))

    CostLine.objects.create(
        tenant=email.tenant,
        job=job,
        invoice=invoice,
        amount_net=decision.amounts.net,
        description=f"{decision.supplier.name} invoice {invoice.invoice_number}",
        posted_by=posted_by,
    )
    Job.objects.filter(pk=job.pk).update(
        cost_total=F("cost_total") + decision.amounts.net,
        status=Job.Status.COMPLETED,
    )
    _event(
        email,
        "post",
        "posted",
        {"job": job.reference, "net": str(decision.amounts.net), "by": posted_by},
    )
    _finish(email, Status.POSTED)
    return Outcome(Status.POSTED, job_reference=job.reference)


def _mark_duplicate(email: InboundEmail, invoice: Invoice, decision: Duplicate) -> Outcome:
    invoice.supplier = decision.supplier
    invoice.status = Invoice.Status.DUPLICATE
    invoice.save()
    _event(email, "post", "duplicate", {"original_email": decision.original.email.message_id})
    _finish(email, Status.DUPLICATE)
    return Outcome(Status.DUPLICATE)


def _escalate(email: InboundEmail, invoice: Invoice, decision: Escalate) -> Outcome:
    if decision.supplier is not None or decision.amounts is not None:
        _fill_invoice(invoice, decision.supplier, decision.amounts)
    invoice.status = Invoice.Status.ESCALATED
    invoice.save()
    Escalation.objects.create(
        tenant=email.tenant,
        invoice=invoice,
        reason=decision.reason,
        detail=decision.detail,
        candidate_jobs=decision.candidates,
    )
    _event(
        email,
        "escalate",
        decision.reason,
        {"detail": decision.detail, "candidates": decision.candidates},
    )
    _finish(email, Status.ESCALATED)
    return Outcome(Status.ESCALATED, reason=decision.reason)


# --- human in the loop ------------------------------------------------------------------------


def resolve_escalation(
    escalation: Escalation, *, job_reference: str, reviewer: str, note: str = ""
) -> Outcome:
    """A reviewer picks (or approves) the job. Every safety check still runs.

    Choosing the job replaces the matching step and approving replaces the auto-post limit:
    those are the judgements a human is here to make. Supplier, job-state and duplicate checks
    are not judgements, so a reviewer cannot override them from the API.
    """
    with transaction.atomic():
        escalation = (
            Escalation.objects.select_for_update(of=("self",))
            .select_related("invoice__email__tenant", "invoice__supplier")
            .get(pk=escalation.pk)
        )
        if escalation.status != Escalation.Status.OPEN:
            raise ResolutionRejected(f"escalation is already {escalation.status}")
        if escalation.reason not in RESOLVABLE_REASONS:
            raise ResolutionRejected(
                f"'{escalation.get_reason_display()}' cannot be fixed by choosing a job; "
                "correct the data and dismiss this escalation instead"
            )
        invoice = escalation.invoice
        email = invoice.email
        job = Job.objects.filter(tenant=email.tenant, reference__iexact=job_reference).first()
        if job is None:
            raise ResolutionRejected(f"no job {job_reference}")
        if invoice.supplier is None:
            raise ResolutionRejected("invoice has no identified supplier")
        problem = check_job(job, invoice.supplier)
        if problem is not None:
            raise ResolutionRejected(problem.detail)

        amounts = Amounts(invoice.net_total, invoice.vat_total or Decimal("0"), invoice.gross_total)
        outcome = _post(
            email,
            invoice,
            Post(job=job, supplier=invoice.supplier, amounts=amounts, strategy="reviewer"),
            posted_by=reviewer,
            strict=True,
        )
        escalation.status = Escalation.Status.RESOLVED
        escalation.resolved_by = reviewer
        escalation.resolution_note = note
        escalation.resolved_at = timezone.now()
        escalation.save()
        return outcome


def dismiss_escalation(escalation: Escalation, *, reviewer: str, note: str) -> None:
    with transaction.atomic():
        escalation = Escalation.objects.select_for_update().get(pk=escalation.pk)
        if escalation.status != Escalation.Status.OPEN:
            raise ResolutionRejected(f"escalation is already {escalation.status}")
        escalation.status = Escalation.Status.DISMISSED
        escalation.resolved_by = reviewer
        escalation.resolution_note = note
        escalation.resolved_at = timezone.now()
        escalation.save()
        Invoice.objects.filter(pk=escalation.invoice_id).update(status=Invoice.Status.DISMISSED)
        _event(escalation.invoice.email, "review", "dismissed", {"by": reviewer, "note": note})


# --- helpers ----------------------------------------------------------------------------------


def _fill_invoice(invoice: Invoice, supplier: Supplier | None, amounts: Amounts | None) -> None:
    if supplier is not None:
        invoice.supplier = supplier
    if amounts is not None:
        invoice.net_total, invoice.vat_total, invoice.gross_total = (
            amounts.net,
            amounts.vat,
            amounts.gross,
        )


def _finish(email: InboundEmail, status: str) -> None:
    email.status = status
    email.save(update_fields=["status"])


def _event(email: InboundEmail, step: str, outcome: str, detail: dict | None = None) -> None:
    DecisionEvent.objects.create(
        tenant_id=email.tenant_id, email=email, step=step, outcome=outcome, detail=detail or {}
    )
    log.info("email=%s step=%s outcome=%s", email.message_id, step, outcome)


def _describe(decision) -> dict:
    if isinstance(decision, Post):
        return {"job": decision.job.reference, "strategy": decision.strategy}
    if isinstance(decision, Duplicate):
        return {"original": decision.original.invoice_number}
    return {"reason": decision.reason, "candidates": decision.candidates}


def _outcome_of(email: InboundEmail) -> Outcome:
    invoice = getattr(email, "invoice", None)
    escalation = getattr(invoice, "escalation", None) if invoice else None
    return Outcome(
        email.status,
        reason=escalation.reason if escalation else None,
        job_reference=invoice.job.reference if invoice and invoice.job else None,
    )


def _parse_date(value: str | None):
    from datetime import date

    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None
