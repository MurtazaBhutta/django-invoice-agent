# 0004: CI replays labelled extractions; the live model is evaluated on demand

**Status:** accepted

## Context

The eval gate has to be a required check on every pull request, including PRs from forks, where
there are no secrets. It also has to be deterministic: a gate that flakes gets ignored, and a gate
that is ignored is no gate.

## Decision

Each case in `evals/cases/` holds the email, the hand-labelled extraction it should produce, and
the expected outcome. `FixtureExtractor` replays the labelled extraction, so CI tests the whole
pipeline (claim, decide, post or escalate, audit) deterministically and for free. The same
fixtures drive the test suite and the Docker demo.

`ClaudeExtractor` and `AzureOpenAIExtractor` are each tested separately against a fake client for
what can be tested without the network: the request shape (email in the user turn, never the
system prompt; the schema passed as the structured-output format), refusal and truncation handling
(both escalate) and error classification (429, 5xx and connection errors are transient; 400 is
not).

`manage.py evaluate --extractor claude` (or `azure_openai`) runs the same cases through the live
model. That run measures *reading* accuracy, the part the fixtures assume.

## Consequences

- The CI gate guards the **decision logic** against regressions. `test_gate_fails_when_a_safety_check_is_removed`
  proves it can go red: delete one check and three cases become unsafe postings.
- The CI gate does **not** measure model accuracy. Run the live eval before changing the prompt
  or the model, and record the result in the PR.
- Because the fixtures are hand-labelled, a 22/22 fixture result shows that the rules do what
  the labels say. It is not a claim about production accuracy.
