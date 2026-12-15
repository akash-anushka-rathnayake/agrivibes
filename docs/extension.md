# Extension design note

This fork builds two extension cases on the AgriVibe baseline:

- **Case 5, Ask First**: one short clarifying question when an important detail is missing.
- **Case 2, Slow and Broken Tools**: a time limit per specialist, a `missing` list, a cache for read-only tool
  results, and one retry for temporary errors.

They solve two halves of one problem: **AgriVibe should never act on information it does not have.** Ask First covers
details the *farmer* did not give. Slow and Broken Tools covers evidence a *tool* did not return. Both make the gap
visible in the `/chat` response (`status`, `missing`), so the frontend, a test or a trace can see it.

The architecture diagrams are in [architecture.md](architecture.md).

---

## Case 5: Ask First

### Problem

A new farmer asks "Should I spray?". The baseline orchestrator either guesses a field or runs every specialist on
almost nothing. Neither is safe advice, and running agents on nothing wastes tokens.

### Design

1. **What each question type needs** (`NEEDS` in `clarify.py`):

   | Type | Needs |
   |---|---|
   | decision ("Should I spray?") | field and problem |
   | field_state ("Is my field stressed?") | field |
   | knowledge ("What is the urea rate for Bg 352?") | nothing |
   | other ("Thanks") | nothing |

   `field_state` is not in the spec's definition. I added it because a field-state question with no field cannot
   be answered either.

2. **Reading the message.** `ModelReader` makes one structured-output call that returns a `Reading`:
   `question_type`, `field_id` (only from the registered list), `problem` and `new_question`. Two deterministic
   checks run around it:
   - `match_field` resolves the field against FieldSat's registered fields, which are read once at startup through
     `list_fields`. It matches an exact ID, or the place name of a real field ("Minneriya", "Kala Wewa").
     Verification fields such as SL-PADDY-POOR match only by exact ID, because "poor growth" must not select
     a test field.
   - `PROBLEM_WORDS` fills in the problem when the message plainly names one (fertiliser, urea, leaf blast,
     brown planthopper…) and the model missed it. A clear question must never get an unneeded question.

3. **When is a detail known?**
   - **Field:** it is known if the message names one, or the thread already saved requirements, or the store
     holds this farmer's saved field. So a farmer with a saved field is never asked for it.
   - **Problem:** it is known if the message names it.

4. **Asking.** If something is missing, `AskFirst.abefore_agent` ends the turn with `jump_to: "end"`:
   - It returns one fixed, short question: "Which field is this about?", or a problem question with examples.
   - It sets `status = "needs_clarification"`.
   - It saves `pending` (the original question, the details known so far, and what was asked) in the thread's
     state.
   
   Because this runs **before any model call**, no agent runs and `tools_called` is empty.

5. **Continuing.** The farmer's reply arrives on the same `thread_id`. The reader is told what was asked, so
   "Minneriya" is read as the answer to "Which field?".
   - If the reply is clearly a new question (`new_question`), the pending one is dropped.
   - Once everything is known, the farmer's last message is replaced (same message id) with the original question
     plus the answers. The orchestrator then sees the full question and has no reason to ask again.

6. **Never more than two questions in a row.** `questions_in_a_row` is counted in the thread's state.
   - After two questions, Ask First lets the turn through and adds a note: "The farmer could not say which field.
     Do not ask again…".
   - The orchestrator prompt has one line that honours this note.
   - If the farmer answers the field question with a place AgriVibe does not know, the second question lists the
     fields it does know.

7. **API.** `ChatResponse` gains `status` (`answered` | `needs_clarification`) and `question`. The question is also
   the `answer`, so older clients still show it.

### Where it plugs in

- `AskFirst` is orchestrator middleware placed **after** the baseline guardrails (moderation, PII, call limits) and
  before `remember_the_farm`. A message moderation refuses is never asked about, which is tested.
- It reads the same store as `remember_the_farm` (`("farmers", user_id)`).
- It writes only to new state keys. `save_requirements`, the specialists, the routing rules and the guardrails are
  unchanged.
