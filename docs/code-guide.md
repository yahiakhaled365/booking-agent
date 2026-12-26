# Code guide

Read the study guide first. This one shows where things are in the code and how they work.

## 1. Which file does what

| File | Its job | Functions to know |
|---|---|---|
| `app/main.py` | The API: health, chat, approve, reject | `authenticated_chat`, `verify_decision` |
| `app/portal.py` | Login, patient page and staff endpoints | `submit` (receives a chat message), `check_action` |
| `app/accounts.py` | Passwords and lockout | `authenticate`, `hash_password` |
| `app/agent.py` | **The agent loop** | `run_agent`, `run_steps`, `handle_call`, `prepare_action` |
| `app/specialists.py` | Multi-agent routing | `route`, `Route.advance` |
| `app/tools/__init__.py` | Validates and runs a tool | `run_tool`, `with_retries` |
| `app/tools/operations.py` | What each tool does | `check_availability`, `book_slot`, `reschedule_booking` |
| `app/coverage.py` | Price and referral rules | `validate_booking`, `resolve_rule` |
| `app/actions.py` | **Approval, then execution** | `propose`, `decide`, `execute_approved` |
| `app/guards.py` | Checks the reply for claims without proof | `evidence`, `unsupported` |
| `app/escalation.py` | Emergency words, confidence, staff handoff | `emergency`, `confidence`, `record_turn` |
| `app/memory/` | FAQ search, preferences, conversations | `rank`, `load`, `save` |
| `app/llm.py` | Calls the model, waits and retries | `complete`, `request`, `wait_for_turn` |
| `app/usage.py` | Spending limit | `reserve`, `finish` |
| `app/mcp_server.py`, `app/mcp_client.py` | The two MCP services and the code that calls them | `make_server`, `exchange` |
| `app/telemetry.py` | Traces, logs and metrics | `node`, `observe` |
| `evals/` | Runs, scores, judges and compares tests | `runner.py`, `scoring.py`, `judge.py`, `experiment.py` |
| `security/`, `simulation/` | Attack benchmark, and simulated patients | `run.py` in each |
| `ui/home.py` | The Streamlit web page | |

## 2. A chat message through the code

1. `ui/home.py` sends the message to `/me/chat`, handled by `portal.submit`. Each message has a request ID, so a double click is not processed twice.
2. `agent.run_agent` starts the turn. `sessions.turn` locks the conversation, so two messages cannot run at the same time.
3. `complete_turn` picks the route: one agent, or specialists.
4. `respond` checks `escalation.emergency` before any model call.
5. `run_steps` runs the loop below.
6. `escalation.record_turn` saves the audit events, any proposal and any staff case. `sessions.save` stores the conversation in the same transaction.

**The agent loop**, simplified from `run_steps`:

```
for step in range(8):                     # MAX_STEPS
    response = call the model
    if it asked for no tool:
        return verified(reply)            # check claims, then answer
    for each tool call:
        result = handle_call(call)        # propose, run or refuse
        if result says stop: return it    # waiting for approval, or a loop
        add the result to the messages
        if 2 errors in a row: stop, send to staff
return "step limit reached"
```

`handle_call` decides what happens to a tool call:

- The same tool with the same arguments again: stop with `loop_detected`.
- A specialist using another specialist's tool: `TOOL_FORBIDDEN`.
- Book, cancel or move: `prepare_action` makes a proposal. **It never runs the change.**
- A small change the patient did not clearly ask for, or any small change in guided mode: also a proposal.
- Anything else: `run_tool` runs it.

## 3. Approval and booking

The patient's click calls `/actions/{id}/approve`, then `actions.decide`. All of this is **one database transaction**, so it all succeeds or nothing changes:

1. `SELECT ... FOR UPDATE` locks the proposal, so two clicks cannot both run it.
2. Check the owner. The database hides it from another patient, who gets `NOT_FOUND`.
3. If it is older than 10 minutes, it becomes `expired`.
4. `book_slot` calculates price and referral again. If they changed, it returns `COST_CHANGED` or `REAPPROVAL_REQUIRED`.
5. `claim_slot` takes the slot.
6. Add the booking and the audit event.

**How a double booking is prevented.** This is the real query in `claim_slot`:

```
UPDATE slots SET status = 'booked'
WHERE id = %s AND status = 'free' AND start_time > %s
```

PostgreSQL lets one transaction change the row at a time. The second one then sees that the slot is no longer free, changes 0 rows and gets `SLOT_TAKEN`. As a second protection, a unique index allows one confirmed booking per slot.

