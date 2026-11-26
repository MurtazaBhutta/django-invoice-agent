"""Side effects: posting, idempotency, claim leases, retries and the audit trail."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone

from invoices.extraction import ExtractedInvoice, ExtractionFailed, TransientExtractionError
from invoices.models import CostLine, InboundEmail, Invoice, Job
from invoices.pipeline import process_email


def test_posting_costs_and_completes_the_job(make_email, extractor):
    outcome = process_email(make_email("01-po-match").pk, extractor)

    assert outcome.status == "posted" and outcome.job_reference == "J-1001"
    job = Job.objects.get(reference="J-1001")
    assert job.cost_total == Decimal("480.00")  # net, not gross: VAT is reclaimable
    assert job.status == Job.Status.COMPLETED
    line = CostLine.objects.get(job=job)
    assert line.posted_by == "agent"
    assert line.invoice.match_strategy == "po"


def test_processing_twice_is_a_no_op(make_email, extractor):
    email = make_email("01-po-match")
    first = process_email(email.pk, extractor)
    second = process_email(email.pk, extractor)

    assert first == second
    assert CostLine.objects.count() == 1
    assert Job.objects.get(reference="J-1001").cost_total == Decimal("480.00")


def test_resent_invoice_is_skipped_not_posted_twice(make_email, extractor):
    process_email(make_email("01-po-match").pk, extractor)
    outcome = process_email(make_email("09-resent-duplicate").pk, extractor)

    assert outcome.status == "duplicate"
    assert CostLine.objects.count() == 1


def test_escalation_records_reason_detail_and_candidates(make_email, extractor):
    email = make_email("05-no-reference")
    process_email(email.pk, extractor)

    escalation = Invoice.objects.get(email=email).escalation
    assert escalation.reason == "no_strong_reference"
    assert escalation.candidate_jobs == ["J-1003"]
    assert "M3 5FS" in escalation.detail
    assert CostLine.objects.count() == 0


def test_audit_trail_explains_the_outcome(make_email, extractor):
    email = make_email("13-job-belongs-to-another-supplier")
    process_email(email.pk, extractor)

    trail = [(e.step, e.outcome) for e in email.events.all()]
    assert trail == [
        ("claim", "ok"),
        ("extract", "ok"),
        ("decide", "escalate"),
        ("escalate", "job_supplier_mismatch"),
    ]


class FlakyExtractor:
    def __init__(self, inner, failures: int):
        self.inner, self.failures = inner, failures

    def extract(self, **kwargs) -> ExtractedInvoice:
        if self.failures:
            self.failures -= 1
            raise TransientExtractionError("529 overloaded")
        return self.inner.extract(**kwargs)


def test_transient_failure_releases_the_claim_for_the_retry(make_email, extractor):
    email = make_email("01-po-match")
    flaky = FlakyExtractor(extractor, failures=1)

    with pytest.raises(TransientExtractionError):
        process_email(email.pk, flaky)
    email.refresh_from_db()
    assert email.status == InboundEmail.Status.RECEIVED  # not stuck in "processing"

    assert process_email(email.pk, flaky).status == "posted"


def test_unusable_output_escalates_instead_of_retrying(make_email):
    class Broken:
        def extract(self, **kwargs):
            raise ExtractionFailed("output did not match the schema")

    outcome = process_email(make_email("01-po-match").pk, Broken())
    assert outcome.status == "escalated" and outcome.reason == "extraction_failed"


def test_live_claim_is_respected(make_email, extractor):
    email = make_email("01-po-match")
    InboundEmail.objects.filter(pk=email.pk).update(status="processing", claimed_at=timezone.now())

    assert process_email(email.pk, extractor).status == "processing"
    assert CostLine.objects.count() == 0


def test_abandoned_claim_is_taken_over(make_email, extractor):
    """A worker that crashed mid-run must not strand the email in 'processing' forever."""
    email = make_email("01-po-match")
    stale = timezone.now() - timedelta(minutes=11)
    InboundEmail.objects.filter(pk=email.pk).update(status="processing", claimed_at=stale)

    assert process_email(email.pk, extractor).status == "posted"


def test_non_invoice_is_ignored_without_an_invoice_record(make_email, extractor):
    email = make_email("14-remittance-not-invoice")
    assert process_email(email.pk, extractor).status == "ignored"
    assert not Invoice.objects.filter(email=email).exists()
