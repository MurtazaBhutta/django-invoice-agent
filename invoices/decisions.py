"""Deterministic decision logic: given extracted fields, post, skip or escalate.

Nothing in this module writes to the database or calls a model, so every rule can be unit-tested
directly and every outcome can be explained in one sentence to the person reviewing it.

The checks run cheapest and most certain first. The first check that fails decides the outcome,
and its reason is the one the reviewer sees.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from .extraction import ExtractedInvoice
from .models import EscalationReason, Invoice, Job, Supplier, Tenant, reference_key

TOLERANCE = Decimal("0.01")
INVOICEABLE = (Job.Status.OPEN, Job.Status.COMPLETED)


@dataclass(frozen=True)
class Amounts:
    net: Decimal
    vat: Decimal
    gross: Decimal


@dataclass(frozen=True)
class Post:
    job: Job
    supplier: Supplier
    amounts: Amounts
    strategy: str  # how the job was identified: "po", "job_reference" or "po+job_reference"


@dataclass(frozen=True)
class Duplicate:
    supplier: Supplier
    original: Invoice


@dataclass(frozen=True)
class Escalate:
    reason: EscalationReason
    detail: str
    supplier: Supplier | None = None
    amounts: Amounts | None = None
    candidates: list[str] = field(default_factory=list)


Decision = Post | Duplicate | Escalate


def decide(tenant: Tenant, from_address: str, data: ExtractedInvoice) -> Decision:
    amounts = parse_amounts(data)
    if isinstance(amounts, Escalate):
        return amounts

    currency = (data.currency or tenant.currency).upper()
    if currency != tenant.currency:
        return Escalate(
            EscalationReason.UNSUPPORTED_CURRENCY,
            f"Invoice is in {currency}; this account books costs in {tenant.currency}.",
            amounts=amounts,
        )

    supplier = identify_supplier(tenant, from_address, data.supplier_vat_number)
    if supplier is None:
        return Escalate(
            EscalationReason.UNKNOWN_SUPPLIER,
            f"{from_address} does not belong to a known supplier and the VAT number "
            f"{data.supplier_vat_number or '(none)'} matches none either. "
            "Add the supplier if this is genuine.",
            amounts=amounts,
        )

    duplicate = check_duplicate(tenant, supplier, data.invoice_number or "", amounts)
    if duplicate is not None:
        return duplicate

    match = match_job(tenant, supplier, data)
    if isinstance(match, Escalate):
        return Escalate(match.reason, match.detail, supplier, amounts, match.candidates)
    job, strategy = match

    problem = check_job(job, supplier)
    if problem is not None:
        return Escalate(problem.reason, problem.detail, supplier, amounts, [job.reference])

    if amounts.gross > tenant.auto_post_limit:
        return Escalate(
            EscalationReason.AMOUNT_OVER_LIMIT,
            f"Matched to {job.reference}, but {amounts.gross} is above the auto-post limit of "
            f"{tenant.auto_post_limit}. Approve to post.",
            supplier,
            amounts,
            [job.reference],
        )

    return Post(job=job, supplier=supplier, amounts=amounts, strategy=strategy)


def parse_amounts(data: ExtractedInvoice) -> Amounts | Escalate:
    if not data.invoice_number or data.net_total is None or data.gross_total is None:
        missing = [
            name
            for name, value in (
                ("invoice number", data.invoice_number),
                ("net total", data.net_total),
                ("gross total", data.gross_total),
            )
            if not value
        ]
        return Escalate(EscalationReason.MISSING_FIELDS, f"Missing: {', '.join(missing)}.")

    try:
        net = Decimal(data.net_total)
        vat = Decimal(data.vat_total or "0")
        gross = Decimal(data.gross_total)
        lines = [Decimal(line.amount) for line in data.lines if line.amount is not None]
    except InvalidOperation:
        return Escalate(EscalationReason.EXTRACTION_FAILED, "An amount is not a valid number.")

    amounts = Amounts(net=net, vat=vat, gross=gross)
    if gross <= 0:
        return Escalate(
            EscalationReason.CREDIT_NOTE,
            f"Gross total is {gross}. Credit notes are allocated by hand.",
            amounts=amounts,
        )
    if abs(net + vat - gross) > TOLERANCE:
        return Escalate(
            EscalationReason.ARITHMETIC_MISMATCH,
            f"Net {net} + VAT {vat} = {net + vat}, but the invoice states a gross of {gross}.",
            amounts=amounts,
        )
    if lines and abs(sum(lines) - net) > TOLERANCE:
        return Escalate(
            EscalationReason.ARITHMETIC_MISMATCH,
            f"Lines add up to {sum(lines)}, but the invoice states a net total of {net}.",
            amounts=amounts,
        )
    return amounts


def identify_supplier(tenant: Tenant, from_address: str, vat_number: str | None) -> Supplier | None:
    """By sender domain first, then VAT number. Never by the name the email claims."""
    domain = from_address.rsplit("@", 1)[-1].lower()
    supplier = Supplier.objects.filter(tenant=tenant, email_domain__iexact=domain).first()
    if supplier is None and vat_number:
        wanted = reference_key(vat_number)
        for candidate in Supplier.objects.filter(tenant=tenant).exclude(vat_number=""):
            if reference_key(candidate.vat_number) == wanted:
                return candidate
    return supplier


def check_duplicate(
    tenant: Tenant, supplier: Supplier, invoice_number: str, amounts: Amounts
) -> Duplicate | Escalate | None:
    original = (
        Invoice.objects.filter(tenant=tenant, supplier=supplier, status=Invoice.Status.POSTED)
        .filter(invoice_number__iexact=invoice_number.strip())
        .first()
    )
    if original is None:
        return None
    if original.gross_total == amounts.gross:
        return Duplicate(supplier=supplier, original=original)
    return Escalate(
        EscalationReason.POSSIBLE_DUPLICATE,
        f"Invoice {invoice_number} from {supplier.name} was already posted for "
        f"{original.gross_total}; this copy says {amounts.gross}. Check for a revised invoice.",
        supplier,
        amounts,
        [original.job.reference] if original.job else [],
    )


def match_job(
    tenant: Tenant, supplier: Supplier, data: ExtractedInvoice
) -> tuple[Job, str] | Escalate:
    """Match on strong references only. Every reference given must agree on one job."""
    found: dict[str, list[Job]] = {}
    # An empty key ("-", "N/A" stripped to nothing) would match every job without a PO, so it
    # counts as no reference at all.
    po_key = reference_key(data.po_number, strip_prefix="PO")
    if po_key:
        found["po"] = list(Job.objects.filter(tenant=tenant, po_key=po_key))
    ref_key = reference_key(data.job_reference)
    if ref_key:
        found["job_reference"] = list(Job.objects.filter(tenant=tenant, reference_key=ref_key))

    if not found:
        candidates = suggest_candidates(tenant, supplier, data.site_postcode)
        return Escalate(
            EscalationReason.NO_STRONG_REFERENCE,
            "The invoice quotes no PO number or job reference. "
            + (
                f"Open jobs for {supplier.name} at {data.site_postcode}: {', '.join(candidates)}."
                if candidates
                else "No open job for this supplier matches the site either."
            ),
            candidates=candidates,
        )

    labels = {"po": f"PO {data.po_number}", "job_reference": f"job reference {data.job_reference}"}
    for kind, jobs in found.items():
        if not jobs:
            others = sorted({j.reference for k, js in found.items() if k != kind for j in js})
            return Escalate(
                EscalationReason.NO_MATCHING_JOB,
                f"{labels[kind]} does not match any job.",
                candidates=others,
            )
        if len(jobs) > 1:
            return Escalate(
                EscalationReason.AMBIGUOUS_JOB_MATCH,
                f"{labels[kind]} matches {len(jobs)} jobs.",
                candidates=sorted(j.reference for j in jobs),
            )

    jobs = {kind: js[0] for kind, js in found.items()}
    if len({job.pk for job in jobs.values()}) > 1:
        return Escalate(
            EscalationReason.AMBIGUOUS_JOB_MATCH,
            " but ".join(f"{labels[k]} is {j.reference}" for k, j in jobs.items()) + ".",
            candidates=sorted(j.reference for j in jobs.values()),
        )
    return next(iter(jobs.values())), "+".join(jobs)


def check_job(job: Job, supplier: Supplier) -> Escalate | None:
    if job.status not in INVOICEABLE:
        return Escalate(
            EscalationReason.JOB_NOT_INVOICEABLE,
            f"{job.reference} is {job.status}; supplier costs can no longer be added to it.",
        )
    if job.supplier_id is not None and job.supplier_id != supplier.pk:
        return Escalate(
            EscalationReason.JOB_SUPPLIER_MISMATCH,
            f"{job.reference} is assigned to {job.supplier.name}, not {supplier.name}.",
        )
    return None


def suggest_candidates(tenant: Tenant, supplier: Supplier, postcode: str | None) -> list[str]:
    if not postcode:
        return []
    jobs = Job.objects.filter(
        tenant=tenant, supplier=supplier, status__in=INVOICEABLE
    ).select_related("site")
    wanted = reference_key(postcode)
    return sorted(j.reference for j in jobs if reference_key(j.site.postcode) == wanted)
