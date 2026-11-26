"""Turning an email into structured fields. This is the only place a language model is used.

The model's job ends at *reading*. It never chooses a job, approves an amount or posts anything:
those decisions are made by deterministic code in ``pipeline.py`` that can be unit-tested and
explained. See docs/adr/0001-llm-reads-code-decides.md.

Two failure classes are kept apart on purpose:

* ``TransientExtractionError``: rate limit, timeout, 5xx. Nothing is wrong with the invoice, so
  the Celery task retries with backoff.
* ``ExtractionFailed``: the model refused, ran out of tokens or returned something that does not
  fit the schema. Retrying will not help, so the pipeline escalates to a human.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Protocol

import anthropic
from django.conf import settings
from pydantic import BaseModel, Field, ValidationError

PROMPT_PATH = Path(__file__).parent / "prompts" / "extract_v1.md"


class ExtractedLine(BaseModel):
    description: str
    amount: str | None = Field(
        description="Net line amount as a plain decimal string, e.g. '120.00'"
    )


class ExtractedInvoice(BaseModel):
    """What the model is asked to return. Amounts are strings so no float rounding ever happens."""

    is_invoice: bool = Field(
        description="False for statements, remittance advice, quotes, chasers and marketing."
    )
    supplier_name: str | None
    supplier_vat_number: str | None
    invoice_number: str | None
    invoice_date: str | None = Field(description="ISO 8601 date, e.g. '2026-11-03'")
    po_number: str | None = Field(description="Customer purchase order number, exactly as written")
    job_reference: str | None = Field(description="Job reference such as 'J-1001', if quoted")
    site_postcode: str | None
    currency: str | None = Field(description="ISO 4217 code, e.g. 'GBP'")
    net_total: str | None
    vat_total: str | None
    gross_total: str | None
    lines: list[ExtractedLine]


class ExtractionFailed(Exception):
    """The model's output cannot be used. Escalate; do not retry."""


class TransientExtractionError(Exception):
    """The call failed for reasons unrelated to the invoice. Retry later."""


class Extractor(Protocol):
    def extract(self, *, message_id: str, subject: str, body: str) -> ExtractedInvoice: ...


class ClaudeExtractor:
    """Structured extraction with Claude, validated against ``ExtractedInvoice``."""

    def __init__(self, client: anthropic.Anthropic | None = None, model: str | None = None):
        self._client = client or anthropic.Anthropic()
        self._model = model or settings.INVOICE_AGENT_MODEL
        self._system = PROMPT_PATH.read_text(encoding="utf-8")

    def extract(self, *, message_id: str, subject: str, body: str) -> ExtractedInvoice:
        # The email is untrusted input. It goes in a delimited block in the user turn, never in
        # the system prompt, and nothing it says can change what the pipeline does afterwards.
        user_content = f"<email>\n<subject>{subject}</subject>\n<body>\n{body}\n</body>\n</email>"
        try:
            response = self._client.beta.messages.parse(
                model=self._model,
                max_tokens=16000,
                system=self._system,
                messages=[{"role": "user", "content": user_content}],
                output_format=ExtractedInvoice,
                output_config={"effort": "low"},  # reading an invoice is not a reasoning task
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except (anthropic.RateLimitError, anthropic.InternalServerError) as exc:
            raise TransientExtractionError(str(exc)) from exc
        except anthropic.APIConnectionError as exc:  # includes timeouts
            raise TransientExtractionError(str(exc)) from exc
        except ValidationError as exc:
            raise ExtractionFailed(f"output did not match the schema: {exc}") from exc

        # Check why generation stopped before trusting the content.
        if response.stop_reason == "refusal":
            raise ExtractionFailed("model declined to process this email")
        if response.stop_reason == "max_tokens":
            raise ExtractionFailed("output was truncated")
        if response.parsed_output is None:
            raise ExtractionFailed("no structured output returned")
        return response.parsed_output


class FixtureExtractor:
    """Replays hand-labelled extractions from ``evals/cases``, keyed by message id.

    Used by the test suite, the eval gate in CI and the Docker demo, so none of them need an API
    key or spend money, and all of them are deterministic. See docs/adr/0004.
    """

    def __init__(self, cases_dir: Path | None = None):
        self._cases_dir = Path(cases_dir or settings.INVOICE_FIXTURE_DIR)

    def extract(self, *, message_id: str, subject: str, body: str) -> ExtractedInvoice:
        fixtures = _load_fixtures(str(self._cases_dir))
        if message_id not in fixtures:
            raise ExtractionFailed(f"no recorded extraction for message {message_id!r}")
        payload = fixtures[message_id]
        if payload is None:  # a case that simulates the model returning unusable output
            raise ExtractionFailed("model returned unusable output (recorded failure)")
        return ExtractedInvoice.model_validate(payload)


@lru_cache(maxsize=4)
def _load_fixtures(cases_dir: str) -> dict[str, dict | None]:
    fixtures: dict[str, dict | None] = {}
    for path in sorted(Path(cases_dir).glob("*.json")):
        case = json.loads(path.read_text(encoding="utf-8"))
        fixtures[case["email"]["message_id"]] = case["extraction"]
    return fixtures


def get_extractor() -> Extractor:
    if settings.INVOICE_EXTRACTOR == "claude":
        return ClaudeExtractor()
    if settings.INVOICE_EXTRACTOR == "fixture":
        return FixtureExtractor()
    raise ValueError(f"unknown INVOICE_EXTRACTOR {settings.INVOICE_EXTRACTOR!r}")
