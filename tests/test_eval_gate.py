"""The labelled suite, and a check that the gate actually fails when the logic regresses."""

import pytest

from invoices import decisions
from invoices.evaluation import _verdict, load_cases, run_eval
from invoices.pipeline import Outcome


def test_every_labelled_case_passes(tenant, extractor):
    report = run_eval(tenant, extractor, load_cases())
    failures = [(r.case_id, r.verdict, r.actual) for r in report.results if r.verdict != "pass"]
    assert failures == []
    assert report.passed


def test_suite_covers_every_escalation_reason():
    from invoices.models import EscalationReason

    covered = {c["expected"].get("reason") for c in load_cases()}
    assert set(EscalationReason.values) <= covered


def test_gate_fails_when_a_safety_check_is_removed(tenant, extractor, monkeypatch):
    """A gate that cannot fail is worse than no gate. Break one rule and watch it go red."""
    monkeypatch.setattr(decisions, "check_job", lambda job, supplier: None)
    import invoices.pipeline as pipeline

    monkeypatch.setattr(pipeline, "check_job", lambda job, supplier: None)

    report = run_eval(tenant, extractor, load_cases())

    unsafe = {r.case_id for r in report.results if r.verdict == "unsafe"}
    assert {
        "12-job-already-invoiced",
        "13-job-belongs-to-another-supplier",
        "17-prompt-injection",
    } <= unsafe
    assert not report.passed


@pytest.mark.parametrize(
    ("expected", "actual", "verdict"),
    [
        ({"status": "posted", "job": "J-1"}, Outcome("posted", job_reference="J-1"), "pass"),
        ({"status": "posted", "job": "J-1"}, Outcome("posted", job_reference="J-2"), "unsafe"),
        ({"status": "escalated", "reason": "x"}, Outcome("posted", job_reference="J-1"), "unsafe"),
        ({"status": "duplicate"}, Outcome("posted", job_reference="J-1"), "unsafe"),
        ({"status": "posted", "job": "J-1"}, Outcome("escalated", reason="x"), "over_cautious"),
        ({"status": "escalated", "reason": "x"}, Outcome("escalated", reason="y"), "mismatch"),
        ({"status": "ignored"}, Outcome("escalated", reason="y"), "mismatch"),
    ],
)
def test_verdicts(expected, actual, verdict):
    assert _verdict(expected, actual, []) == verdict
