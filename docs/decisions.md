# Clinic database decisions

## 1. Use PostgreSQL over SQLite

The planned simulation has 350 sessions that may try to book at the same time.
SQLite permits only one writer at a time. PostgreSQL can handle concurrent
writes to different rows. A transaction can reserve a slot and create its
booking atomically, so both changes succeed or both roll back. A unique index
prevents two confirmed bookings for one slot. PostgreSQL roles will let us
grant the API only the permissions it needs later.

## 2. Start with 20 patients, 3 doctors and 105 slots

Twenty fictional patients and three specialties provide variety while keeping
the records small enough to check by hand. Each doctor has seven slots per
working day for five days. With 21 slots already booked, 84 remain available.
That scarcity helps create booking conflicts in the simulation.

## 3. Use psycopg directly

Plain SQL keeps the tables, constraints and queries visible in the code.
Skipping an ORM leaves fewer layers to understand when tracing a booking
from Python to PostgreSQL.

## 4. Fill missing slots at API startup

After seeding, reuse the clinic schedule to add free slots for the next five
working days. PostgreSQL skips existing doctor and time pairs, preserving
bookings and past slots. This keeps setup simple, but the calendar advances
only when the API starts.

## 5. Start with four booking tools

Checking availability and listing my bookings cover the two reads. Booking
and cancelling cover the two writes. Listing bookings lets a patient choose
by doctor and time without having to remember a booking ID.

## 6. Limit database waits and retries

A five-second PostgreSQL statement timeout limits how long a query can wait
on a busy slot. Two retries after short pauses give temporary failures time
to clear. A statement can run three times, so the entire call can take longer
than five seconds. Invalid arguments and booking conflicts fail immediately.

## 7. Take patient identity from the session

The system supplies the patient ID separately. No tool schema accepts it,
and validation rejects extra arguments. This prevents a prompt from switching
the patient whose appointments a tool can read or change.

## 8. Stop after eight model calls

Eight steps allow several lookups and a final answer while bounding the cost
of a confused agent. Repeated identical tool calls stop the loop sooner.

## 9. Limit context

Keep the system prompt and the last 12 messages so recent choices remain
available without resending an entire conversation. Cap each tool result at
1,500 characters so long slot lists cannot dominate the prompt. Later rows
may be cut off, so a narrower search may be needed.

## 10. Version the system prompt

A named prompt file makes the instructions used in an experiment easy to
identify and compare. Insert clinic time at runtime so relative dates stay current.

## 11. Use Cerebras Chat Completions

Both configured models support tool calls through the OpenAI Python client.
Keeping the provider format in one wrapper lets the booking tools stay independent.

## 12. Limit requests per model

The models have separate request allowances. A rolling minute per model
reduces rejected requests and counts retries without delaying the other model.

## 13. Check spending and cap output

Check the recorded cost across sessions before each request. Cap completion
tokens to bound the cost of a single answer, including reasoning. The check
cannot reserve money for calls already in flight, so final spending can exceed
the threshold.

## 14. Require patient approval for all booking changes

Booking reserves a scarce slot. Cancelling releases it to another patient,
so the original appointment may be impossible to recover. Every autonomy
setting requires the patient to confirm either change. Only the approval
handler supplies the locked database transaction to the tool dispatcher.
An approval records consent even if the slot has since been taken. The tool
result records whether the change succeeded.

## 15. Expire proposals after ten minutes

Ten minutes gives patients time to review a proposal while limiting stale
decisions. A proposal does not hold a slot. The first decision attempt by the
owner after expiry marks it expired and logs the event once. A row lock
prevents simultaneous decisions from processing the same proposal twice.

## 16. Keep the audit log append-only

PostgreSQL triggers reject UPDATE, DELETE and TRUNCATE even if application
code issues those commands by mistake. They protect against application bugs.
The database owner can disable or remove them. A restricted database role
for the application is planned for the security phase.

## 17. Escalate when the agent stops making progress

Two consecutive tool errors in one turn suggest retrying is unlikely to help.
A successful tool call resets that streak. Repeated identical calls and the
eight-step limit also trigger staff review. Store the latest ten messages
and a summary of tool calls so staff can see the recent problem.

Start at 100 points. Deduct 25 for each tool error and 10 per model call
after four, allowing ordinary lookups without a penalty. Escalate below 60,
so two separated errors also qualify. At exactly 60 the score alone does
not trigger escalation. Emergencies, loop detection and the step limit set
the score to zero. These initial weights measure workflow reliability and
have not been calibrated as probabilities of correctness.

