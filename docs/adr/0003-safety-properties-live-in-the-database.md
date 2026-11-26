# 0003: Idempotency and "post at most once" are enforced in PostgreSQL, not just in Python

**Status:** accepted

## Context

Duplicates reach this service three ways:

1. The mail provider **retries the webhook** (same message id).
2. Celery **redelivers a task** (`acks_late`, worker restart), or two workers pick up one email.
3. The supplier **sends the invoice again** as a new email ("FW: resending in case it was missed").

An application-level check ("has this been posted?") followed by a write is a race in each case.
Two workers can both see "not posted" and both post.

## Decision

Each path has a database-enforced guarantee, with the application check in front of it so the
normal path never hits an error:

| Path | Application check | Database guarantee |
|---|---|---|
| Webhook retry | `get` after `IntegrityError` → `200 {"created": false}` | `UNIQUE (tenant, message_id)` on `InboundEmail` |
| Task redelivery | claim = `SELECT … FOR UPDATE` + status change; a claim expires after 10 min | row lock; `CostLine.invoice` is one-to-one |
| Resent invoice | duplicate check, repeated under a **supplier row lock** before posting | partial `UNIQUE (tenant, supplier, invoice_number) WHERE status = 'posted'` |

Other choices that follow from the same thinking:

- **No lock is held across the model call.** The claim commits before extraction starts.
  Holding a row lock across a network call of unknown length is how a slow provider turns into a
  database outage.
- **Job totals use `F()` updates**, so two invoices for one job cannot lose an update.
- **Locks are narrowed with `of=("self",)`**, so claiming an email does not also lock its tenant
  row and serialise unrelated work.

## Consequences

- `tests/test_concurrency.py` exercises each race with real threads against PostgreSQL, using a
  barrier so both workers pass the unlocked check at the same moment. These tests are skipped on
  SQLite, and the CI job that runs them **fails if any test was skipped**. A missing database
  must not turn a race test into a green tick.
- The partial unique index has its own test with the application checks bypassed, to prove the
  backstop exists rather than assume it.
