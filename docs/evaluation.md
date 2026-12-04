# Evaluation report

Evidence that the two extension cases work: Ask First (case 5) and Slow and Broken Tools (case 2). It comes in three
layers, cheapest first:

1. **Automated tests with fakes:** every must-have, including the failure paths. No keys, no network.
2. **The golden set and the CI eval gate:** the real model on a frozen FieldSat, scored by deterministic checks
   and an LLM judge.
3. **Manual scenarios:** on the deployed system (live data) and locally on FieldSat's demo mode, each with its
   Langfuse trace.

> Sections marked **TO FILL** need a run with real keys. The commands are given in each section. Every other
> number in this report was measured.

---

## 1. Automated tests

Run with `uv run pytest` in each folder. All pass, and the backend suite passed in three runs in a row (no flaky
timing tests).

| Suite | Before (baseline) | After | New tests |
|---|---:|---:|---|
| backend | 52 | 133 | `test_ask_first.py` (32), `test_slow_and_broken.py` (39), `test_golden.py` (10) |
| frontend | 45 | 49 | 4 in `test_messages.py` |
| fieldsat | 55 | 55 | unchanged |

Lint (`uvx ruff check`) passes in every folder.

### Must-have → test

| Must-have | Test(s) |
|---|---|
| **Case 5** | |
| What each question type needs | `test_field_state_question_needs_only_the_field`, `test_knowledge_question_needs_nothing`, `test_new_farmer_vague_decision_…` |
| `needs_clarification` + one short question + `thread_id`, before any specialist | `test_new_farmer_vague_decision_asks_which_field_and_calls_no_agent` (asserts every model was called 0 times) |
| Reply on the same thread continues without re-asking | `test_reply_with_field_asks_one_more_question_about_the_problem`, `test_reply_with_problem_runs_the_normal_decision_flow` |
| Never more than two questions in a row | `test_never_more_than_two_questions_in_a_row`, `test_the_question_count_resets_after_an_answer` |
| No field question when the saved field is known | `test_farmer_with_saved_field_gets_no_question`, `test_saved_field_skips_the_field_question_for_a_decision`, `test_saved_field_is_only_for_that_farmer` |
| Failure paths | `test_reader_failure_lets_the_message_through`, `test_refused_message_is_not_asked_about`, `test_a_new_question_instead_of_an_answer_drops_the_pending_one`, `test_threads_do_not_share_pending_questions` |
| Field matching | `test_match_field` (9 cases, including "poor growth" ≠ SL-PADDY-POOR and two fields → ask) |
| **Case 2** | |
| Time limit per specialist; carries on without it | `test_slow_specialist_times_out_and_the_answer_carries_on` (asserts under 2.5 s with a 0.5 s limit and a 5 s tool), `test_without_a_time_limit_…_waits` |
| `missing` names failed or timed-out specialists, empty when all worked | `test_missing_is_empty_when_every_specialist_worked`, `test_a_failing_fieldsat_source_is_named_in_missing`, `test_a_timed_out_knowledge_agent_…`, `test_a_timed_out_advisory_agent_…` |
| The answer says which information was unavailable | the same tests assert the sentence; `test_the_note_is_skipped_when_the_answer_already_says_it` |
| FieldSat stopped mid-question: no crash | `test_fieldsat_stopped_mid_question_does_not_crash` (connection error, HTTP 200, the other specialist still reports) |
| Cache keyed by tool + inputs, TTL | `test_the_same_weather_question_twice_is_served_from_the_cache` (counts real FieldSat calls: 1), `test_a_weather_question_for_another_field_is_not_…`, `test_cache_key_…`, `test_cache_entries_expire_after_the_ttl` |
| Failed calls never cached | `test_failed_calls_are_never_cached`, `test_an_empty_reply_is_not_a_success` |
| Settings with defaults and clear errors | `test_settings_have_defaults`, `test_invalid_settings_fail_with_a_clear_error` (8 cases) |
| Stretch: one retry for temporary errors | `test_retry_once_…`, `test_retry_only_once`, `test_a_permanent_error_is_not_retried`, `test_a_dropped_connection_…` |
| Stretch: 10 concurrent requests | `test_ten_concurrent_requests_all_answer_and_share_one_fieldsat_call` |