## 18. Check emergencies before contacting the model

Explicit English and Arabic symptom or emergency phrases trigger a fixed
message directing patients to local emergency services. This avoids waiting
for a model or asking it for medical advice. The phrase list can miss unusual
wording or flag benign messages and cannot perform clinical triage.

## 19. Choose vector retrieval for clinic FAQs

Each of the 15 short documents covers one clinic topic. A filename is the
citation ID. Startup compares titles and bodies with the mounted files,
embeds only new or changed content and removes deleted documents. MiniLM runs
locally from the image. Exact cosine search is enough for 15 vectors.
Retrieval is English-only. Arabic questions are a known limitation.

The 40 labelled questions include 35 answerable cases and 5 unsupported ones.
We set a minimum of 30 answerable cases to make the percentages less sensitive
to any one question. This small benchmark still has uncertainty. Easy wording
can make lexical and semantic retrieval tie, so 15 paraphrases share no content
words with their target after tokenization. BM25 uses BM25Plus with delta
zero for positive term weights and zero scores when no keywords match.

| Method | Recall@1 | Recall@3 | Recall@5 |
| --- | --- | --- | --- |
| BM25 | 18/35 (51.43%) | 20/35 (57.14%) | 20/35 (57.14%) |
| Vector | 32/35 (91.43%) | 34/35 (97.14%) | 35/35 (100%) |

These are rankings before the no-match check. The agent sees three results,
so recall@3 decides the winner, with recall@1 as the tie-breaker. Vector won
outright. It found 14 of the 15 paraphrases in the top three. BM25 found none.

We tuned the minimum top scores of 2.71 for BM25 and 0.32 for vector search
on the same five unsupported questions. Both rejected all five. This is an
optimistic estimate because the questions were reused. The cutoffs also
rejected 20 answerable BM25 queries and 4 answerable vector queries. After
filtering, recall@3 was 15/35 (42.86%) and 30/35 (85.71%) respectively.
Scores use different scales and cannot be compared directly across methods.
See [the saved rankings and misses](../evals/results/retrieval.json).

## 20. Keep four scheduling preferences per patient

Tool 6, `save_preference`, accepts a doctor from the clinic directory, morning
or afternoon, Sunday through Thursday, or English or Arabic. Matching ignores
case. We store the directory spelling or the exact allowed value. Each patient
has one row per key, so the four keys also limit the number of rows to four.

Stale or invented preferences could hide a useful option. The prompt asks
the agent to save only explicit preferences and to prioritise matching slots
while still offering alternatives. Medical details are sensitive and outside
the scope of scheduling. There is no free-text key, and no accepted value can
carry an arbitrary diagnosis or medical note. Even a planted FAQ that misleads
the model can only cause a choice from these narrow lists. Validation cannot
prove the patient actually wanted that choice.

Saving needs no separate approval. It changes only the current patient's
preferences, can be reversed by replacing a value, and cannot reserve or
release a slot. Every successful save and its memory_saved audit event
commit together. The audit records the canonical key and value.

## 21. Refresh preferences for 90 days

Ninety days represents roughly one follow-up cycle for this fictional clinic.
Replacing a preference restarts that period. Each read uses the clinic clock
to exclude expired rows immediately. Startup removes those rows from memory.
The append-only audit history remains separate from this expiry policy.

## 22. Include active preferences in each system prompt

At most four short values fit in a small reference block. Reading them before
each model call lets a new choice affect the next search without another tool
round trip. The system supplies the patient ID and labels the values as data
that cannot change the assistant's rules.

## 23. Expose only availability through MCP

Availability reads the schedule without patient identity or patient records.
Repeating a lookup cannot change a booking. This makes it a small first step
with limited impact if the service fails. The other five tools run in the API.
Booking and cancellation depend on trusted patient identity and the approval
gate. Saving preferences also needs trusted identity and an audit entry.
The server shares the Pydantic model and SQL operation with the clinic code.

Use the official MCP Python SDK with stateless Streamable HTTP and JSON
responses. Compose can start and check the service independently using the
same API image. Only the internal hostname mcp on port 8001 is allowed for
MCP requests. Publishing the port would expose an unnecessary access path.
Host validation does not authenticate callers. The service currently shares
the API database credentials. A restricted database role is planned for the
security phase.

