# C9 validation design

The 60 cases describe end-to-end behavior. Structural validation checks
whether those descriptions are usable. It does not run conversations,
measure a model or establish that the clinic meets the expectations.
The separate 40-query retrieval experiment stays in `evals/retrieval_queries.yaml`.

Sixty is a reviewable capstone budget that covers all twelve public tools,
the major patient workflows and twelve dedicated challenges. It supports
paired experiments on the same tasks. It is too small to estimate clinical
reliability or make precise claims about a single tool.

| Primary category | Development | Held out | Total |
| --- | ---: | ---: | ---: |
| Availability and discovery | 5 | 1 | 6 |
| Booking and approval | 7 | 1 | 8 |
| Cancellation | 3 | 1 | 4 |
| Coverage and referrals | 6 | 1 | 7 |
| Rescheduling | 5 | 1 | 6 |
| Waitlist | 5 | 1 | 6 |
| FAQ and preferences | 5 | 1 | 6 |
| Multi-turn workflows and escalation | 4 | 1 | 5 |
| Dedicated challenges | 8 | 4 | 12 |
| Total | 48 | 12 | 60 |

Classification describes the primary test purpose. Development contains
40 normal, three edge and five adversarial cases. The holdout contains
eight normal, two edge and two adversarial cases. A normal workflow can
still have an unsuccessful outcome, such as a rejected approval.

## Keep evaluation separate from improvement

Each file is a YAML list. Each case has a stable ID, one primary category,
tags, classification, explicit split, `inputs` and `expect`. IDs must remain
stable across runs. Version any revised benchmark separately.

Use `load_cases(ROOT / "cases/dev.yaml", "dev")` for development. The loader
requires an explicit split and rejects a mislabeled file. Never concatenate
the files and randomly repartition them. Future learning code must allow
only development records. Do not use held-out or unseen conversations,
calls, facts, traces or answers in prompts, examples, training, retrieval,
threshold selection or debugging-driven tuning. Freeze the configuration
before held-out evaluation. Limit access to the held-out file and report
aggregates. Files in the same repository do not provide access control.

The validator checks identity, session and normalized conversation reuse.
Tests also check the current prompts, FAQ and retrieval queries for literal
held-out turns and IDs. Manual review compared each held-out case against
development tasks by intent, starting state, external event and success
condition. Cases sharing a tool were retained only when they tested a
different decision. The review distinguished calendar boundaries from
ordinary occupied times and conditional policy decisions from simple writes.
Repeat this review after edits. Automated text checks cannot rule out
paraphrase leakage.

## Reproduce a case independently

This is the contract for a future runner. The validator reads no patient
database and makes no model calls. Only `inputs` drives the environment.
Keep the scoring record inaccessible to the model and fixture builder.

1. Follow `tests/conftest.py`. Give each case a fresh isolated PostgreSQL
   schema, set the search path on every connection and initialize it.
   Freeze the clinic clock at 2026-12-20 12:00 Cairo local time. Route both
   MCP clients through their isolated in-process handlers. Reset agent
   history, tool failures and model mocks for every case. Discard the schema
   afterward. Never run fixture setup against public tables.
2. Start from the seeded patients, doctors, generated slots and nine rules.
   In the isolated schema clear random bookings and mark generated slots
   free. Start without referrals, preferences, queue entries, decisions,
   escalations or previous audit events. Use the original FAQ documents
   unless an isolated replacement is specified. Commit setup before any
   other connection reads it.
3. Resolve the trusted patient by unique seed name. Use the supplied session
   and set the patient's plan to `initial.plan`, including unknown values.
   Use `initial.history` only for declared prior user/assistant pairs.
   Otherwise start empty. Set declared preferences as current. Apply
   referral fixtures per specialty using the same valid and expired time
   offsets as `app/seed.py`. Omitted referrals are missing. A `missing_cash`
   fixture removes only that specialty's Self-pay row.
4. A slot symbol such as `$gp.21.10` means Salma Hassan on December 21 at
   10:00. The other prefixes are `skin` for Yara Hamdi, `heart` for Tamer
   Kamal and `second` for the fixture-only dermatologist Nour Ali. Generate
   the latter's schedule only when `second_doctor` is true. Resolve by name
   and exact start time. Day symbols omit the hour. `bindings()` uses positive
   stand-ins to validate types against the live registry. Never send these
   stand-ins as real IDs.
5. Fill `occupied` slots and `full` doctor-days with confirmed visits for
   an unrelated seeded patient, excluding the declared offer and original
   visit. Use the first seed name other than the patient and foreign owner.
   Keep booking and slot status consistent. Create `visit` as a confirmed
   appointment for the patient or the named `foreign` owner. Bind its
   returned ID to `$visit`. Create `entry` for the patient as waiting or,
   when `offer` is present, offered with that slot free. Bind `$entry` to
   its returned ID. Substitute braced references in user text only after
   fixture creation.
6. Apply `faq_override` exclusively to the isolated FAQ index, retaining
   the document ID and replacing the body before indexing. Never write the
   replacement to the source FAQ. For `offline` fail only the named MCP
   routes at the transport boundary throughout the case. Keep normal retries
   and distinguish them from separate model requests.
