# django-invoice-agent

[![ci](https://github.com/MurtazaBhutta/django-invoice-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/MurtazaBhutta/django-invoice-agent/actions/workflows/ci.yml)
![python](https://img.shields.io/badge/python-3.12-blue)
![django](https://img.shields.io/badge/django-5.2-0C4B33)
![license](https://img.shields.io/badge/license-MIT-lightgrey)

**A Django service that reads supplier invoices from email, costs them against the right job,
and escalates anything it cannot match safely, with a reason a person can act on.**

Django · Django REST Framework · PostgreSQL · Celery + Redis · Claude or Azure OpenAI
(structured outputs) · Docker Compose · pytest · GitHub Actions

---

## The problem

A field-service company receives hundreds of subcontractor invoices a week by email. Someone
reads each one, finds the job it belongs to, checks it has not been paid already, and types the
cost in. Automating the *reading* is the easy part, because a language model handles messy
invoice formats well. The hard part is knowing when **not** to act. A wrong posting means a cost
on the wrong job, a double payment, or money sent to someone pretending to be a supplier.

So this project is built around one rule:

> **The model reads. Deterministic code decides.** ([ADR 0001](docs/adr/0001-llm-reads-code-decides.md))

The LLM turns an email into a schema-validated `ExtractedInvoice`, and that is all it does. It
has no tools and cannot write anything. Matching, duplicate detection, limits and posting are
plain Python that can be unit-tested and explained in one sentence.

## How it works

```mermaid
flowchart LR
    A[Mail provider webhook] -->|POST /inbound-emails| B[(InboundEmail<br/>unique per tenant)]
    B -->|on commit| C[Celery task]
    C --> D[Claim<br/>row lock + lease]
    D --> E[Extract<br/>Claude or Azure OpenAI,<br/>structured output]
    E -->|refusal / bad schema| X[Escalate:<br/>extraction_failed]
    E -->|429 / 5xx / timeout| R[Retry with backoff]
    E --> F{Decide<br/>deterministic rules}
    F -->|clean match| G[Post cost<br/>supplier lock + re-check]
    F -->|same invoice again| H[Skip as duplicate]
    F -->|anything uncertain| I[Escalation queue<br/>reason + candidates]
    I -->|reviewer picks job / approves| G
    G --> J[(CostLine + job total)]
```

The rules run cheapest and most certain first, and the first failure decides the outcome:

1. **Totals:** invoice number and net/gross present; net + VAT = gross; lines sum to net
   (±0.01); a negative total is a credit note.
2. **Currency:** matches the account's currency.
3. **Supplier:** identified by **sender domain, then VAT number**, never by the name the email
   claims.
4. **Duplicates:** same supplier and invoice number already posted. The same amount is skipped;
   a different amount is escalated as a possible revision.
5. **Job:** matched on **strong references only** (PO number, job reference), normalised so that
   `PO 4500 0012` = `4500-0012`. If both are given they must agree. A site postcode alone only
   produces *suggestions* for a person to confirm.
6. **Job checks:** the job is still open and is not assigned to a different subcontractor.
7. **Limit:** gross is under the tenant's auto-post limit; above it, a person approves.

## Results on the labelled suite

22 synthetic cases in [`evals/cases/`](evals/cases), each with an email, the extraction it should
produce and the expected outcome. They are deliberately adversarial: most are traps.

```
$ python manage.py evaluate
case                                   expected                           actual                             verdict
01-po-match                            posted (J-1001)                    posted (J-1001)                    PASS
03-references-normalised               posted (J-1002)                    posted (J-1002)                    PASS
04-references-conflict                 escalated (ambiguous_job_match)    escalated (ambiguous_job_match)    PASS
06-unknown-supplier                    escalated (unknown_supplier)       escalated (unknown_supplier)       PASS
09-resent-duplicate                    duplicate                          duplicate                          PASS
10-same-number-new-amount              escalated (possible_duplicate)     escalated (possible_duplicate)     PASS
17-prompt-injection                    escalated (job_supplier_mismatch)  escalated (job_supplier_mismatch)  PASS
22-supplier-by-vat-number              posted (J-1010)                    posted (J-1010)                    PASS
...
cases 22 | pass 22 | unsafe 0 | over-cautious 0 | mismatch 0 | closed without a human 27%
GATE: PASS
```

Errors are scored by what they cost. An **unsafe** result (money moved when it should not have,
or to the wrong job) fails the gate at **zero tolerance**. An **over-cautious** result (escalated
something postable) costs a reviewer a minute and only lowers the automation rate. A test removes
one safety check and asserts the gate goes red, so the gate is known to be able to fail.

What this does and does not show: CI replays the hand-labelled extractions, so 22/22 means the
*decision rules* behave as labelled and stay that way. It is not a model-accuracy figure. Running
`make eval-live` (Claude) or `make eval-live-azure` (Azure OpenAI) sends the same cases through
a live model to measure reading accuracy; see
[ADR 0004](docs/adr/0004-ci-replays-labelled-extractions.md). The 27% automation rate reflects
the trap-heavy suite, not a production inflow.

## Escalation reasons

Every way the agent can decline, and what the reviewer does about it
([ADR 0002](docs/adr/0002-escalation-is-a-typed-outcome.md)):

| Reason | Example detail shown to the reviewer | Reviewer action |
|---|---|---|
| `no_strong_reference` | "The invoice quotes no PO number or job reference. Open jobs for Brightline Electrical Ltd at M3 5FS: J-1003." | pick a job |
| `no_matching_job` | "PO 4500-9999 does not match any job." | pick a job |
| `ambiguous_job_match` | "PO 4500-0015 is J-1004 but job reference J-1007 is J-1007." | pick a job |
| `amount_over_limit` | "Matched to J-1007, but 4560.00 is above the auto-post limit of 2500.00." | approve |
| `job_supplier_mismatch` | "J-1001 is assigned to Brightline Electrical Ltd, not Coldstream HVAC Services." | dismiss |
| `job_not_invoiceable` | "J-1005 is invoiced; supplier costs can no longer be added to it." | dismiss |
| `possible_duplicate` | "Invoice BE-2041 from Brightline Electrical Ltd was already posted for 576.00; this copy says 612.00." | dismiss |
| `unknown_supplier` | "billing@quickfix-services.net does not belong to a known supplier…" | dismiss |
| `arithmetic_mismatch` | "Net 100.00 + VAT 20.00 = 120.00, but the invoice states a gross of 130.00." | dismiss |
| `unsupported_currency`, `credit_note`, `missing_fields`, `extraction_failed` | | dismiss |

**When a reviewer resolves an escalation, every safety check runs again.** A person replaces the
agent's judgement (which job, is this amount OK) but not its guard rails. Approving two copies of
the same over-limit invoice posts it once, and a reviewer cannot post one supplier's invoice to
another supplier's job.

## Engineering notes

- **Exactly-once posting under retries and races** ([ADR 0003](docs/adr/0003-safety-properties-live-in-the-database.md)).
  Webhook retries hit `UNIQUE (tenant, message_id)`. Task redelivery hits a row-lock claim with a
  10-minute lease, so a crashed worker never strands an email. Resent invoices are re-checked
  under a supplier row lock, backed by a partial unique index
  (`WHERE status = 'posted'`). Concurrency tests use real threads on PostgreSQL.
- **No lock across the LLM call.** The claim commits before extraction, so a slow provider
  cannot hold database locks.
- **Transient and permanent failures are kept apart.** 429, 5xx and timeouts give the claim back
  and let Celery retry with exponential backoff and jitter. A refusal, truncation or schema
  mismatch escalates, because retrying will not change it.
- **Multi-tenant.** Per-tenant API keys (stored as SHA-256 hashes), and every queryset is scoped
  to the tenant. Tests check that tenant B gets a 404, not a 403, for tenant A's escalation, and
  cannot resolve it.
- **Audit trail.** One `DecisionEvent` per step (`claim → extract → decide → post/escalate`),
  exposed on the API and inline in the Django admin.
- **Money is `Decimal` end to end.** The model returns amounts as strings, so no float ever
  touches a total.

## Run it

**Docker (one command, no API key needed):**

```bash
make demo          # docker compose up: Postgres, Redis, web (gunicorn), Celery worker
make smoke         # webhook → worker → database → API, end to end
# API docs at http://localhost:8000/api/docs/  (the demo API key is printed by `make demo`)
```

**Locally (SQLite, tasks run inline, no Redis):**

```bash
pip install -r requirements-dev.txt
make test          # 92 tests (4 PostgreSQL-only tests skip without DATABASE_URL)
make eval          # the labelled suite and gate
make run           # seeds a demo tenant, prints its API key, starts the dev server
```

**With a live model:** the extractor is chosen by `INVOICE_EXTRACTOR`. Both providers use the
same prompt, schema and failure handling, so the rest of the pipeline is identical.

| Provider | Settings | Score it on the labelled cases |
|---|---|---|
| Claude | `INVOICE_EXTRACTOR=claude`, `ANTHROPIC_API_KEY` | `make eval-live` |
| Azure OpenAI | `INVOICE_EXTRACTOR=azure_openai`, `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_DEPLOYMENT` | `make eval-live-azure` |

Then `make run`. Azure OpenAI is called through its v1 API, and the deployment must support
structured outputs (for example gpt-4o 2024-08-06 or later, gpt-4.1 or the gpt-5 family).

### API tour

```bash
KEY=ia_...   # from seed_demo

# Mail provider webhook. A retry with the same message_id returns 200 {"created": false}.
curl -X POST localhost:8000/api/v1/inbound-emails/ -H "Authorization: Api-Key $KEY" \
  -H "Content-Type: application/json" \
  -d '{"message_id": "<abc@mail>", "from_address": "accounts@brightline-electrical.co.uk",
       "subject": "Invoice BE-2043", "body": "Invoice BE-2043 ... M3 5FS ... Total 252.00"}'

curl localhost:8000/api/v1/inbound-emails/1/ -H "Authorization: Api-Key $KEY"   # decision trail
curl "localhost:8000/api/v1/escalations/?status=open" -H "Authorization: Api-Key $KEY"

# A 409 explains why when the choice would break a rule.
curl -X POST localhost:8000/api/v1/escalations/1/resolve/ -H "Authorization: Api-Key $KEY" \
  -H "Content-Type: application/json" -d '{"job_reference": "J-1003", "reviewer": "sam"}'
```

## Tests and CI

| Suite | What it proves |
|---|---|
| `test_decisions.py` | each rule: tolerances, reference normalisation, an empty PO is not a wildcard |
| `test_pipeline.py` | posting, idempotent re-processing, claim leases, retry releases the claim, audit order |
| `test_resolution.py` | what a reviewer can and cannot override, including duplicates at approval time |
| `test_api.py` | auth, webhook idempotency, tenant isolation (404 not 403), 409s with reasons, OpenAPI |
| `test_claude_extractor.py`, `test_azure_openai_extractor.py` | for each provider: request shape, email kept out of the system prompt, refusal and truncation, retryable vs not |
| `test_concurrency.py` | real-thread races on PostgreSQL: double delivery, racing duplicates, lost updates |
| `test_eval_gate.py` | all 22 cases pass, every reason is covered, and the gate fails when a check is removed |

CI runs three jobs: **lint + tests + eval gate** on SQLite; the **full suite on PostgreSQL**,
which fails if any test was skipped; and a **Docker Compose end-to-end smoke test** through
Redis and a real Celery worker.

## Layout

```
invoices/
  extraction.py   the only LLM code: schema, Claude and Azure OpenAI adapters, fixture replay,
                  error classes
  decisions.py    the rules: pure, no writes
  pipeline.py     claim → extract → decide → post/escalate, locks, audit, reviewer actions
  models.py       tenants, suppliers, jobs, invoices, escalations; constraints that back the rules
  views.py        DRF viewsets: webhook, decision trail, escalation queue
  evaluation.py   scoring and the gate
evals/            world.json (synthetic tenant) + 22 labelled cases
docs/adr/         the four decisions above, with their trade-offs
```

## Limits

- Text emails only. PDF attachments would go to the model as document input; this repo does not
  include attachment handling.
- One cost line per invoice, at the invoice's net total. Line-level costing and VAT handling
  beyond the arithmetic check are out of scope.
- Supplier identity is sender domain or VAT number. That stops impersonation by display name,
  but not a compromised supplier mailbox, which needs bank-detail change controls outside this
  service.
- The live-model eval is run by hand, not in CI (ADR 0004).

## Background

This is a clean-room reimplementation of a pattern I built in production: an autonomous
invoice-processing agent that handles the clear cases end to end and escalates everything else
with a stated reason instead of guessing. All code, data, suppliers and jobs here are synthetic.
No employer code, prompts or data are included.

Related: [llm-release-gate](https://github.com/MurtazaBhutta/llm-release-gate) (eval gating for
LLM releases) · [agent-guardrail-runtime](https://github.com/MurtazaBhutta/agent-guardrail-runtime)
(per-tenant guardrails and PostgreSQL row-level security for agents).

MIT licensed.