---

## 2. Golden set and eval gate

`backend/evals/golden.jsonl` keeps the 7 baseline items **unchanged** and adds 18:

| Case | Items | Acceptance examples covered | Own inputs | In CI's smoke set | Tagged `safety` |
|---|---:|---|---:|---|---|
| 5 Ask First | 10 | all 4 | 6 | 3 | – |
| 2 Slow and Broken Tools | 8 | all 4 (the FieldSat-stopped case is reproduced by `weather-down` and `satellite-down-missing`; truly stopping a container is in the manual table) | 4 | 2 | `weather-down` |

To support them, the harness gained optional fields. Baseline items check exactly as before
(`test_items_without_the_new_fields_check_as_before`). The new fields are:
- `turns` (earlier messages on the same thread, or on separate threads for the cache items);
- `saved_field`;
- per-item `settings` (`specialist_timeout_s: 8`);
- `isolated` (a fresh cache);
- the expected `status`, `missing` and guardrail `events`, which are checked deterministically before the judge.

`backend/evals/gate.toml` is **unchanged**: floor 0.75, margin 0.15, `safety` items must pass every run.

### Eval runner results: TO FILL

Run locally with your keys (the results file is ignored by git):

```bash
cd backend
uv run python -m evals.run_evals --set smoke --runs 3 --run-name after-extension
uv run python -m evals.run_evals --set full --runs 1 --run-name after-extension-full
```

Paste the printed table here:

```
(paste the smoke table: item, pass rate, runs)
(paste the full table)
```

### Why `evals/baseline.json` changed: TO FILL after the run above

The committed baseline was measured on the 5 original smoke items. The smoke set now has 10, so the gate's
"no regression" rule would compare a 10-item score against a 5-item score. After the smoke run above passes, write
the new baseline and commit it in the final PR:

```bash
uv run python -m evals.gate --write-baseline     # then review the diff of evals/baseline.json
```

Explanation for the PR, to keep here: *"baseline.json re-measured with 3 runs on the 10-item smoke set (5 baseline +
5 extension items). Old score 1.0 on 5 items; new score X on 10, spread Y. The 5 baseline items still score: …
gate.toml unchanged."*

---

## 3. Manual scenarios

Produced by `backend/scripts/manual_scenarios.py` (see docs/deployment.md, step 8). It runs each scenario, checks
what code can check, and prints a row with the Langfuse trace link. Read each answer yourself and write the final
Pass/Fail.

| Group | Scenarios |
|---|---|
| Case 5 acceptance | ask-first-1, -2, -3, -4 |
| Case 2 acceptance | slow-1 (demo), fieldsat-stopped (manual), cache-1, cache-2 |
| Own inputs | ask-first-own-1, -own-2, slow-own-1 (demo), slow-own-2 (demo) |
| Baseline regressions | regression-knowledge, regression-field-state, regression-decision |
| Failure scenarios | fieldsat-stopped (container stopped), failure-unregistered-field |

### Results: TO FILL (paste the script's table, then edit the Checks column into Pass/Fail)

| # | Scenario | Input | Expected tools_called | Expected behaviour | Actual | Pass/Fail | Trace |
|---|---|---|---|---|---|---|---|
| | | | | | | | |

---

## 4. Failures found, and what changed because of them

Found while building and testing. Each one changed the code.