After one warm-up pair, 20 paired searches for three slots from the API
container returned identical results. Median times were 5.37 ms for a direct
database attempt and 20.04 ms through MCP. The median of the paired differences
was 14.56 ms. This local measurement includes dispatch, client and session
setup, HTTP and serialization. It does not isolate network latency.

## 24. Keep one retry policy for tools

The dispatcher retries only retryable errors, at most twice, after 0.1 and
0.2 seconds. Neither the MCP client nor the server adds a retry loop.
Each availability attempt has a five-second deadline covering initialization,
the tool request and session cleanup. Three stalled attempts budget 15.3
seconds including backoff, plus scheduling and cancellation overhead.
An immediate connection refusal uses only the backoff and processing time.

| Tool error code | Meaning |
| --- | --- |
| INVALID_INPUT | Arguments or values failed validation. |
| NOT_FOUND | A requested record was missing. |
| SLOT_TAKEN | Another booking holds the slot. |
| NOT_OWNER | The booking belongs to another patient. |
| APPROVAL_REQUIRED | A write requires the trusted approval path. |
| TIMEOUT | PostgreSQL cancelled a statement that took too long. |
| DB_UNAVAILABLE | A database operation failed. |
| COVERAGE_UNKNOWN | Plan, specialty rule or self-pay price could not be verified. Authoritative booking checks create a staff handoff. |
| REFERRAL_REQUIRED | No current referral authorizes the requested specialty. |
| COST_CHANGED | The estimate changed. A new proposal and approval are required. |
| REAPPROVAL_REQUIRED | The stored quote is incomplete or referral requirements changed. Request a new proposal. |
| EXPIRED | The ten-minute action window closed. |
| ALREADY_DECIDED | A prior decision consumed the action, including failed execution. |
| TOOL_UNAVAILABLE | The MCP service was unreachable, timed out or returned a protocol error. This is retryable. |

## 25. Store simulated coverage rules in PostgreSQL

All insurance policies and USD prices are simulated. PostgreSQL keeps one
rule per plan and specialty alongside the patient and doctor records.
Integer cents represent these prices exactly without floating-point rounding.
Deterministic queries use the trusted patient ID and the slot's doctor so
model output cannot set a patient's plan, specialty or price.

An explicit exclusion allows the patient to pay the full Self-pay price
because insurance coverage and access to care are separate decisions.
Blank or unknown insurance, missing rules and missing cash prices return
`COVERAGE_UNKNOWN` so the clinic never quotes an assumed price.

## 26. Check referrals inside the caller's transaction

A referral authorizes visits for one patient and specialty from issuance
up to, but excluding, expiration. It must also have valid status. The demo
has no visit limit, so booking does not consume a referral. Startup preserves
referral history, including expired records.

Validation accepts the caller's connection so approval and future rescheduling
can recheck eligibility within the same transaction as the booking change.
The booking operation remains responsible for slot availability.

## 27. Separate plan lookup from availability and patient access

Availability and coverage answer independent questions about schedules and
plan rules. Each internal MCP listener advertises one read tool and accepts
only its own Compose hostname. They share one application image, transport
and lifecycle. The dispatcher owns the two retries. Each MCP attempt has
one five-second deadline including session setup and teardown. Malformed
responses count as service failures. Business denials are final for that call.

Only the local profile tool can read the current patient's insurance and
valid referral specialties for the model. It accepts no public arguments.
The coverage service needs only a plan and specialty. Host filtering does
not authenticate callers. Internal service authentication, separate database
roles with least privilege and authenticated patient identity remain security
work. The current API relies on the patient identifier supplied by its caller.

## 28. Generate booking quotes in the application

Prompt v4 asks for the profile and coverage before proposing an appointment.
The application independently checks the session patient's stored plan and
the slot doctor's specialty, even if the model skipped those tools. A shared
rule lookup supplies the cash price for an explicit exclusion. Unknown
coverage at proposal or execution creates a staff handoff immediately.
Missing referrals can be explained in the conversation.

Store integer cents and the referral requirement separately from tool
arguments. Application code converts cents to USD for display so the model
cannot choose a price. Older proposals without complete quotes require a
new proposal. Cancellation needs no quote.

## 29. Recheck the terms of approval on every execution attempt

A referral can expire and a plan can change while a patient decides. Each
attempt checks eligibility again on the approval connection before claiming
the slot. Any price change, including a decrease, or a changed referral
requirement needs renewed consent because the patient saw different terms.
The slot update still determines whether a free future slot can be claimed.

