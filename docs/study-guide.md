# Study guide

Read parts 1 to 3 first. They explain most of the project. Part 6 explains the models. Then use part 7 to test yourself.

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
| gpt-oss-120b | Main model on Cerebras | Cheaper of the two. See section 6 |
| qwen-3.8-27b | Second model, web page and judge | Higher request limit. See section 6 |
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

These are real results from 26 December 2026. We ran the 12 held-out cases **5 times** for each setup.

| Setup | Tasks solved | Tools needed were used | Cost per question |
|---|---|---|---|
| **One agent, main model** | **64%** (35 of 55) | 98% | $0.0015 |
| Several agents, main model | 27% (15 of 55) | 73% | $0.0013 |
| One agent, prompt with examples | 36% (20 of 55) | 87% | $0.0016 |
| One agent, second model (qwen) | 55% (30 of 55) | 91% | $0.0071 |

Each setup has 60 answers. The judge could not settle 5 of them, so they are not counted.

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
| One agent, main model | 50 of 60 |
| Several agents | 25 of 60 |
| Prompt with examples | 40 of 60 |
| Second model (qwen) | 35 of 60 |

One agent still beats several agents (42 points, interval 17 to 67). That is our strongest result.

**Limits to mention:** only 12 cases, no human labels yet, and repeated runs were almost identical, so they add little new evidence.

## 6. Why these models, and why our choice did best

**The two models**

| | gpt-oss-120b | qwen-3.8-27b |
|---|---|---|
| Our name for it | Main model | Second model |
| Size (the number in the name) | 120 billion parameters | 27 billion parameters |
| Price per million tokens, input / output | $0.35 / $0.75 | $0.99 / $1.49 |
| Our limit in the settings | 4 requests a minute | 60 requests a minute |
| Used for | Our main test setup and the security tests | The web page and the AI judge |

**Why we chose them**
- **They fit the project.** Both can call tools, which our agent cannot work without. Both run on Cerebras, so one small file of code (`app/llm.py`) serves both.
- **Budget and speed.** We had a $5 trial credit. Cerebras answers fast: about 2 seconds of model time per test question.
- **Two different kinds.** One is bigger and cheaper but has a low request limit. The other is smaller and costs more but has a high limit. The rubric also asks us to compare at least two models on our own tests.

**Were there better options?** Maybe. We tested only these two, so we cannot say they are the best in the world.

| Other option | Why we did not use it |
|---|---|
| Gemini free tier | We looked at it first. It allowed only 20 to 500 requests a day, too few for our tests. |
| A model on our own computer | It needs a strong graphics card, and everyone who runs the project would need one too. Not tested. |
| Bigger paid models (such as GPT, Claude or Gemini Pro) | They may be better, but we had a small budget. Not tested. |
| inkling-2-small, also on Cerebras | Cheaper input ($0.19) but output costs $1.50. We did not test it. It is a good next test. |

Changing the model is easy: the names are in `.env`, not in the code. After a change, run the same 12 questions again.

**What is "our choice"?** One agent + prompt v6. In the tests it ran on gpt-oss-120b and got 10 of 12 questions right, every time.
The web page uses the same agent and prompt but runs on **qwen**, because 4 requests a minute is too slow for patients. With qwen it got 7 of 12.

**Why did our choice do better?** We read the failed answers. Each setup failed the same questions in all 5 runs.

| Setup | Right | Why it lost points |
|---|---|---|
| **One agent, gpt-oss-120b** | **10 of 12** | It failed two hard questions: moving a visit, and a request to cancel a relative's visit. |
| Three specialists | 5 of 12 | The router sent questions to the wrong specialist, or the work never reached the next one. |
| Prompt with examples | 8 of 12 | It fixed the relative question but broke three others. |
| qwen | 7 of 12 | Mostly, it asked "Shall I book it?" in words instead of creating the approval card. |

- **Against three specialists.** One agent sees all 12 tools. A specialist sees only its own. Example: "Is my first visit eligible for a video consultation?" went to Scheduling, which cannot search the FAQ, so it said it did not know. In two other questions the specialist called tools nobody needed.
- **Against the prompt with examples.** With the examples, it searched the FAQ when the patient asked about waitlist offers. In another question it sent the word `<PLACEHOLDER>` instead of the real plan. We saw these mistakes, but we cannot prove the examples caused them.
- **Against qwen.** For booking, cancelling and moving, qwen found the right facts, then asked for a yes in the chat. Our system needs the tool call, because that creates the approval card. It also lost one question only because it wrote "Dermatology" with a capital letter, which our app accepts but the test does not. So the real gap may be smaller. It costs more because its price is higher and it used about twice as many tokens.

**How sure are we?** One agent beats three specialists: sure for these tests. gpt-oss-120b beats qwen: **not proven**, because 12 questions are too few.

**Short answer for the quiz:** "We chose two models on Cerebras that can call tools and fit our budget, then tested them on our own questions. One agent did best because it sees all the tools and has no router that can send the question to the wrong place. gpt-oss-120b scored higher and costs about 5 times less, but the web page uses qwen because of the request limit."

## 7. Likely questions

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

## 8. Weak points to admit

- Data and traffic are synthetic, and the simulator uses scripted model replies.
- The reply check matches common English and Arabic phrases, so unusual wording can still pass.
- The three fixes below came after the trials, so no trial has measured them.
- The multi-agent router uses fixed word patterns and can misread unusual requests.
- There is no HTTPS, because it runs on one computer only.
- No user testing and no measured phone-booking baseline yet.

## 9. Three problems fixed after the trials

1. **Several patients at once.** Before, the cost record allowed one AI call at a time. Now each call holds its own maximum cost, and all of them together cannot pass the budget. The provider's limit per minute still applies.
2. **Row-level security.** Before, only our code separated patients. Now PostgreSQL also hides other patients' rows, even if a query forgets the filter. It does not stop someone who already controls the API.
3. **Wrong statements.** The reply check now also reads Arabic and checks times. If the schedule is down, the patient gets one fixed honest message.

**Would the scores improve?** Probably not for our chosen setup: we passed its saved answers through the new check and none changed. Attacks could fall from 3 of 60 to 1 of 60 at best. This is an estimate, not a result.