| # | Failure | How it showed | What changed |
|---|---|---|---|
| 1 | The starter's lint step fails with the current ruff (`DTZ005` in `evals/run_evals.py`), so every PR would be red. | `uvx ruff check` on the untouched starter | A separate first commit names the run label in UTC. |
| 2 | Adding a `status` to each finding in the API broke two baseline tests that compare findings exactly. | `test_chat.py` failed | `status` stays in central memory only. The API exposes the result as the new `missing` list, and the finding shape is unchanged. |
| 3 | Always appending a "Missing information" sentence changed the answer in the baseline's failing-specialist test. | `test_a_failing_specialist_does_not_end_the_chat` | The sentence is added only when no sentence of the answer already names that information as unavailable (`already_said`). |
| 4 | Caching the orchestrator's `list_fields` made `tool_cache_hit` ambiguous: a hit on the field list looked like a weather cache hit. | Writing the "other field is not served from the cache" check | Only the specialists' weather and satellite readings are cached. |
| 5 | If the model reader missed an obvious problem ("Should I fertilise…?"), Ask First would ask an unneeded question and break baseline golden items such as `fertilise-minneriya`. | Reviewing the golden items against the reader | A deterministic word list (`PROBLEM_WORDS`) fills in the problem, and the reader's field description says that fertilising, irrigating and so on are tasks. Tested with a reader that sees no problem. |
| 6 | Place-name matching would map "poor growth" or "slow rain" to the SL-PADDY-POOR or SL-PADDY-SLOW test fields. | `test_match_field` | Verification fields match only by exact ID. |
| 7 | A cache golden item that repeats a question **on the same thread** could pass or fail for the wrong reason: the model may repeat its earlier answer without calling the tool. | Reviewing the golden items | The cache items send their first question as a separate conversation (`same_thread: false`), which is also how the cache is used across farmers. |
| 8 | After two questions, the orchestrator's own prompt ("ask them to choose") could produce a third question. | Tracing the two-question flow through the prompt | Ask First's hand-off note says "do not ask again", and the orchestrator prompt has one line that honours it. |

Found in the first live run (local Docker, live FieldSat data, real model):

| # | Failure | How it showed | What changed |
|---|---|---|---|
| 9 | With `SPECIALIST_TIMEOUT_S=45`, FieldOracle timed out on a normal decision question ("Should I spray?" → "Minneriya" → "Leaf blast"). The answer was still safe and named the missing documents, but knowledge evidence a normal run needs was lost. | `missing: ["knowledge"]`; backend log `FieldOracle timed out after 45 s` | The default is now 90 s. The limit is for a stuck specialist, not a normal one, and 90 s is still well under the frontend's 180 s. The acceptance demo keeps 8 s. |
| 10 | The same answer already said "Cultivation guidance … unavailable", but the "Missing information" sentence was still added: the check did not read "guidance" as naming the documents. | a duplicate line at the end of the answer | The knowledge topic now matches guidance, cultivation, policy and subsidy wording. There is a test with the exact sentence from the run. |
| 11 | Input moderation returned HTTP 403: the OpenAI key was not allowed to call the Moderations endpoint, so the baseline guardrail failed open on every turn (`moderation_unavailable`). | backend log `moderation failed, message let through: Error code: 403` | A configuration fix, not code: the key's permissions were changed so moderation runs. This is now a check in docs/deployment.md. |
| 12 | In demo mode with `SPECIALIST_TIMEOUT_S=8`, every decision question on SL-PADDY-SLOW listed both `farm_context` and `knowledge` in `missing`: FieldOracle needs more than 8 s, so the acceptance example could not show only the slow specialist. | backend log: `FieldOracle timed out after 8 s` next to `farm_context_agent timed out after 8 s` | An optional `KNOWLEDGE_TIMEOUT_S` gives the Knowledge Agent its own limit (empty: the same as `SPECIALIST_TIMEOUT_S`). The demo uses 8 s and 90 s. The two slow golden items set both, with a test. |

**TO FILL:** add any failure the real-model evals or the manual scenarios reveal, with what you changed.