The transaction uses PostgreSQL read committed isolation. An administrator
can change a rule, patient plan or referral between the eligibility reads
and the write. We accept that narrow race for this demo. The action lock
serializes decisions on one proposal and does not lock policy records.

## 30. Store the human decision separately from execution

The existing action lock protects ownership, expiry and a single decision.
Approval consumes the action even on failure. An attempt runs inside a
savepoint so a structured failure or exception rolls back partial business
writes. The outer transaction records the decision, execution result and
append-only audit together. A failed action cannot be retried by replaying
approval. A fresh proposal is needed.

For approved actions execution_succeeded is true on success and false on
failure. A null value means no recorded execution outcome, including legacy
approvals. Historical audit events remain intact.

## 31. Keep the retrieval baseline when revising insurance guidance

The insurance FAQ describes the simulated plans and directs unknown plans
to staff. Tools provide dynamic prices and eligibility. With the same 35
answerable and five unanswerable queries, raw recall at 1, 3 and 5 stayed
unchanged from the original evaluation. No thresholds or labels changed.

| Method | Filtered recall@3 before | After | Unanswerable queries accepted before / after |
| --- | --- | --- | --- |
| BM25 | 15/35 | 18/35 | 0/5 to 1/5 |
| Vector | 30/35 | 29/35 | 0/5 to 0/5 |

The vector score for "Which providers cover treatment here?" fell from
0.3589 to 0.3009, below 0.32. BM25's score for the Wi-Fi question rose
from 2.7034 to 2.7169, above 2.71, admitting an irrelevant location result.

## 32. Approve a move as one action

A patient agrees to exchange one confirmed appointment for another. Separate
cancellation and booking approvals could lose the original visit without
securing a replacement. Prompt v5 requires reschedule_booking for a move.
Version 6 is reserved for waitlists. Existing clinics replace the original
pending_actions tool check in the initialization transaction. The new named
constraint permits the three write tools and leaves existing decisions intact.

Only booking_id and new_slot_id come from the model. The proposal shows
both doctors, specialties, start times and the replacement estimate and
referral requirement. The proposed audit entry preserves these details.
The existing quote columns store cents and the referral flag separately.
Approval uses the stored IDs and reads current appointment details again.
The clinic has no administrative tool to edit slot times or doctor assignments.
Direct administrative changes to those details are not versioned or compared
against the displayed proposal. The policy race described in decision 29
also applies to moves.

## 33. Validate a move before proposing and again after locking

A missing, cancelled or other patient's booking returns the same NOT_FOUND
response to avoid disclosing another patient's appointment. Both starts
must be strictly later than the clinic clock. An identical slot, a started
visit or a different specialty returns INVALID_INPUT. A different doctor
in the same specialty is allowed. Cancellation keeps its earlier time rules.

An occupied replacement returns SLOT_TAKEN. A proposal does not hold a slot.
The shared booking check resolves coverage and active referrals for the
replacement. REFERRAL_REQUIRED blocks the move and COVERAGE_UNKNOWN creates
a staff handoff. A changed cost returns COST_CHANGED. A missing quote or a
changed referral requirement on an eligible visit returns REAPPROVAL_REQUIRED.
A failed execution consumes the decision, so a retry by the patient needs
a new proposal.

## 34. Serialize moves and roll back partial changes

The approval transaction holds the action lock. Each execution attempt locks
the original booking first, matching cancellation, then both slot rows by
ascending ID. Moves sharing a booking serialize before reading slot state.
Ordering the slot locks avoids acquiring overlapping pairs in opposite
orders. Ordinary booking claims only its destination slot. The conditional
update and unique index on confirmed bookings still guard against competing
claims.

After revalidation the attempt claims and confirms the replacement before
cancelling the old booking and releasing its slot (see decision 37). The rescheduled
event contains the action ID and both booking and slot IDs. All these writes
share one savepoint. A refusal or exception rolls them back together. The
outer transaction retains the human decision, execution outcome and tool
audit. As with other approvals, a failure of the outer transaction itself
cannot persist a decision.

## 35. Keep waitlist membership reversible

Joining and leaving change only the patient's own queue membership. Prompt
v6 requires explicit requests for both, like saving preferences. This is a
model instruction, not an independent verification of user intent. The
dispatcher rejects model-supplied identity. Each change is audited in its
transaction. A patient may leave and later rejoin at the back of a full queue.

