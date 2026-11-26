"""Races that only a real database can show. Skipped on SQLite; CI runs them on PostgreSQL and
fails the build if they were skipped."""

import threading

import pytest
from django.db import connection

from invoices.evaluation import load_world
from invoices.extraction import FixtureExtractor
from invoices.models import CostLine, InboundEmail, Job
from invoices.pipeline import process_email

pytestmark = [pytest.mark.postgres, pytest.mark.django_db(transaction=True)]


def run_in_threads(*targets):
    results, errors = [None] * len(targets), []

    def wrap(i, fn):
        try:
            results[i] = fn()
        except Exception as exc:  # surface thread failures in the test, not as silent passes
            errors.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=wrap, args=(i, fn)) for i, fn in enumerate(targets)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors, errors
    return results


class BarrierExtractor(FixtureExtractor):
    """Holds every caller at the model call until all have arrived, so they decide together."""

    def __init__(self, parties: int):
        super().__init__()
        self.barrier = threading.Barrier(parties, timeout=10)

    def extract(self, **kwargs):
        self.barrier.wait()
        return super().extract(**kwargs)


def test_same_email_delivered_twice_concurrently_posts_once(cases):
    tenant, _ = load_world()
    email = InboundEmail.objects.create(tenant=tenant, **cases["01-po-match"]["email"])
    extractor = FixtureExtractor()

    outcomes = run_in_threads(*[lambda: process_email(email.pk, extractor)] * 4)

    # Losers of the claim report whatever state the winner had reached; none of them post.
    assert {o.status for o in outcomes} <= {"posted", "processing"}
    assert CostLine.objects.count() == 1
    assert email.events.filter(step="claim").count() == 1


def test_two_copies_of_one_invoice_racing_post_once(cases):
    """Both copies pass the unlocked duplicate check at the same moment. The supplier row lock
    in _post serialises them, and the second sees the first's posting."""
    tenant, _ = load_world()
    first = InboundEmail.objects.create(tenant=tenant, **cases["01-po-match"]["email"])
    second = InboundEmail.objects.create(tenant=tenant, **cases["09-resent-duplicate"]["email"])
    extractor = BarrierExtractor(parties=2)

    outcomes = run_in_threads(
        lambda: process_email(first.pk, extractor), lambda: process_email(second.pk, extractor)
    )

    assert sorted(o.status for o in outcomes) == ["duplicate", "posted"]
    assert CostLine.objects.count() == 1
    assert str(Job.objects.get(reference="J-1001").cost_total) == "480.00"


def test_concurrent_postings_to_one_job_both_land(cases):
    """Different invoices for the same job must not lose an update to cost_total."""
    tenant, _ = load_world()
    a = InboundEmail.objects.create(tenant=tenant, **cases["02-job-reference-match"]["email"])
    b = InboundEmail.objects.create(tenant=tenant, **cases["22-supplier-by-vat-number"]["email"])
    extractor = BarrierExtractor(parties=2)

    outcomes = run_in_threads(
        lambda: process_email(a.pk, extractor), lambda: process_email(b.pk, extractor)
    )

    assert [o.status for o in outcomes] == ["posted", "posted"]
    assert str(Job.objects.get(reference="J-1010").cost_total) == "430.00"  # 250 + 180


def test_partial_unique_constraint_is_the_backstop():
    """Even with the application checks bypassed, the database refuses a second posting."""
    from django.db import IntegrityError, transaction

    from invoices.models import Invoice, Supplier

    tenant, _ = load_world()
    supplier = Supplier.objects.filter(tenant=tenant).first()
    for n in range(2):
        email = InboundEmail.objects.create(
            tenant=tenant, message_id=f"m{n}", from_address="a@b.co", body="x"
        )
        invoice = Invoice.objects.create(
            tenant=tenant, email=email, supplier=supplier, invoice_number="DUP-1", extracted={}
        )
        invoice.status = Invoice.Status.POSTED
        if n == 0:
            invoice.save()
        else:
            with pytest.raises(IntegrityError), transaction.atomic():
                invoice.save()
