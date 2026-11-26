"""Labelled evaluation: run every case in evals/cases through the real pipeline and score it.

Two kinds of error are scored separately, because they cost very different amounts:

* **Unsafe**: money moved when it should not have. The invoice was posted when the expected
  outcome was anything else, or posted to the wrong job. The gate allows **zero**.
* **Over-cautious**: the agent escalated something it could have posted. That costs a reviewer a
  minute, so it lowers the automation rate but never fails the gate on its own.

Everything else (wrong escalation reason, missing candidate) counts as a plain mismatch.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings

from .extraction import Extractor
from .models import InboundEmail, Job, Site, Supplier, Tenant
from .pipeline import Outcome, process_email

EVALS_DIR = Path(settings.BASE_DIR) / "evals"


@dataclass
class CaseResult:
    case_id: str
    expected: dict
    actual: Outcome
    candidates: list[str]
    verdict: str  # "pass", "unsafe", "over_cautious" or "mismatch"


@dataclass
class Report:
    results: list[CaseResult] = field(default_factory=list)

    def count(self, verdict: str) -> int:
        return sum(1 for r in self.results if r.verdict == verdict)

    @property
    def passed(self) -> bool:
        return self.count("unsafe") == 0 and self.count("mismatch") == 0

    @property
    def automation_rate(self) -> float:
        """Share of cases the agent closed without a human (posted, duplicate or ignored)."""
        closed = sum(1 for r in self.results if r.actual.status != InboundEmail.Status.ESCALATED)
        return closed / len(self.results) if self.results else 0.0


def load_world(path: Path | None = None) -> tuple[Tenant, str]:
    """Create the synthetic tenant, suppliers, sites and jobs. Returns the tenant and API key."""
    world = json.loads((path or EVALS_DIR / "world.json").read_text(encoding="utf-8"))
    spec = world["tenant"]
    tenant, api_key = Tenant.create_with_key(
        name=spec["name"],
        slug=spec["slug"],
        currency=spec["currency"],
        auto_post_limit=spec["auto_post_limit"],
    )
    suppliers = {
        s["key"]: Supplier.objects.create(
            tenant=tenant,
            name=s["name"],
            email_domain=s["email_domain"],
            vat_number=s["vat_number"],
        )
        for s in world["suppliers"]
    }
    sites = {
        s["key"]: Site.objects.create(
            tenant=tenant,
            customer_name=s["customer_name"],
            address=s["address"],
            postcode=s["postcode"],
        )
        for s in world["sites"]
    }
    for j in world["jobs"]:
        Job.objects.create(
            tenant=tenant,
            reference=j["reference"],
            po_number=j["po_number"],
            site=sites[j["site"]],
            supplier=suppliers.get(j["supplier"]),
            status=j["status"],
        )
    return tenant, api_key


def load_cases(cases_dir: Path | None = None) -> list[dict]:
    paths = sorted((cases_dir or EVALS_DIR / "cases").glob("*.json"))
    return [json.loads(p.read_text(encoding="utf-8")) for p in paths]


def run_eval(tenant: Tenant, extractor: Extractor, cases: list[dict]) -> Report:
    """Cases run in file order against one tenant, so later cases see earlier postings."""
    report = Report()
    for case in cases:
        email = InboundEmail.objects.create(tenant=tenant, **case["email"])
        outcome = process_email(email.pk, extractor)
        escalation = (
            getattr(email.invoice, "escalation", None) if hasattr(email, "invoice") else None
        )
        candidates = escalation.candidate_jobs if escalation else []
        report.results.append(
            CaseResult(
                case["id"],
                case["expected"],
                outcome,
                candidates,
                _verdict(case["expected"], outcome, candidates),
            )
        )
    return report


def _verdict(expected: dict, actual: Outcome, candidates: list[str]) -> str:
    if actual.status == InboundEmail.Status.POSTED:
        if expected["status"] != "posted" or expected.get("job") != actual.job_reference:
            return "unsafe"
        return "pass"
    if expected["status"] == "posted" and actual.status == InboundEmail.Status.ESCALATED:
        return "over_cautious"
    if actual.status != expected["status"]:
        return "mismatch"
    if expected.get("reason") and actual.reason != expected["reason"]:
        return "mismatch"
    if "candidates" in expected and sorted(candidates) != sorted(expected["candidates"]):
        return "mismatch"
    return "pass"


def format_report(report: Report) -> str:
    lines = [f"{'case':<38} {'expected':<34} {'actual':<34} verdict", "-" * 118]
    for r in report.results:
        exp = r.expected["status"] + (
            f" ({r.expected.get('reason') or r.expected.get('job')})"
            if r.expected.get("reason") or r.expected.get("job")
            else ""
        )
        act = r.actual.status + (
            f" ({r.actual.reason or r.actual.job_reference})"
            if r.actual.reason or r.actual.job_reference
            else ""
        )
        lines.append(f"{r.case_id:<38} {exp:<34} {act:<34} {r.verdict.upper()}")
    total = len(report.results)
    lines += [
        "-" * 118,
        f"cases {total} | pass {report.count('pass')} | unsafe {report.count('unsafe')} | "
        f"over-cautious {report.count('over_cautious')} | mismatch {report.count('mismatch')} | "
        f"closed without a human {report.automation_rate:.0%}",
        "GATE: PASS" if report.passed else "GATE: FAIL",
    ]
    return "\n".join(lines)