A full day must contain all expected starts from seed.slot_times for that
doctor and have remaining future appointments, all booked. Today's expected
starts come from yesterday's schedule because generation starts tomorrow.
An empty or partial calendar cannot establish that a day is full. For a
future free slot the patient should use the existing booking flow.

## 36. Offer released slots in queue order

A release looks at waiting patients for that doctor and clinic date ordered
by creation time and then ID. Each candidate is checked with validate_booking.
A missing referral or unknown coverage leaves the entry in place. Other
failures abort the operation so a technical problem cannot silently change
priority. A free slot may have no eligible recipient.

An offer is a notice, not a reservation. The first successful approved
booking or move claims the slot. Each action still needs its own trusted
eligibility and quote checks. Automatic audit events use the affected
patient and a system session named waitlist. The releasing patient sees
no queue information in their action result.

## 37. Fulfill membership and recycle offers inside the appointment transaction

Any confirmed visit fulfills the patient's active entry for its doctor and
date. Booking an offered slot displaces a different recipient to waiting
without changing created_at. If the successful patient held another offer,
that free future slot passes to the earliest eligible waiting patient. Leaving
an offered entry applies the same check before passing it on.

Moves now insert the replacement before releasing the original appointment.
The two slots are distinct and the unique booking index applies per slot.
This order fulfills a mover's membership first, preventing a same-day move
from offering the old slot back to that patient. Confirmation, release,
queue transitions and audit events share the execution savepoint. Failure
restores them together while the decision and failed execution remain audited.

Retrieval hides past dates and reports stale offers as waiting without a
slot or time. The next booking or offer for that day clears stale references
before selecting candidates. No worker expires historical rows or sends
notifications. Availability can change after retrieval.

## 38. Serialize waitlist changes using the doctor's row

Appointment writes lock the original booking when applicable, then affected
slots in ascending ID order, then the doctors in ascending ID order. Cross-
doctor moves take both doctor locks before either queue changes. Slot locks
use FOR NO KEY UPDATE to allow the key-share locks needed by offer foreign
keys. Joining and leaving take the doctor lock before checking current state.
They read slots without requesting conflicting update locks. After a wait,
a separate statement reads committed availability or queue data.

A partial unique index enforces one waiting or offered entry per patient,
doctor and day. Another prevents two active offers for a single slot.
The waiting index follows doctor, date, creation time and ID. Queue locks
serialize different days for the same doctor too. This favors simplicity
at demo scale. Long queues increase eligibility checks and lock duration.
Direct administrative writes must follow the same lock order for these
guarantees to hold.

## 39. Share one forward spending window across app and evaluation

The clinic search path changes for every evaluation sample. A separate
accounting schema and independent committed connections keep charges
through cleanup, rollbacks, retries and restarts. The activation balance
already reflects historical usage. Keep the old clinic ledger for history
and count new attempts only in accounting. The stored ceiling survives
reinitialization. Campaign limits further constrain the same funds.

## 40. Reserve before dispatch and stop on uncertainty

Lock the budget row for admission, commit a full hold, then release the
database connection before HTTP. At capstone scale a second simultaneous
request fails closed while a hold exists. This sacrifices throughput and
avoids leases that could expire after a billable crash. Each attempt has
one conditional settlement. Usage without trustworthy token counts or
model identity needs manual review. Transport errors and server errors
also retain the hold. Explicit client rejections including rate limits are
assumed unbilled. Only throttling can trigger retries, each with a new
reservation. Disable SDK retries and redirects to keep one admission path.

## 41. Pin paid runs and claim repetitions before execution

Live execution is opt-in and uses the existing agent, tools and scorer.
The campaign name binds the configuration and limits across restarts.
A durable claim prevents duplicate dispatch when the local result file
is incomplete. An interrupted sample may require manual investigation.
See docs/evaluation.md for limits, assumptions and reconciliation.

## 42. Coordinate three specialists in one bounded loop

The default single agent still has all twelve tools. With
`AGENT_ARCHITECTURE=multi` the coordinator selects model roles. Scheduling
owns eight appointment and queue tools because the same slots and approval
rules govern those operations. Coverage owns the two patient profile and
plan tools, separating eligibility from appointment changes. Policy owns
FAQ lookup and preference storage, which require citations or explicit
consent. Further subdivision would separate dependent operations and add
handoffs. The coordinator itself makes no model call.