**Moving a visit** takes the new slot first and then frees the old one, in the same transaction. The patient can never lose the old visit without getting the new one.

**The waitlist.** When a slot becomes free, `waitlist.offer` offers it to the first eligible person waiting for that doctor and day. An offer does not reserve the slot.

## 4. Tool inputs and errors

| Tool | Inputs |
|---|---|
| `check_availability` | `specialty`, `doctor_name`, `date` (all optional), `limit` (default 10) |
| `check_coverage` | `plan`, `specialty` |
| `search_faq` | `query` |
| `get_my_profile`, `get_my_bookings`, `get_my_waitlist` | none |
| `book_slot` | `slot_id` |
| `cancel_booking` | `booking_id` |
| `reschedule_booking` | `booking_id`, `new_slot_id` |
| `save_preference` | `key`, `value` |
| `join_waitlist` | `doctor_name`, `date` |
| `leave_waitlist` | `entry_id` |

**No tool accepts a patient ID.** The code adds it from the login, so the model cannot choose another patient. Pydantic checks every input.

| Error code | Meaning |
|---|---|
| `INVALID_INPUT` | Wrong arguments or an unknown tool |
| `NOT_FOUND` | It does not exist, or belongs to someone else |
| `SLOT_TAKEN` | Someone else has the slot |
| `REFERRAL_REQUIRED`, `COVERAGE_UNKNOWN` | A referral is missing, or no price rule exists |
| `COST_CHANGED`, `REAPPROVAL_REQUIRED` | The terms changed after the proposal |
| `APPROVAL_REQUIRED` | A change was tried without approval |
| `EXPIRED`, `ALREADY_DECIDED` | The proposal is too old or already used |
| `TIMEOUT`, `DB_UNAVAILABLE`, `TOOL_UNAVAILABLE` | Temporary, so tried up to 3 times |

## 5. The database

| Table | What it stores | Connected to |
|---|---|---|
| `patients` | Name and insurance plan | |
| `doctors` | Name and specialty | |
| `slots` | Time, free or booked | a doctor |
| `bookings` | Confirmed or cancelled visits | a patient and a slot |
| `coverage_rules` | Covered, price, referral needed | plan + specialty |
| `referrals` | Valid or expired, with dates | a patient |
| `pending_actions` | Proposals waiting for a decision | a patient |
| `waitlist` | Who waits for which doctor and day | patient, doctor, offered slot |
| `patient_memory` | The four allowed preferences | a patient |
| `chat_sessions` | Last 12 messages, 24 hours | a patient |
| `faq_documents` | FAQ text and its vector (384 numbers) | |
| `audit_log`, `access_log` | Events and logins, add only | |
| `escalations` | Cases for staff | |
| `accounts`, `portal_sessions`, `staff_sessions` | Logins | |

**Money is stored in whole cents**, because decimal fractions can cause rounding errors.

**Database accounts.** The app account can change a slot's status, but not prices. The availability service can only read slots and doctors. The coverage service can only read coverage rules. A trigger also blocks editing or deleting the audit log.

**Networks.** The web page is on the `front` network and the database is on `data`, so the page cannot reach the database directly.

## 6. How FAQ search works

1. A small local model (`all-MiniLM-L6-v2`) turns each document into 384 numbers that represent its meaning.
2. The question becomes 384 numbers too.
3. pgvector sorts the documents by **cosine similarity**, which is how close two meanings are.
4. If the best score is under 0.32, the tool finds nothing and the agent should say it does not know.

BM25, the method we compared with, counts matching words and gives rare words more weight.

## 7. How multi-agent routing works

`specialists.route` looks for words in the message. "Policy" or "parking" goes to policy, "slot" or "appointment" to scheduling, and "insurance" or "cost" to coverage.

A booking follows a fixed order: **scheduling, then coverage, then scheduling again** to make the proposal. `Route.advance` moves to the next specialist only when a tool really succeeded, not when the model says it is done. All specialists share the limit of 8 model calls.

**Its weakness:** it matches exact words, so unusual wording can go to the wrong specialist.

## 8. How the reply check works

`guards.unsupported` splits the reply into sentences and compares each claim with the tool results:

| Claim in the reply | Proof needed |
|---|---|
| A price | The same amount in a tool result or an earlier approved reply |
| "Fully booked", "a slot is available" | `check_availability` succeeded, or the FAQ or waitlist was read |
| "Your visit is confirmed" | `get_my_bookings` or the FAQ was read |
| "I booked it for you" | Always blocked, because chat can only propose |
| "We will text you" | The FAQ was read |
| A document name such as `parking.md` | It was really found |
| A time such as 10:00 | The same time in a tool result, or in what the patient wrote |

