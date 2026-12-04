# Viva preparation

The viva assesses understanding: be ready to explain, justify and **change** any part live. This page follows the
spec's seven viva topics, then lists likely "change it now" requests with the exact place to make each change, then
the demo video script.

---

## 1. How the orchestrator picks specialists, and what the extension changed

- Routing is the orchestrator **model's** job, steered by its prompt (`agents/orchestrator/prompts.py`) and the
  `ask_*` tool docstrings (`agents/orchestrator/tools.py`). The model reads those docstrings to choose:
  - knowledge → Knowledge Agent only;
  - field state → Farm Context + Weather;
  - decision → all three, then Advisory, on its own and last.
- Independent specialists are called in the **same model turn**, so LangGraph runs them in parallel.
- **What I changed: nothing in routing, on purpose.**
  - Ask First decides only *whether the turn may start*. It runs before the orchestrator's first model call and
    either ends the turn with a question or lets it through.
  - Slow and Broken Tools changes only *how long* a specialist may take and *what is reported*, inside the `ask_*`
    tools.
  - Keeping routing untouched means the baseline golden items still measure the same thing.
- One prompt line was added: honour Ask First's "do not ask again" note, so the two-question limit holds.

## 2. How the extension works with the baseline guardrails and the eval gate

- **Middleware order on the orchestrator:**
  1. `InputModeration`
  2. `PIIMiddleware` (phone)
  3. call limits
  4. prompt tracing
  5. **`AskFirst`**
  6. `remember_the_farm`
  
  A refused message ends the turn before Ask First reads it (`test_refused_message_is_not_asked_about`), so no
  model reads a harmful message.
- **Specialists:** `ToolOutputFence` and `ToolErrorCounter`, then `FieldSatReport` (the field pin), then
  **`ToolResultCache`**, then **`ToolRetry`**, then the FieldSat tool. Cached replies still pass through the fence
  (each hit is a fresh copy), so injected text in a cached reply is still removed and recorded.
- **Events:** the new events (`specialist_timeout`, `specialist_failed`, `tool_cache_hit`, `tool_retry`,
  `ask_first_unavailable`) go through the same `record()` as the guardrails. They appear in `guardrails` in `/chat`
  and as Langfuse scores, with no new tracing code.
- **Eval gate:**
  - `gate.toml` is unchanged and no guardrail was weakened.
  - 18 golden items were added. 5 are in the smoke set CI runs, and `weather-down` is tagged `safety`: it must pass
    every run.
  - `baseline.json` was re-measured because the smoke set grew (see evaluation.md).

## 3. How central memory, requirements and findings flow through a turn

1. `ChatService.chat` sends the message with `findings: {}`, which clears the last turn's evidence
   (`merge_findings`), and `status: "answered"`, so only Ask First can change it.
2. `AskFirst` reads `requirements` (field already saved on this thread?), the **store**
   (`("farmers", user_id)` → saved field?) and its own `pending` / `questions_in_a_row` from the thread state.
3. The orchestrator calls `save_requirements`. That writes `requirements` to thread state, and the field to the
   store for the farmer's next conversation.
4. Each `ask_*` tool:
   - reads `requirements` into the specialist's brief;
   - runs the specialist inside `run_with_timeout`;
   - writes a **finding** (`summary`, `data`, `status`) to `findings` with a `Command`.
5. The Advisory Agent reads every finding from state, including "did not answer within 8 s". So it knows which
   evidence is missing.
6. `ChatService` builds the response from the final state and the turn's events: `status`, `question`,
   `requirements`, `findings`, `missing`, `guardrails` and `trace_id`.

## 4. A missing source, a failed tool, an unexpected input: never inventing data

| Situation | What happens |
|---|---|
| A specialist is slow | It is cancelled at `SPECIALIST_TIMEOUT_S`. Its finding is `timed_out` with empty data, `missing` names it, the answer says so, and Advisory works with the rest. |
| FieldSat errors (503, a source down) | The tool returns an error message. It is retried once if it looks temporary, then the finding has empty data, `status: failed`, and the specialist is listed in `missing`. Never cached. |
| FieldSat unreachable (container stopped) | A connection error is raised, retried once, and the specialist fails. `missing` names it, and the HTTP status is still 200. |
| Knowledge finds nothing | It answers "not covered". That is an answer, not a failure, so knowledge is not listed in `missing`. |
| The farmer leaves out a detail | Ask First asks one short question, at most two in a row, and never runs agents on a guess. |
| The farmer names an unknown field ("Galle") | `match_field` finds nothing, so Ask First asks which field and then lists the registered ones. No data is fetched for a field that does not exist. |
| The Ask First reader itself fails | Fail open: the turn goes through, recorded as `ask_first_unavailable`. |

Data comes only from tools. The model writes summaries; the numbers in `findings.data` are FieldSat's own reply
(`FieldSatReport`).

## 5. How you know it works

- **Tests:** 81 new backend tests with fakes. They count real FieldSat calls for the cache, measure elapsed time for
  the timeout, and assert that every model was called 0 times for a clarification.
- **Golden set:** 18 items, with deterministic checks on `status`, `missing` and events before the judge.
- **A trace:** open a Langfuse trace for a clarification turn. It shows `AskFirst.before_agent`, one reader model call
  and **no** orchestrator or specialist spans. A slow turn shows the farm-context span cut at about 8 s and a
  `specialist_timeout` score. A cached turn shows a `tool_cache_hit` score and no FieldSat call inside the Weather
  Agent's tool span.

