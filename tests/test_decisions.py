"""The deterministic rules, tested directly."""

from decimal import Decimal

import pytest

from invoices.decisions import Amounts, Escalate, match_job, parse_amounts
from invoices.extraction import ExtractedInvoice
from invoices.models import EscalationReason, Supplier, reference_key


def invoice(**fields) -> ExtractedInvoice:
    base = dict(
        is_invoice=True,
        supplier_name=None,
        supplier_vat_number=None,
        invoice_number="INV-1",
        invoice_date=None,
        po_number=None,
        job_reference=None,
        site_postcode=None,
        currency="GBP",
        net_total="100.00",
        vat_total="20.00",
        gross_total="120.00",
        lines=[],
    )
    base.update(fields)
    return ExtractedInvoice.model_validate(base)


class TestAmounts:
    def test_consistent_totals_parse_to_decimals(self):
        assert parse_amounts(invoice()) == Amounts(
            Decimal("100.00"), Decimal("20.00"), Decimal("120.00")
        )

    def test_one_penny_rounding_is_tolerated(self):
        assert isinstance(parse_amounts(invoice(gross_total="120.01")), Amounts)

    def test_two_pence_is_not(self):
        result = parse_amounts(invoice(gross_total="120.02"))
        assert isinstance(result, Escalate)
        assert result.reason == EscalationReason.ARITHMETIC_MISMATCH

    def test_missing_vat_means_zero_rated(self):
        assert parse_amounts(invoice(vat_total=None, gross_total="100.00")).vat == 0

    def test_lines_must_sum_to_net(self):
        result = parse_amounts(
            invoice(
                lines=[
                    {"description": "a", "amount": "60.00"},
                    {"description": "b", "amount": "30.00"},
                ]
            )
        )
        assert result.reason == EscalationReason.ARITHMETIC_MISMATCH
        assert "90.00" in result.detail

    def test_lines_without_amounts_are_not_summed(self):
        assert isinstance(
            parse_amounts(invoice(lines=[{"description": "see attached", "amount": None}])), Amounts
        )

    @pytest.mark.parametrize("field", ["invoice_number", "net_total", "gross_total"])
    def test_required_fields(self, field):
        result = parse_amounts(invoice(**{field: None}))
        assert result.reason == EscalationReason.MISSING_FIELDS

    def test_unparseable_amount_is_an_extraction_failure(self):
        result = parse_amounts(invoice(net_total="1,200.00"))
        assert result.reason == EscalationReason.EXTRACTION_FAILED

    def test_negative_gross_is_a_credit_note(self):
        result = parse_amounts(invoice(net_total="-100", vat_total="-20", gross_total="-120"))
        assert result.reason == EscalationReason.CREDIT_NOTE


class TestReferenceKey:
    @pytest.mark.parametrize(
        "raw", ["4500-0012", "PO 4500 0012", "po4500-0012", "PO-4500/0012", " 45000012 "]
    )
    def test_po_spellings_collapse_to_one_key(self, raw):
        assert reference_key(raw, strip_prefix="PO") == "45000012"

    def test_prefix_is_only_stripped_before_digits(self):
        # "POOL-1" is a reference that happens to start with PO, not a PO prefix.
        assert reference_key("POOL-1", strip_prefix="PO") == "POOL1"

    def test_empty_and_punctuation_only(self):
        assert reference_key(None) == ""
        assert reference_key(" - / ") == ""


class TestJobMatching:
    def test_punctuation_only_po_is_not_a_wildcard(self, tenant):
        # J-1003 has no PO. A PO that normalises to "" must not match every job without one.
        supplier = Supplier.objects.get(tenant=tenant, email_domain="brightline-electrical.co.uk")
        result = match_job(tenant, supplier, invoice(po_number="-", site_postcode="M3 5FS"))
        assert isinstance(result, Escalate)
        assert result.reason == EscalationReason.NO_STRONG_REFERENCE
        assert result.candidates == ["J-1003"]

    def test_unknown_reference_names_the_other_candidate(self, tenant):
        supplier = Supplier.objects.get(tenant=tenant, email_domain="brightline-electrical.co.uk")
        result = match_job(tenant, supplier, invoice(po_number="4500-0012", job_reference="J-9999"))
        assert result.reason == EscalationReason.NO_MATCHING_JOB
        assert result.candidates == ["J-1001"]

    def test_match_reports_which_references_agreed(self, tenant):
        supplier = Supplier.objects.get(tenant=tenant, email_domain="brightline-electrical.co.uk")
        job, strategy = match_job(
            tenant, supplier, invoice(po_number="4500-0012", job_reference="j 1001")
        )
        assert job.reference == "J-1001"
        assert strategy == "po+job_reference"