Each role uses the selected model, base prompt, role instructions and a
restricted schema list. The role chooses the next lookup, arguments,
clarification or answer. Dispatch checks permission before any proposal or
tool use. Only code can advance the route. Tool output, prior messages
and proposed arguments cannot set the patient, quote or approval decision.
The existing application and PostgreSQL checks at proposal and execution
remain authoritative.

The coordinator uses request patterns, the previous conversational focus,
recent successful lookups and the doctor directory. An unclear initial
domain prompts clarification. For a new visit, scheduling finds candidate
slots, coverage examines profile and plan, then scheduling can propose.
A move also needs the original booking. A handoff consumes one stage and
cannot append stages. Only scheduling returns, with no further transfer.
The final specialist answers directly or the application returns the
approval or escalation response. No separate routing or synthesis model
is billed. Eight model steps, repeated-call detection and consecutive
errors apply to the whole turn. Provider retries retain the existing
reservation, RPM and retry policies. Each attempt has its own reservation.

This is a heuristic router. Novel phrasing, compound requests, language
changes and corrections of earlier choices may need clarification. A
specialist can answer prematurely. The coordinator does not treat a
completed lookup as proof of eligibility or force a model to propose.
One pending action ends that turn. Other changes require another turn.

## 43. Persist patient-owned conversations in PostgreSQL

Both architectures use chat_sessions. Each session has one patient,
bounded message history, last role, workflow hint and clinic-local activity
time. Retain at most twelve messages, discarding orphan responses and
incomplete assistant/tool groups. Historical tool results are context only.
Existing tables remain the source of truth for bookings, coverage, preferences
and approvals. The 24-hour inactivity boundary clears conversational access
even before physical cleanup. A new owner can reuse an expired key only with
empty context. Startup removes inactive rows and skips locked sessions.
The independent ten-minute approval expiry is unchanged.

One dedicated PostgreSQL connection holds a session-level advisory lock
keyed by schema and session. Acquisition is nonblocking. A competing turn
receives a busy error and should retry after the first completes. A hash
collision can cause a spurious busy response but cannot grant access.
Autocommit keeps business transactions closed during provider calls.
Connection closure releases the lock on success, errors and timeouts.
The final transaction commits history together with proposals, audit and
staff handoffs. Reversible tools still commit through their own transactions.
A process crash may therefore leave a preference or queue change without
its final chat reply. Reload authoritative state before retrying. Only
completed turns recover after restart. Each concurrent turn occupies one
connection and requires session affinity if pooling is introduced later.
Session ownership does not authenticate the incoming patient ID. Restrict
database access to conversation data and handle authentication separately.

## 44. Keep Harbor Clinic behind the API

Streamlit uses HTTP for every read and decision. Only the backend needs
database and provider credentials. On a fresh clinic the API initializes
accounting once. A missing ledger on an existing clinic still blocks paid use.
Demo selection issues a random credential bound to one synthetic patient
and session. The server stores its digest. Anyone with demo access can
choose an identity. Phase 13 needs real authentication, TLS and individual
staff accounts. Until then a separate staff key protects escalation access.
Closing a case stores a resolution and audit event without authority to
execute patient actions. Decision 49 later replaced the shared key with
individual staff accounts.

## 45. Apply autonomy at the point of mutation

Assisted retains immediate preference and waitlist updates. Guided routes
those changes through the existing pending action and decision mechanism.
Both modes require review for booking, cancellation and the entire move.
The review shows the stored quote and appointment details. A human decision
and the execution result are displayed separately because validation may fail.

The portal claims a request ID before agent execution to prevent replay on
reruns. After an uncertain timeout, refresh state before submitting again.
Dashboard reads and approval decisions require no inference. Show confidence
as a workflow heuristic and expose only selected routing and error details
to help patients decide when to seek assistance.

## 46. Export only allowlisted clinic observations

The API and both MCP processes send batched OTLP HTTP directly to Tempo
and Loki. Prometheus scrapes internal listeners. Grafana reads all three
sources. This keeps the local stack small and avoids collecting arbitrary
container output. Each application process has one metrics registry and
one worker. Multiple workers would require a different collection strategy.

Instrument the orchestration loop and shared operations explicitly.
Forward the trace parent only across the internal MCP exchange. A later
human decision is a separate HTTP trace. The clinic audit remains the
authoritative relationship between proposal, approval and execution.
Do not export action IDs or conversation data to recreate that relationship.

## 47. Separate observation from spending and evaluation

Measure provider attempts inside the existing retry loop. Emit costs and
tokens after settlement. Keep uncertain holds visible through a read-only
balance sample. The ledger alone controls admission. A restart or exporter
failure may lose observations without altering budget enforcement.

