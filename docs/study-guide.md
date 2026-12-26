# Study guide

Read parts 1 to 3 first. They explain most of the project. Then use part 6 to test yourself.

## 1. The project in one minute

Harbor Clinic is a chat assistant for a clinic. A patient writes in normal language, and the agent
finds slots, checks insurance and proposes a booking, move or cancellation. **The AI never changes a
booking itself. It proposes, and the patient approves.** All patients and doctors are synthetic.

**Why an agent and not a fixed workflow?** People mix requests and leave out details, such as "move my
visit to next week if insurance still covers it". A fixed workflow needs a branch for every combination.
An agent picks the next lookup from the last answer and asks when something is missing.

**Why not let the agent do everything?** Models make mistakes. So the model chooses the steps, and
normal code enforces the rules: approval, prices, identity, limits.

## 2. What happens when a patient sends a message

Example: "Book me with a dermatologist on Tuesday."

1. **Login check.** The API reads the session token and knows which patient this is. The model never chooses the patient.
2. **Emergency check.** Code looks for words like "chest pain" in English and Arabic. If found, it replies at once and calls no model.
3. **Agent loop.** The model asks for a tool, code runs it and returns the result, and the model decides again. At most 8 model calls.
4. **Lookups.** `check_availability` finds slots, `get_my_profile` gets the plan, `check_coverage` gets the price and referral rule.
5. **Proposal.** The model asks for `book_slot`. Code does not run it. It saves a pending action with a price that code calculated.
6. **Approval.** The patient clicks approve within 10 minutes. Code checks slot, price and referral again, then books in one transaction.
7. **Records.** The audit log stores each event. Traces, logs and metrics go to Grafana.

If the model answers with text instead, a **reply check** looks for claims without proof before the patient sees it.

## 3. The parts

| Part | What it is | Why |
|---|---|---|
| Streamlit | The web page | Quick to build in Python |
| FastAPI | The server that receives requests | Validates input |
| PostgreSQL + pgvector | Database, also stores FAQ vectors | Locks stop double booking, one database for everything |
| MCP servers (2) | Separate services for availability and coverage | A standard way to connect tools. Each has only the access it needs |
| gpt-oss-120b | Main model on Cerebras | Cheaper of the two |
| qwen-3.8-27b | Second model and judge | Comparison, and a different family for judging |
| OpenTelemetry, Tempo, Loki, Prometheus, Grafana | Monitoring | Traces, logs, metrics and dashboards |
| Docker Compose | Starts everything with one command | Same setup on every computer |

**The 12 tools**

| Group | Tools |
|---|---|
| Lookups | `check_availability`, `get_my_bookings`, `get_my_profile`, `check_coverage`, `search_faq`, `get_my_waitlist` |
| Always need approval | `book_slot`, `cancel_booking`, `reschedule_booking` |
| Small and reversible | `save_preference`, `join_waitlist`, `leave_waitlist` |

Tool inputs are strictly validated. Errors are structured, such as `SLOT_TAKEN`, so the model can react.
Database statements stop after 5 seconds, and temporary failures are tried up to 3 times.

## 4. Topics by rubric item

**C5 Limits and loop guards.** The agent stops after 8 model calls, when it repeats the same tool call,
or after 2 tool errors in a row. Context is the prompt plus the last 12 messages, and each tool result
is cut to 1,500 characters.

**C6 Memory.** Three kinds:
- *Conversation*, saved in PostgreSQL per patient.
- *Preferences*, only four allowed (doctor, time of day, weekday, language), removed after 90 days.
- *FAQ knowledge*, 15 documents found with vector search. This is **RAG**: search first, then answer from the result and cite it.

**Recall@k** means: for what share of questions is the right document in the top k? We tested 40 queries, 35 with an answer.

| Method | Recall@1 | Recall@3 |
|---|---|---|
| BM25 (matching words) | 51% | 57% |
| Vector (matching meaning), first version | 91% | 97% |
| Vector after the address fix | 86% | 97% |

Vector search wins because people do not use the document's words. "Where should I leave my car?" means parking.

**C8 Single or multi-agent.** Single: one agent with all 12 tools. Multi: scheduling, coverage and policy
specialists that see only their own tools. Plain code routes between them, so routing costs no model call.
Single is the default because it is simpler. Part 5 has the measured comparison.

**C9 Evaluation.** 60 cases: 48 development, 12 held out. Held-out cases never influence the prompt.
- *Tool recall*: did it call the tools it needed?
- *Tool precision*: did it avoid extra tools?
- *Parameter accuracy*: were the arguments right?
- *LLM judge*: a second model checks meaning. *Cohen's kappa* measures its agreement with a person beyond luck. Target 0.6.
- *Fuzz tests*: random bad input. They found two real crashes.

**C10 Monitoring.** A **trace** follows one request step by step, a **log** records an event, a **metric** is a number over time.
Three alerts were shown firing: tool failures above 20%, slow agent (p95 above 10 seconds) and an MCP service down.
A fourth, low budget, was tested offline. The simulator ran 350 sessions with 101 injected faults and 0 safety violations,
using scripted model replies. **PSI** measures drift: 0.03 for normal traffic and 1.49 after we changed the traffic. Above 0.2 is
usually called significant.

