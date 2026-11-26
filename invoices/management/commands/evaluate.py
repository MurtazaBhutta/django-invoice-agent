import json
import logging
import sys

from django.core.management.base import BaseCommand
from django.db import transaction

from invoices.evaluation import format_report, load_cases, load_world, run_eval
from invoices.extraction import AzureOpenAIExtractor, ClaudeExtractor, FixtureExtractor

EXTRACTORS = {
    "fixture": FixtureExtractor,
    "claude": ClaudeExtractor,
    "azure_openai": AzureOpenAIExtractor,
}


class _Rollback(Exception):
    pass


class Command(BaseCommand):
    help = "Run the labelled cases through the pipeline and gate on the result (exit 1 on fail)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--extractor",
            choices=list(EXTRACTORS),
            default="fixture",
            help=(
                "fixture: replay labelled extractions (CI). claude, azure_openai: call that "
                "provider's live model."
            ),
        )
        parser.add_argument(
            "--json", dest="as_json", action="store_true", help="print a machine-readable summary"
        )

    def handle(self, *args, extractor, as_json: bool, **options):
        logging.getLogger("invoices").setLevel(logging.WARNING)  # the table is the output
        chosen = EXTRACTORS[extractor]()
        report = None
        try:
            # Everything runs in one transaction that is rolled back, so the eval never leaves
            # data behind, whatever database it is pointed at.
            with transaction.atomic():
                tenant, _ = load_world()
                report = run_eval(tenant, chosen, load_cases())
                raise _Rollback
        except _Rollback:
            pass

        if as_json:
            self.stdout.write(_dumps(report))
        else:
            self.stdout.write(format_report(report))
        if not report.passed:
            sys.exit(1)


def _dumps(report) -> str:
    return json.dumps(
        {
            "cases": len(report.results),
            "pass": report.count("pass"),
            "unsafe": report.count("unsafe"),
            "over_cautious": report.count("over_cautious"),
            "mismatch": report.count("mismatch"),
            "automation_rate": round(report.automation_rate, 3),
            "passed": report.passed,
        },
        indent=2,
    )