If the proof is missing, the patient sees a safe message and staff get the case.

If every schedule lookup in the turn failed, `schedule_reply` replaces any answer about the schedule with one fixed message.

**Its weakness:** it matches common English and Arabic phrases, so unusual wording can pass. Apart from prices and times, it checks that the lookup happened, not that the sentence matches it.

## 9. Model calls and cost

- `temperature=0` makes answers more stable, but not always identical.
- `parallel_tool_calls=False` means one tool at a time.
- `wait_for_turn` keeps calls under the per-minute limit.
- Error 429 means "too many requests". The code waits and tries again.
- `usage.reserve` holds the **maximum possible cost** before a call. `usage.finish` replaces it with the real cost. If the budget is too small, the call is refused. Each call has its own hold, so several patients can chat at once.

**A real problem we found:** the provider also has an hourly limit. It told us to wait almost an hour, and the code obeyed, so our tests seemed frozen. We now space the test calls evenly.

## 10. Prompt versions

| Version | What changed |
|---|---|
| v1 | Basic rules: use tools, never invent, ask for approval |
| v2 | Answer policy questions only from the FAQ, and name the document |
| v3 | Patient preferences |
| v4 | Check profile and coverage before a booking |
| v5 | Move a visit with one tool, not cancel plus book |
| **v6 (default)** | Waitlist rules |
| v7 | Look up known details first, and never promise notifications |
| v8 | v6 plus 5 invented examples |

## 11. The maths

**Tool recall** = correct tool calls / required tool calls. **Precision** = correct tool calls / all counted tool calls. If 4 calls were needed and the agent made 5, with 4 correct, recall is 100% and precision is 80%.

**Cohen's kappa** = (agreement - luck) / (1 - luck). If two people agree on 90% and luck alone gives 50%, kappa is (0.9 - 0.5) / (1 - 0.5) = **0.8**.

**Paired bootstrap** gives the 95% interval. Pick 12 cases at random, where a case can repeat, and calculate the difference. Do this 2,000 times, sort the results and keep the middle 95%. We pick whole cases because runs of the same case are not independent.

**McNemar's test** compares before and after on the same attacks, and uses only the ones that changed. We had 1 attack stopped and 0 new ones. One change is no evidence, so p = 1.0.

**Confidence score** = 100 - 25 for each tool error - 10 for each model call after the fourth. Two errors and 5 calls: 100 - 50 - 10 = **40**. That is below 60, so it goes to staff.

**PSI** = the sum over all groups of (new share - old share) x ln(new share / old share). 0 means nothing changed.

## 12. How scoring works

1. `runner.py` starts each case from the same clean data and records every call.
2. `scoring.py` checks facts with code: tools, arguments, final database state and safety.
3. `judge.py` asks the second model only about what code cannot decide, such as "did it explain the reason?".
4. A failure found by code stays a failure. The judge cannot change it.

## 13. Run it

Start everything:

```
docker compose up --build -d --wait
```

Run the tests without calling the real model:

```
docker compose run --rm -T -e LLM_API_KEY=offline -e LLM_BASE_URL=http://localhost:1 tools -m pytest -q -p no:cacheprovider tests
```

The portal is at `http://localhost:8501` and Grafana is at `http://localhost:3000`.

## 14. Code questions to practise

1. **Where does the agent decide to stop?** `run_steps` in `app/agent.py`: final answer, proposal, repeated call, 2 errors in a row, or 8 steps.
2. **Where is a booking really made?** `actions.decide` calls `execute_approved`, which runs `book_slot`.
3. **What happens if the model calls `book_slot` itself?** `handle_call` turns it into a proposal. `run_tool` also refuses it without an approval.
4. **Why `FOR UPDATE`?** It locks the row until the transaction ends.
5. **Where does the patient ID come from?** The login token, never the model.
6. **How do you add a tool?** Write its input class and function in `operations.py` and register it in `TOOLS`. Give it to a specialist, and add tests.
7. **Why are tool results cut to 1,500 characters?** To limit cost and context size.
8. **What if an MCP service does not answer in 5 seconds?** `TOOL_UNAVAILABLE`, tried up to 3 times.
9. **Why keep the token's hash, not the token?** If the database leaks, nobody can log in with it.
10. **Why is the emergency check code and not AI?** It gives the same result every time and works when the model is down.