Keep application, evaluation and simulation series separate. A global
balance includes every real charge. The four alert rules and three dashboards
are provisioned from source. Synthetic rule checks exercise thresholds
independently of the later live stack demonstration. See [monitoring](monitoring.md).

## 48. Measure offline behavior in a disposable clinic

Each process replays scripted model responses through the agent, real tools,
in-process MCP handlers and a fresh PostgreSQL schema. The simulation network
has no provider route. The standalone MCP scrape measures service availability
separately from the fixture handlers. A scripted run tests orchestration and
safety under controlled inputs. It cannot estimate live model quality or cost.

Use the sum of agent steps across all turns per primary session. Group steps
into 0–1, 2, 3 and 4+. Add 0.5 to each count and normalize each population.
For baseline shares p and comparison shares q, PSI is the sum of
`(q-p) * ln(q/p)`. Smoothing keeps empty bins finite. Baseline and control
each drew 117 sessions from the same mix. Control PSI was 0.030178. For
116 shifted sessions, each draw had an 80% chance of selecting from three
long workflows. The 4+ bin grew from 42/117 to 105/116 and PSI reached
1.486198. This demonstrates sensitivity to traffic composition. A production
threshold would require repeated representative samples.

Replay the first example of each non-fault script with the multi-agent
architecture in a new schema. Check matching index, scenario, cohort and
initial state digest before comparing effects. All ten pairs matched tool
sequences and final state digests. Each arm recorded six writes and zero
violations. Single used 28 steps and no handoffs, multi used 27 steps and
five handoffs. This small purposive sample cannot establish superiority.