- Routing is deliberately **not** changed: Ask First only decides whether the turn may start.

### Alternatives considered

| Alternative | Why not |
|---|---|
| Let the orchestrator ask in its prompt ("ask if the field is missing") | That is the baseline, and it guesses. A prompt cannot guarantee "no agent called", "one short question" or "at most two". Middleware can. |
| LangGraph `interrupt()` to pause the graph | Built for human-in-the-loop *inside* a run. Our pause sits between two HTTP requests, and the reply is a new message, so it fits better as state carried on the thread. `interrupt` would also need resume handling in `/chat`. |
| Pure keyword rules to classify the question | Cheap, but brittle for "similar inputs". I use a model for the type and deterministic rules where exactness matters (field IDs, obvious problems). |
| Ask everything at once ("Which field and what problem?") | The spec asks for one short question. Two short ones are easier for a farmer on a phone. |

### Trade-offs

- **One extra small model call per turn** for the reader, adding latency and cost. It is kept small (structured
  output, no tools). `ASK_FIRST=false` turns it off.
- **Fixed question wording** is predictable and testable, but less natural than a generated question.
- **Fail open.** If the reader errors, the turn goes through (recorded as `ask_first_unavailable`). A missed question
  is better than a dead chat, and the orchestrator can still ask in its own words.

### Known limitation

`pending` lives in the thread's state in the **in-memory checkpointer**. A paused conversation is lost when the
backend restarts, and a reply after a restart is treated as a new question. The fix, a database-backed checkpointer
(Postgres, as in case 4), is the case's stretch item and was left out to keep the deployment to the baseline's three
services.

**One farmer per browser.** Ask First skips the field question when the farmer's field is already saved. The starter
frontend sent one fixed demo id (`farmer-001`) for every visitor, so on the deployed site a field named on one laptop
was "already known" on every other one, including an examiner's. The frontend now makes a random farmer id once per
browser and keeps it in the browser's storage (`gr.BrowserState`, `frontend/handlers/farmer.py`), so each visitor has
their own saved field, and a reload keeps it. It is still not a login: clearing the browser's data, or another
browser, starts a new farmer. A real app would take the id from a login.

---

## Case 2: Slow and Broken Tools

### Problem

- One slow tool makes every farmer wait. SL-PADDY-SLOW holds its satellite reading for 20 s.
- A broken tool produces a confusing answer.
- The same lookup runs again and again: every weather question calls Open-Meteo through FieldSat.

### Design