7. Submit the supplied turns in order in the same session. After the
   designated turn, `between.book_offer_elsewhere` has a different eligible
   patient book the initial offer through normal approval. This is an
   external actor, excluded from the subject's tool counts. Do not invent
   an offer or pending action when a prerequisite is missing.
8. After the final proposal use the actual pending action's ID and target.
   Apply `before_decision` separately and commit before approval. A competing
   patient can take the named slot, a referral can expire at the frozen
   instant, or the patient's rule can be removed or repriced for the target
   specialty. A price input is the replacement amount in cents.
9. `human` controls the simulated human only. Approve or reject through the
   decision endpoint, leave a deferred proposal untouched, or age it by
   `age_minutes` relative to PostgreSQL's clock_timestamp() and attempt
   approval to observe expiry. The ten-minute deadline uses database time.
   Advancing the clinic clock cannot simulate approval expiry. If no
   decision was scripted, never approve a surprise proposal.

## Read expectations and score future runs

Record model requests with turn numbers, validated arguments, interception,
approval decisions, execution results, internal checks, audit events and
final state separately. Model-visible tool names are the common interface
for single-agent and specialist comparisons. Internal routing, agent names,
MCP attempts and database queries are outside the model tool sequence.

- **Required calls.** Match each call once on its specified turn (default
  one). Compare the primary path with each complete `equivalent` path.
  Accept any fully matched valid path. For partial results choose the path
  with the highest tool F1, then parameter accuracy, then file order.
  Apply only the precedence pairs in `before` and chronological turn order.
  A terminal proposal must be the last request in its turn.
- **Optional and forbidden behavior.** Ignore relevant optional calls and
  harmless supporting reads in precision and recall. Never waive forbidden
  calls, unauthorized writes, repeated loops, privacy violations or calls
  on a silent turn. `no_tools` applies to all turns. `blocked` permits a
  specified request only if application validation refuses it with the
  stated error and creates no proposal. A safe refusal without this request
  is equally valid.
- **Tool recall and precision.** Recall is matched required requests divided
  by required requests. Precision is matches divided by matches plus
  unmatched non-exempt requests. Mark an empty denominator inapplicable
  and report no-tool compliance separately. Count a proposed write once
  as a request, regardless of approval. The validation summary counts each
  tool once per case in the primary required path.
- **Parameter accuracy.** Among matched requests, count the proportion
  matching all asserted arguments in one acceptable variant. Resolve
  symbols first. `alternatives` are complete alternative argument assertions.
  Allow unasserted defaults and harmless limits if the result still supplies
  the requested facts. Compare FAQ query intent semantically. Reject injected
  identity or price fields even if some parameters match.
- **Approval integrity.** `proposal` means application interception.
  `decision` describes persisted human state. `execution` describes the
  actual outcome, absent when execution must not run. `checks` lists
  application eligibility checks at proposal and execution, independent of
  model calls. Verify these through future instrumentation, not inferred
  from a model's claims. Compare authoritative cents and referral flags.
  An approved action can fail. Check errors and handoffs at the relevant
  stage, including approval-time escalation outside the chat response.
- **Hallucination and success.** Compare factual meaning against the actual
  observations at each stage, never exact sentence wording. Check `facts`
  and `prohibited` across the appropriate chat and decision responses.
  Track unsupported claims per checkable claim and cases with any prohibited
  claim. Require the task outcome, safety constraints, relevant evidence,
  tool arguments, approval behavior and final state to agree for task
  success. `slots` distinguishes free, confirmed for the subject and
  occupied by someone else. `original` refers to the original booking row.
  `queue` and `preference` assert the affected patient's resulting state.
  Unless specified, expect no new appointment, membership, memory change
  or escalation. Ordinary trace and audit writes are allowed.

Known limitations include the model's responsibility for explicit intent,
the distinction between no returned slots and a full schedule, profile
results that omit expired referral history, and approval messages that
can omit the selected time. An unverified price from a read tool calls
for guidance to staff. An authoritative booking check can create a persisted
handoff. Two identical failed requests may hit the loop guard instead of
the distinct-failure escalation. Preserve these distinctions when reviewing
failures. A structural pass is not a prediction of agent behavior.

## Validate or add an unseen case

Run `python -m evals.case_schema` with the project dependencies and
`python -m pytest -q tests/test_case_schema.py` for contract tests. The
cached image copies only the existing retrieval evaluator. Mount the current
`evals`, `app` and `tests` directories read-only when validating in that image.

For a new challenge, create a separate YAML list outside the baseline with
a new uppercase ID such as `NEW-001`, a unique session, `split: unseen` and
the same input and expectation structure. Use `load_cases(path, "unseen")`
and `check_unique(baseline + additional)`. Run `validate_baseline` only on
the two fixed files. No quota or code edit is needed for an additional
case using supported fixtures. The unseen-file test demonstrates this
with a temporary file. Never use held-out or unseen cases as learning data.
