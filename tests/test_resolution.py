"""Human in the loop: what a reviewer can and cannot override."""

from decimal import Decimal

import pytest

from invoices.models import CostLine, Escalation, Job
from invoices.pipeline import (
    ResolutionRejected,
    dismiss_escalation,
    process_email,
    resolve_escalation,
)


@pytest.fixture
def escalated(make_email, extractor):
    def _escalated(case_id: str) -> Escalation:
        email = make_email(case_id)
        process_email(email.pk, extractor)
        return Escalation.objects.get(invoice__email=email)

    return _escalated


def test_reviewer_confirms_a_suggested_job(escalated):
    escalation = escalated("05-no-reference")

    outcome = resolve_escalation(escalation, job_reference="J-1003", reviewer="sam", note="ok")

    assert outcome.status == "posted"
    escalation.refresh_from_db()
    assert escalation.status == "resolved" and escalation.resolved_by == "sam"
    line = CostLine.objects.get()
    assert line.posted_by == "sam" and line.invoice.match_strategy == "reviewer"
    assert Job.objects.get(reference="J-1003").cost_total == Decimal("210.00")


def test_reviewer_approves_an_amount_over_the_limit(escalated):
    escalation = escalated("11-over-auto-post-limit")
    assert resolve_escalation(escalation, job_reference="J-1007", reviewer="sam").status == "posted"


def test_reviewer_cannot_post_to_another_suppliers_job(escalated):
    escalation = escalated("05-no-reference")  # Brightline invoice

    with pytest.raises(ResolutionRejected, match="assigned to Apex"):
        resolve_escalation(escalation, job_reference="J-1002", reviewer="sam")

    escalation.refresh_from_db()
    assert escalation.status == "open"
    assert CostLine.objects.count() == 0


def test_reviewer_cannot_post_to_a_closed_job(escalated):
    escalation = escalated("05-no-reference")
    Job.objects.filter(reference="J-1003").update(status=Job.Status.INVOICED)

    with pytest.raises(ResolutionRejected, match="invoiced"):
        resolve_escalation(escalation, job_reference="J-1003", reviewer="sam")


@pytest.mark.parametrize(
    "case_id",
    [
        "07-gross-does-not-add-up",
        "06-unknown-supplier",
        "19-unreadable",
        "20-credit-note",
        "10-same-number-new-amount",
    ],
)
def test_data_problems_cannot_be_resolved_by_picking_a_job(
    escalated, make_email, extractor, case_id
):
    if case_id == "10-same-number-new-amount":
        process_email(make_email("01-po-match").pk, extractor)
    escalation = escalated(case_id)

    with pytest.raises(ResolutionRejected, match="cannot be fixed by choosing a job"):
        resolve_escalation(escalation, job_reference="J-1001", reviewer="sam")


def test_resolution_still_refuses_a_duplicate(escalated, make_email, extractor):
    """Two copies of an over-limit invoice both wait for approval. Approving both must not
    post it twice: the duplicate check runs again at resolution time."""
    first = escalated("11-over-auto-post-limit")
    copy_email = make_email("11-over-auto-post-limit", message_id="<resend-of-11@eval>")
    original_id = first.invoice.email.message_id

    class SameInvoice:  # the copy's recorded extraction is the original's
        def extract(self, **kwargs):
            return extractor.extract(**{**kwargs, "message_id": original_id})

    process_email(copy_email.pk, SameInvoice())
    second = Escalation.objects.get(invoice__email=copy_email)
    assert second.reason == "amount_over_limit"  # nothing posted yet, so not a duplicate yet

    resolve_escalation(first, job_reference="J-1007", reviewer="sam")
    with pytest.raises(ResolutionRejected, match="already posted"):
        resolve_escalation(second, job_reference="J-1007", reviewer="alex")

    second.refresh_from_db()
    assert second.status == "open"
    assert CostLine.objects.count() == 1


def test_an_escalation_is_resolved_once(escalated):
    escalation = escalated("05-no-reference")
    resolve_escalation(escalation, job_reference="J-1003", reviewer="sam")

    with pytest.raises(ResolutionRejected, match="already resolved"):
        resolve_escalation(escalation, job_reference="J-1003", reviewer="alex")
    assert CostLine.objects.count() == 1


def test_dismiss_closes_without_posting(escalated):
    escalation = escalated("07-gross-does-not-add-up")
    dismiss_escalation(escalation, reviewer="sam", note="asked supplier to reissue")

    escalation.refresh_from_db()
    assert escalation.status == "dismissed"
    assert escalation.invoice.status == "dismissed"
    assert CostLine.objects.count() == 0