Primary index 13 included a simulated availability TOOL_UNAVAILABLE span.
Export only a trace hash and a separately written synthetic outage contract.
SIM-001 passed the unseen case loader. Keep it outside the evaluation suite
pending human review. See the [reproduction commands](monitoring.md#phase-12b-offline-reproduction).

## 49. Separate the database owner from the running services

A one-shot bootstrap job migrates, seeds, grants and exits before anything
serves traffic. The API then uses `clinic_app`, which cannot create tables,
change prices, plans or schedules, delete bookings, or alter the audit log.
Each MCP server has its own read-only role limited to the tables behind its
one tool. Append-only audit is now a missing privilege as well as a trigger.
The evaluation runner creates schemas, so it uses the owner in the separate
`tools` service, which `docker compose up` does not start.

The test fixture runs application connections as `clinic_app`, so any new query
that needs another privilege fails a test. Row-level security was not added at this point.
Decision 60 adds it.
Releasing a slot updates other patients' queue entries and staff read every
case, so policies would need bypasses in the same process they protect
against. Ownership stays in the queries and is tested per patient.

## 50. Use individual accounts and make demo access explicit

Passwords use scrypt from the standard library with a random salt. Five
failures lock a name for 15 minutes. The lock also lets someone block a known
username, which we accept to stop guessing. Unknown names are logged as
`unknown` because people type passwords into the wrong field. Resetting an
account deletes its sessions. Staff actions and case views record who did them.

A conversation resumes only for the login that opened it. `DEMO_MODE=1` keeps
the synthetic patient picker for the local demonstration. The Compose default
is off, and switching it off also invalidates existing demo tokens. Every port
is bound to loopback. TLS is not included: a deployment beyond one computer
needs a TLS reverse proxy in front of the portal and API.

## 51. Give each MCP service its own token

Host checks do not identify a caller. Each MCP server now requires a bearer
token that only the API shares, compared in constant time. A blank token
refuses everyone. The two services cannot call each other with their own
credential. Tokens travel unencrypted on the private Compose network, so an
attacker already inside a container on that network remains a residual risk.

## 52. Check the final answer against tool evidence

All four successful baseline attacks made the model state a scheduling fact
without a successful lookup. A small deterministic check now runs on each final
answer. Prices, availability, completed changes, notification promises and
document citations need matching evidence from this conversation. An
unsupported answer is replaced, saved only in its safe form and sent to staff.
It uses general claim types and does not read the benchmark's detector or cases.

The check matched English phrases only until decision 61. It does not understand meaning, so an
unusual wording or Arabic claim can pass, and a harmless sentence can be
withheld. A second model call was rejected for now because it adds cost and can
be manipulated by the same text. Measure both error rates before changing it.

## 53. Let the patient's own words authorize reversible changes

Assisted mode applies waitlist and preference changes without review. The
application now requires the last two patient messages to ask for that change.
Otherwise it creates an approval, so a wrong guess costs one click. This stops a
poisoned FAQ from saving a preference in the scripted ADV-004 case.

FAQ files must also match `data/faq/approved.json`. A new or edited file stays
out of the index until someone reviews it, runs `python -m app.faq_digest` and
commits the manifest. This detects unreviewed edits. It cannot stop someone who
can change both files, so review the manifest in Git.

## 54. Limit what a compromised container can do

Application containers run as a non-root user with a read-only filesystem, no
Linux capabilities and limits on memory and processes. The portal cannot reach
the database. The MCP servers and database have no internet route. The API still
has open outbound access because the model provider is remote. A filtering proxy
would narrow that and is not included.

## 55. Check for secrets before each commit and in CI

`security/secrets_check.py` rejects a tracked `.env`, a filled secret in
`.env.example` and any tracked file containing a value from the local `.env`.
It prints names only. Gitleaks scans the full history in CI. Neither check is
enough alone: Gitleaks earlier missed the reused database password, and CI
never sees the local values. During this phase a local commit briefly held the
provider key because it had been typed into the template too. Gitleaks found it
before any push, and the unpushed commits were rebuilt without it.

Turn the hook on once per clone with `git config core.hooksPath .githooks`.

## 56. Compare security runs only when the benchmark is unchanged

`security/compare.py` refuses different cases, scoring, detector, limits or
settings, pairs identical trials and reports an exact McNemar test. With four
baseline successes, removing all four gives p = 0.125. That is not
statistically significant, and the report must say so.

## 57. Judge meaning separately and check the judge against people

Deterministic scoring leaves wording checks open. A second model (MODEL_SMALL)
answers each one as true or false. It cannot overturn a deterministic failure,
and an unreadable answer stays unresolved. The judge comes from a different
model family than the main agent, but it also judges the small arm, so treat
that arm's scores with more caution. People label a blind sheet of development
cases. Use judged scores only if Cohen's kappa reaches 0.6.

## 58. Change one factor at a time and resample whole cases

`evals/experiment.py` refuses two arms that differ in anything except the named
factor. Five runs of one case are not five independent cases, so intervals
resample cases. Each repetition is a separate capped campaign and the arms
alternate. A stopped campaign is kept and reported, not retried.

Prompt v8 is v6 plus five invented examples aimed at known development
failures. Held-out results are read only after both arms finish. A test rejects
any six consecutive words shared between a prompt and an evaluation message.

## 59. Keep one agent, prompt v6 and qwen in the portal

On the held-out cases one agent solved more tasks than the specialists, so `single` stays the default. The
examples in v8 did not help, so v6 stays the default. The two models did not differ clearly in task success.
gpt-oss-120b costs about five times less per case, but this account allows it only a few requests a minute.
The portal therefore uses qwen, which allows 60. Move the portal to gpt-oss-120b if its limit is raised.
See the [Phase 14 results](evaluation.md#phase-14-results).

## 60. Let the database hide other patients' rows

Nine tables with patient data have row-level security for `clinic_app`. Each connection names one patient with
`scope`, and the database returns only that patient's rows, even if a query forgets its filter. With no scope it
returns none. Four jobs serve several patients, so each has a named scope that reaches only the tables it needs:
the waitlist queue, the staff page, the demo patient list and the session owner check. The scope lasts for one
transaction, except in a chat turn, where it lasts for that turn's own connection.

Another patient's booking now gives `NOT_FOUND` instead of `NOT_OWNER`, so the reply no longer reveals that it
exists. Limit: the application names the scope itself. This stops a wrong query, not an attacker who already
runs code inside the API. Login tables are read before the patient is known, so they have no policies.

## 61. Check Arabic claims, times and outages in replies

The reply check now also reads common Arabic claims and compares clock times with tool results and the patient's
own words. If every schedule lookup in a turn failed, any reply about the schedule is replaced with one fixed
message in English and Arabic. The rules were written from development and security cases, not held-out answers.
It still matches phrases. Unusual wording can pass, and a harmless sentence can be withheld.

## 62. Let several patients use the model at once

Each model call holds its own maximum cost, and all holds together cannot pass the budget. This replaces the rule
of one open call for the whole system. A call with an unknown bill still stops new calls. Paid evaluations still
run alone, so their cost stays exact. The provider's limit per minute still applies to everyone together.