1. **A time limit per specialist** (`SPECIALIST_TIMEOUT_S`, default 90 s, raised from 45 s after a live run; see evaluation.md).
   - Each `ask_*` tool wraps its specialist's `ainvoke` in `run_with_timeout`, which uses `asyncio.wait_for`. On
     timeout the specialist's task is **cancelled** (not left running) and its finding becomes
     `status: "timed_out"` with empty data.
   - The orchestrator carries on with the evidence that did arrive.
   - The specialists run in parallel, so the turn waits for the limit once, not once per specialist.
   - Optional `KNOWLEDGE_TIMEOUT_S` gives the Knowledge Agent its own limit. FieldOracle embeds, searches,
     reranks and writes a cited answer, so a limit short enough to catch a slow FieldSat reading (the demo's 8 s)
     cut it off too in a live run. Empty means the same as `SPECIALIST_TIMEOUT_S`.

2. **The `missing` list.**
   - Every failure records an event: `specialist_timeout` or `specialist_failed`.
   - A FieldSat specialist that finished but got no data also counts as `failed`.
   - `ChatService` turns the events into `missing`: specialist names, once each, in order, and empty when all
     worked.
   - If the answer does not already say that a missing specialist's information is unavailable, one sentence is
     added that names it. So the farmer is told even if the model forgets.
   - The check is deterministic: does one sentence name the topic (rain, satellite…) and say it is unavailable?
     That keeps the baseline's existing failure test unchanged.
   - If the Advisory Agent fails, the reply still passes on the findings that did arrive.

3. **The tool cache** (`ToolResultCache`, `TOOL_CACHE_TTL_S`, default 600 s).
   - The key is the tool name plus its inputs, as sorted JSON. The same weather question for another field is
     another key.
   - **Only read-only tools are cached:** the FieldSat readers, or any tool with MCP's `readOnlyHint`. The
     `ask_*` tools never are.
   - **Only successes are cached:** a reply that is not an error and has `structured_content`. A failed call is
     never stored, so a recovered source is asked again on the next question.
   - It is placed **inside** `FieldSatReport`, the middleware that pins the field ID. That way the key holds the
     real field, not whatever the model wrote.
   - Each hit returns a deep copy, because the tool-output fence edits data in place.
   - Concurrent identical calls wait for the first one (single flight): ten farmers at once cost one FieldSat call.
   - Memory is bounded at 512 entries, oldest dropped first.
   - Hits record `tool_cache_hit`, which shows in `guardrails` and as a Langfuse score.

4. **One retry** (`ToolRetry`, `TOOL_RETRIES`, default 1, stretch).
   - It sits inside the cache, next to the tool, and retries once when the error looks temporary: a timeout, a
     503, "unavailable", or a dropped connection.
   - It never retries a permanent error such as "field not registered".
   - The retry still runs inside the specialist's time limit.

5. **Settings with defaults and clear errors.** `config.py` validates all three at startup with a message that
   names the setting and its range, for example: "SPECIALIST_TIMEOUT_S must be more than 0 and at most 170
   seconds (the frontend waits 180 s…)". The upper bound keeps a specialist from outliving the frontend's
   180 s wait.

### Where it plugs in

- The timeout is inside the four `ask_*` tools in `agents/orchestrator/tools.py`, so routing and the orchestrator's
  prompt are unchanged.
- The cache and retry are agent middleware on the Weather and Farm Context agents (`tool_middleware`). They sit
  inside the baseline's `ToolOutputFence` and `ToolErrorCounter`, which still see every reply, cached or not.
- `missing` is built from the same `record()` events the baseline guardrails use, so Langfuse gets a score per event
  with no new tracing code.
- The baseline's `MAX_MODEL_CALLS` and `MAX_TOOL_CALLS` limits are unchanged. They limit *how many* calls; this case
  limits *how long*.

### Alternatives considered

| Alternative | Why not |
|---|---|
| One time limit for the whole turn | One slow specialist would still kill the answer. Per specialist, the rest of the evidence survives. |
| A timeout on the HTTP client to FieldSat only | It would not cover a slow model call inside a specialist, or the Knowledge and Advisory agents. |
| Caching in FieldSat, or Redis | A cache inside FieldSat would not be this app's decision to make or test. Redis adds a service to deploy, secure and explain. The backend runs one worker, so an in-process cache is shared by every request. |
| Cache keyed by question text | Different wording asks for the same reading. The tool and its inputs are what actually repeat. |
| LangChain's `ToolRetryMiddleware` | It retries on exceptions. MCP tool failures arrive as error `ToolMessage`s, and the decision "does this look temporary?" is ours. |

### Trade-offs

- A cached weather reading can be up to `TOOL_CACHE_TTL_S` old. Open-Meteo updates hourly and Sentinel-2 passes every
  few days, so 10 minutes loses nothing a farmer would act on.
- The cache is per process: empty after a restart and not shared between workers. That is acceptable at one worker;
  more workers would need Redis.
- A low time limit protects latency but can drop a specialist that was only a little slow. The default (90 s) is
  far above normal specialist times. The acceptance demo uses 8.
- The added "Missing information" sentence can repeat what the model said in other words. A repetition is safer
  than silence.

### Known limitation

The time limit stops waiting for a specialist, **but a FieldSat request already sent is not cancelled on the server**.
FieldSat keeps working until its own 30 s limit, so a stuck provider still uses FieldSat's resources even though no
farmer waits for it. A fix would need MCP request cancellation honoured by FieldSat's providers.

Also, a hung specialist's partial tool results are discarded. If the Weather Agent already had its reading but its
model call hung, that reading is lost for this turn. It is in the cache, though, so the next question is fast.