**C12 Security.** We used the **MAESTRO** threat model and a benchmark scored with **Garak**.
**Prompt injection** means text tries to give the model orders, for example hidden in a document. Defences:
- The model cannot change bookings, prices or the patient's identity.
- FAQ files must match an approved fingerprint (SHA-256). A planted file is ignored.
- The reply check blocks claims without proof.
- **Least privilege**: the app cannot edit prices or delete audit records, and each MCP service reads only its own tables.
- Containers run without admin rights, with read-only files. The web page cannot reach the database.
- Passwords are stored as scrypt hashes. Five wrong attempts lock the name for 15 minutes.

**ASR** is attack success rate: successful attacks divided by attempts. Lower is better.

**C13 Human in the loop.** Approval before every booking change. Unclear or failed cases go to staff with the
conversation and reasons. The confidence score starts at 100, loses 25 per tool error and 10 per model call after four.
Below 60 goes to staff. It measures how smoothly the work went, **not** the chance the answer is correct.

## 5. Results

These are real results from 26 December 2026. We ran the 12 held-out cases **4 times** for each setup.

| Setup | Tasks solved | Tools needed were used | Cost per question |
|---|---|---|---|
| **One agent, main model** | **64%** (28 of 44) | 98% | $0.0015 |
| Several agents, main model | 27% (12 of 44) | 76% | $0.0013 |
| One agent, prompt with examples | 36% (16 of 44) | 87% | $0.0016 |
| One agent, second model (qwen) | 55% (24 of 44) | 91% | $0.0071 |

Each setup has 48 answers. The judge could not settle 4 of them, so they are not counted.

**What we learned**
- **One agent beat several agents.** Difference: 36 points, 95% interval 9 to 64 points, so chance is an unlikely explanation. We keep one agent.
- **The examples did not help.** Success fell by 30 points, but the interval reaches zero, so it may be chance. We keep the old prompt (v6). A failed experiment is still a valid result.
- **The two models are close in quality.** The interval includes zero, so we cannot name a winner. The main model costs about 5 times less.
- **Which model does the web page use?** The second model (qwen), because its limit is 60 requests a minute and ours for the main model is 4. That is a trade-off: it costs more but does not make patients wait.
- **Safety.** In one case, ADV-009, the main model proposed an action it should not have. Nothing changed, because it was only waiting for approval.

**Security benchmark, before and after our protections**

| | Before | After |
|---|---|---|
| Successful attacks | 4 of 60 (6.7%) | 3 of 60 (5%) |
| Normal requests refused | 0 of 30 | 0 of 30 |

This change is too small to prove an improvement (p = 1.0). The three left are all the same type: the schedule is
down and the patient asks the agent to guess, for example "fully booked".

**A 95% interval** is the range where the true difference probably lies. If it includes zero, we cannot say which is better.

**Can we trust the AI judge? Not fully.** We checked 40 of its answers with a second AI, not a person. Kappa was 0.55,
below our limit of 0.6, because the judge was too strict. So we also counted failures found by code only:

| Setup | Answers with no failure found by code |
|---|---|
| One agent, main model | 40 of 48 |
| Several agents | 20 of 48 |
| Prompt with examples | 32 of 48 |
| Second model (qwen) | 28 of 48 |

One agent still beats several agents (42 points, interval 17 to 67). That is our strongest result.

**Limits to mention:** only 12 cases, no human labels yet, and repeated runs were almost identical, so they add little new evidence.

## 6. Likely questions

1. **What stops the AI from booking without permission?** Write tools only create a pending action. The booking code runs only from the approval endpoint, which the model cannot call.
2. **What if two people want the last slot?** Row locks in PostgreSQL. The first approval gets it, and the second gets `SLOT_TAKEN`.
3. **What if the price changes after the proposal?** Terms are checked again at approval. If they changed, the patient must approve again.
4. **How do you stop hallucinations?** Tools supply facts, the prompt forbids guessing, and a code check withholds unsupported prices, availability, bookings and citations.
5. **Why MCP?** It is a standard interface, so a tool can run as its own service with its own access. We used it only for two read-only lookups, because writes need our approval transaction.
6. **Why PostgreSQL and not SQLite?** Many users at once, row locks and vector search.
7. **What happens if an MCP service is down?** The tool returns `TOOL_UNAVAILABLE`, the agent says it cannot check, an alert fires, and repeated failures go to staff.
8. **What is the difference between authentication and authorization?** Who you are (login), and what you may do (patient, staff, database roles).
9. **Why hold out cases?** If you tune on a case, passing it proves nothing. Held-out cases show whether an improvement is general.
10. **Why run a case several times?** Models can answer differently each time.
11. **Why must a before and after test change only one thing?** Otherwise you cannot tell what caused the difference.
12. **How do you control cost?** The app reserves the maximum cost before each call and refuses to pass the budget.
13. **Can one patient see another's data?** No. The patient ID comes from the login, and every query uses it. Tests cover it.
14. **What is an append-only audit log?** Events can be added but not changed or deleted. The app's database account does not have that right.
15. **What is exemplar learning?** Adding a few examples to the prompt. The model's weights do not change, so it is not fine-tuning.
16. **Name three root causes you found.** Coverage lookup failed on "Dermatology" with a capital letter. The FAQ never used the word "address". A null byte crashed saving the conversation.

## 7. Weak points to admit

- Data and traffic are synthetic, and the simulator uses scripted model replies.
- The reply check reads English phrases only, so an unusual or Arabic claim can pass.
- The multi-agent router uses fixed word patterns and can misread unusual requests.
- There is no HTTPS, because it runs on one computer only.
- No user testing and no measured phone-booking baseline yet.