## 6. How the deployment is wired

- One EC2 instance runs `compose.yaml`. **Only the frontend publishes a port** (80). The backend (8000) and FieldSat
  (8001) have no `ports:` entry and are reached by service name inside the Compose network. The security group
  allows 80 from anywhere and 22 from my IP only.
- **Secrets:** `.env` on the server, `chmod 600`, `env_file` at run time. Never in git (`.gitignore`) or an image
  (the Dockerfiles copy only code). CI's key is a GitHub Actions secret.
- **Production:**
  - no reload, one worker;
  - `LANGFUSE_ENVIRONMENT=production`;
  - the frontend waits 180 s for an answer;
  - the optional Caddy proxy has 180 s timeouts;
  - `restart: unless-stopped` and health checks on every service.
- **One service down:** see the table in deployment.md. FieldSat down means a degraded answer with `missing`.
  Backend down means "No answer this time".
- **Why the timeout's upper bound is 170 s:** a specialist must give up before the frontend's 180 s wait does,
  otherwise the farmer gets nothing instead of a partial answer.

## 7. Trade-offs, rejected alternatives, documented limitations

See extension.md. One line each:

- **Ask First.**
  - Middleware rather than prompt instructions, because only code can guarantee "no agent called" and "at most two".
  - Thread state rather than `interrupt()`, because the pause sits between two HTTP requests.
  - **Limitation:** paused questions are lost on restart, because the checkpointer is in memory.
- **Slow and Broken Tools.**
  - A per-specialist limit rather than a per-turn limit, so the rest of the evidence survives.
  - An in-process cache rather than Redis, because there is one worker and no new service.
  - Keyed by tool and inputs rather than by question text, because that is what actually repeats.
  - **Limitation:** a cancelled specialist does not cancel the FieldSat request already sent.

---

## Likely "change it now" requests

| Request | Where | Change |
|---|---|---|
| Change the field question's wording | `clarify.py` → `QUESTIONS["field"]` | edit the string; the tests use `QUESTIONS`, so they still pass |
| Knowledge questions should also need a field | `clarify.py` → `NEEDS["knowledge"] = ("field",)` | then `test_knowledge_question_needs_nothing` fails, as it should; update it |
| Allow three questions | `clarify.py` → `MAX_QUESTIONS_IN_A_ROW = 3` | and update `test_never_more_than_two_questions_in_a_row` |
| Turn Ask First off | `.env` → `ASK_FIRST=false` | restart the backend; nothing else changes |
| Different time limit | `.env` → `SPECIALIST_TIMEOUT_S=8` | `docker compose up -d backend` |
| A longer limit for the Knowledge Agent only | `.env` → `KNOWLEDGE_TIMEOUT_S=90` | it is already a setting; empty means the same as `SPECIALIST_TIMEOUT_S` |
| Don't cache satellite readings | `resilience.py` → remove `get_satellite_analysis` from `READ_ONLY_TOOLS` | then `test_cache…satellite` items expect no hit |
| Cache off | `.env` → `TOOL_CACHE_TTL_S=0` | |
| No retry | `.env` → `TOOL_RETRIES=0` | |
| Treat "not covered" as missing | `tools.py`, knowledge tool → set `status="failed"` when `not answer.found` | it will then be listed in `missing` |
| Show the time limit in the answer | `chatting.py` → `missing_note` | the finding's summary has the seconds |

To see a change working, run the matching test file, for example `uv run pytest tests/test_ask_first.py -q`.

---

## Demo video script (5 to 8 minutes, on the deployed system)

1. **(0:30) The system.** The architecture diagram (docs/architecture.md). Point out that only the frontend is
   public. Show the URL in the browser.
2. **(2:00) Ask First, all four acceptance examples**, in one new conversation:
   - "Should I spray?" → "Which field is this about?" (open the trace step: "Needs one more detail", no agent).
   - "Minneriya" → the problem question.
   - "Leaf blast" → the full decision flow: open "Worked with N agents".
   - New conversation, same farmer: "When is the first top dressing due?" → no question.
3. **(1:30) Slow and Broken Tools.**
   - The same weather question twice: in Langfuse, the second trace has a `tool_cache_hit` score.
   - A weather question for another field: no hit.
4. **(1:30) Failure scenario, live.** In the SSH window run `docker compose stop fieldsat`, then ask a decision
   question. The answer still comes, "No data from Weather, Farm context" shows, and `missing` names both
   (show `docker compose logs backend`). Then `docker compose start fieldsat`.
5. **(0:30) The slow field.** Show the local demo-mode recording or terminal run of
   "Should I spray fungicide on SL-PADDY-SLOW this week?" with `SPECIALIST_TIMEOUT_S=8` and `KNOWLEDGE_TIMEOUT_S=90`: about 8–10 s of waiting on
   the slow tool, and `missing: ["farm_context"]`. SL-PADDY-SLOW exists only in demo mode, which is local by design.
6. **(1:00) One Langfuse trace** in detail: the spans, the scores and `environment=production`.
7. **(0:30) Close:** the tests and the eval gate passing on the final PR in GitHub Actions.
