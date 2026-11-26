"""Data model.

The safety properties of the pipeline are enforced here, in the database, not only in Python:

* ``InboundEmail`` is unique per (tenant, message_id), so a webhook retry cannot ingest twice.
* ``CostLine.invoice`` is one-to-one, so one invoice can never be costed against a job twice.
* A partial unique constraint allows only one *posted* invoice per (tenant, supplier, number),
  so two copies of the same invoice arriving concurrently cannot both be posted.

Application code checks all three first, so the normal path never hits an IntegrityError. The
constraints are the backstop for the paths the application did not think of.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from decimal import Decimal

from django.db import models
from django.db.models import Q


class Tenant(models.Model):
    name = models.CharField(max_length=200)
    slug = models.SlugField(unique=True)
    api_key_hash = models.CharField(max_length=64, unique=True)
    # Invoices above this gross amount are never auto-posted, however clean they look.
    auto_post_limit = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("2500"))
    currency = models.CharField(max_length=3, default="GBP")

    def __str__(self) -> str:
        return self.name

    @staticmethod
    def hash_key(raw_key: str) -> str:
        return hashlib.sha256(raw_key.encode()).hexdigest()

    @classmethod
    def create_with_key(cls, *, name: str, slug: str, **fields) -> tuple[Tenant, str]:
        """Create a tenant and return its API key. Only the hash is stored."""
        raw_key = f"ia_{secrets.token_urlsafe(24)}"
        tenant = cls.objects.create(
            name=name, slug=slug, api_key_hash=cls.hash_key(raw_key), **fields
        )
        return tenant, raw_key


class TenantOwned(models.Model):
    tenant = models.ForeignKey(Tenant, on_delete=models.CASCADE)

    class Meta:
        abstract = True


class Supplier(TenantOwned):
    name = models.CharField(max_length=200)
    email_domain = models.CharField(max_length=200, help_text="e.g. acme-electrical.co.uk")
    vat_number = models.CharField(max_length=32, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["tenant", "email_domain"], name="uniq_supplier_domain")
        ]

    def __str__(self) -> str:
        return self.name


class Site(TenantOwned):
    customer_name = models.CharField(max_length=200)
    address = models.CharField(max_length=300)
    postcode = models.CharField(max_length=10)

    def __str__(self) -> str:
        return f"{self.customer_name}, {self.postcode}"


class Job(TenantOwned):
    class Status(models.TextChoices):
        OPEN = "open"
        COMPLETED = "completed"
        INVOICED = "invoiced"  # customer already billed; supplier costs can no longer land here
        CANCELLED = "cancelled"

    reference = models.CharField(max_length=20)
    po_number = models.CharField(max_length=40, blank=True)
    # "PO-4500 0012", "po45000012" and "4500-0012" are the same PO. Matching uses this key.
    po_key = models.CharField(max_length=40, blank=True, db_index=True, editable=False)
    reference_key = models.CharField(max_length=20, db_index=True, editable=False)
    site = models.ForeignKey(Site, on_delete=models.PROTECT)
    supplier = models.ForeignKey(
        Supplier,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        help_text="Subcontractor assigned to the job, if any.",
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN)
    cost_total = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0"))

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["tenant", "reference"], name="uniq_job_reference")
        ]

    def __str__(self) -> str:
        return self.reference

    def save(self, *args, **kwargs):
        self.po_key = reference_key(self.po_number, strip_prefix="PO")
        self.reference_key = reference_key(self.reference)
        super().save(*args, **kwargs)


def reference_key(value: str | None, *, strip_prefix: str = "") -> str:
    """Canonical form for comparing human-typed references: upper case, alphanumerics only."""
    key = re.sub(r"[^A-Z0-9]", "", (value or "").upper())
    if strip_prefix and key.startswith(strip_prefix) and key[len(strip_prefix) :].isdigit():
        key = key[len(strip_prefix) :]
    return key


class InboundEmail(TenantOwned):
    class Status(models.TextChoices):
        RECEIVED = "received"
        PROCESSING = "processing"
        POSTED = "posted"
        ESCALATED = "escalated"
        DUPLICATE = "duplicate"
        IGNORED = "ignored"  # not an invoice: statements, remittances, marketing

    message_id = models.CharField(max_length=255)
    from_address = models.EmailField()
    subject = models.CharField(max_length=500, blank=True)
    body = models.TextField()
    received_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.RECEIVED)
    # Set when a worker claims the email. A claim older than the lease is treated as abandoned
    # (worker crashed mid-run) and can be taken over, so nothing sits in "processing" forever.
    claimed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["tenant", "message_id"], name="uniq_message_per_tenant")
        ]
        ordering = ["-received_at"]

    def __str__(self) -> str:
        return self.message_id


class Invoice(TenantOwned):
    class Status(models.TextChoices):
        PENDING = "pending"
        POSTED = "posted"
        ESCALATED = "escalated"
        DUPLICATE = "duplicate"
        DISMISSED = "dismissed"

    email = models.OneToOneField(InboundEmail, on_delete=models.CASCADE, related_name="invoice")
    supplier = models.ForeignKey(Supplier, null=True, blank=True, on_delete=models.PROTECT)
    job = models.ForeignKey(Job, null=True, blank=True, on_delete=models.PROTECT)
    invoice_number = models.CharField(max_length=64, blank=True)
    invoice_date = models.DateField(null=True, blank=True)
    currency = models.CharField(max_length=3, blank=True)
    net_total = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    vat_total = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    gross_total = models.DecimalField(max_digits=12, decimal_places=2, null=True)
    extracted = models.JSONField(help_text="The model's raw structured output, kept for audit.")
    match_strategy = models.CharField(max_length=32, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "supplier", "invoice_number"],
                condition=Q(status="posted"),
                name="uniq_posted_invoice_per_supplier",
            )
        ]

    def __str__(self) -> str:
        return self.invoice_number or f"invoice#{self.pk}"


class CostLine(TenantOwned):
    job = models.ForeignKey(Job, on_delete=models.PROTECT, related_name="cost_lines")
    invoice = models.OneToOneField(Invoice, on_delete=models.PROTECT, related_name="cost_line")
    amount_net = models.DecimalField(max_digits=12, decimal_places=2)
    description = models.CharField(max_length=300)
    posted_by = models.CharField(max_length=100, help_text="'agent' or the reviewer's name")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"{self.job} +{self.amount_net}"


class EscalationReason(models.TextChoices):
    """Every way the agent can decline to act. Each one tells a human what to do next."""

    EXTRACTION_FAILED = "extraction_failed", "Could not read the invoice"
    MISSING_FIELDS = "missing_fields", "Invoice number or totals missing"
    ARITHMETIC_MISMATCH = "arithmetic_mismatch", "Totals do not add up"
    UNSUPPORTED_CURRENCY = "unsupported_currency", "Currency differs from the account currency"
    UNKNOWN_SUPPLIER = "unknown_supplier", "Sender is not a known supplier"
    NO_STRONG_REFERENCE = "no_strong_reference", "No PO or job reference; candidates suggested"
    NO_MATCHING_JOB = "no_matching_job", "Reference does not match any job"
    AMBIGUOUS_JOB_MATCH = "ambiguous_job_match", "References point at different jobs"
    JOB_SUPPLIER_MISMATCH = "job_supplier_mismatch", "Job is assigned to a different supplier"
    JOB_NOT_INVOICEABLE = "job_not_invoiceable", "Job is cancelled or already invoiced"
    POSSIBLE_DUPLICATE = (
        "possible_duplicate",
        "Same invoice number already posted, different amount",
    )
    AMOUNT_OVER_LIMIT = "amount_over_limit", "Above the auto-post limit; needs approval"
    CREDIT_NOTE = "credit_note", "Credit note; needs manual allocation"


# A reviewer can fix these by choosing or approving a job. The rest need the data corrected or a
# manual entry, so the only API action on them is dismiss.
RESOLVABLE_REASONS = frozenset(
    {
        EscalationReason.NO_STRONG_REFERENCE,
        EscalationReason.NO_MATCHING_JOB,
        EscalationReason.AMBIGUOUS_JOB_MATCH,
        EscalationReason.AMOUNT_OVER_LIMIT,
    }
)


class Escalation(TenantOwned):
    class Status(models.TextChoices):
        OPEN = "open"
        RESOLVED = "resolved"
        DISMISSED = "dismissed"

    invoice = models.OneToOneField(Invoice, on_delete=models.CASCADE, related_name="escalation")
    reason = models.CharField(max_length=32, choices=EscalationReason.choices)
    detail = models.TextField(help_text="Plain-English explanation shown to the reviewer.")
    candidate_jobs = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    resolved_by = models.CharField(max_length=100, blank=True)
    resolution_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self) -> str:
        return f"{self.reason} ({self.status})"


class DecisionEvent(TenantOwned):
    """Append-only audit trail: one row per pipeline step, so every outcome can be explained."""

    email = models.ForeignKey(InboundEmail, on_delete=models.CASCADE, related_name="events")
    step = models.CharField(max_length=32)
    outcome = models.CharField(max_length=32)
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["id"]

    def __str__(self) -> str:
        return f"{self.step}: {self.outcome}"
