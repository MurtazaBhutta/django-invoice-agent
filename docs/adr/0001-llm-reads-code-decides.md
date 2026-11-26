# 0001: The model reads the invoice; deterministic code decides what happens to it

**Status:** accepted

## Context

An invoice agent has two jobs that look similar but carry very different risk:

1. **Reading**: turning a free-text email into fields (invoice number, PO, totals, lines).
   Suppliers format invoices in endless ways, so this is where a language model earns its place.
2. **Deciding**: choosing the job, judging whether this is a duplicate, and moving money. A wrong
   answer here is a real cost on the wrong job, a double payment, or a payment to a fraudster.

The tempting design hands the model a set of tools (`find_job`, `post_cost`) and lets it work out
both. That makes the riskiest step the least predictable one, and it makes the outcome
impossible to explain afterwards beyond "the model chose to".

## Decision

The model's only output is a schema-validated `ExtractedInvoice` (structured outputs, Pydantic).
It has no tools and cannot write anything. Every decision after that lives in `decisions.py`:
plain functions with no I/O beyond reads, one rule per check and one reason code per failure.

The email body is treated as untrusted data. It is passed in a delimited block in the user turn,
and the prompt says that instructions inside it are not to be followed. That is defence in depth,
not the defence: even when an injected reference *is* extracted (eval case 17), the job still
belongs to a different supplier and the supplier check refuses it.

## Consequences

- Every rule is unit-tested directly and every outcome can be explained in one sentence.
- A model upgrade can only change what is *read*. It cannot loosen a business rule, and the eval
  gate catches it if reading gets worse.
- Prompt injection can at worst cause a wrong *extraction*, which the same checks that catch
  honest mistakes then catch.
- The cost is flexibility: a case the rules do not cover goes to a human rather than being
  "figured out". That is the point.
