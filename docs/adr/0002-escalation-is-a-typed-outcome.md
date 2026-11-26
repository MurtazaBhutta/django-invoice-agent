# 0002: Escalation is a typed outcome with a reason, not an error

**Status:** accepted

## Context

Most of the value of an invoice agent is in what it *refuses* to do. When it declines, the
person picking up the work needs to know why, and what to do next, in one line. An exception or a
generic "needs review" flag gives them neither: they have to reopen the email and redo the
analysis the agent already did.

## Decision

`decide()` returns one of three values: `Post`, `Duplicate` or `Escalate`. `Escalate` carries a
reason from a closed enum (`EscalationReason`), a plain-English detail string with the actual
numbers or references involved, and, where the agent narrowed things down, candidate jobs.

Examples of detail strings the reviewer sees:

- "Net 100.00 + VAT 20.00 = 120.00, but the invoice states a gross of 130.00."
- "PO 4500-0015 is J-1004 but job reference J-1007 is J-1007."
- "Matched to J-1007, but 4560.00 is above the auto-post limit of 2500.00. Approve to post."

The reasons split into two groups (`RESOLVABLE_REASONS` in `models.py`):

- **Judgement calls**, such as which job, or whether a large amount is approved. The reviewer
  resolves these through the API by choosing a job.
- **Data problems**, such as unknown supplier, totals that do not add up, currency or credit
  notes. Choosing a job cannot fix these, so the API only lets the reviewer dismiss them with a
  note, after fixing the data at source.

When a reviewer resolves, every safety check runs again: supplier ownership, job state and
duplicates. A human replaces the agent's *judgement*, not its *guard rails*. Approving two copies
of the same over-limit invoice therefore posts it once (`test_resolution_still_refuses_a_duplicate`).

## Consequences

- The escalation queue can be filtered and reported on by reason, which shows where the inflow
  is messy (for example, one supplier who never quotes a PO).
- Adding a rule means adding an enum value, and a test checks that every value has at least one
  labelled eval case.
- A model failure, such as a refusal, truncation or schema mismatch, is also an escalation
  (`extraction_failed`), not a crash. A provider outage is different: it raises
  `TransientExtractionError` and Celery retries with backoff, because nothing is wrong with the
  invoice.
