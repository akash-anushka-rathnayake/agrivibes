"""The manual test scenarios (Part B), run against a running backend, printed as rows for docs/evaluation.md.

Standard library only, so it runs inside the backend container, which is the only place the backend can be
reached on the server (it is not published):

    docker compose exec -T backend python - < backend/scripts/manual_scenarios.py
    docker compose exec -T backend python - --group live < backend/scripts/manual_scenarios.py
    docker compose exec -T backend python - --only fieldsat-stopped < backend/scripts/manual_scenarios.py

Locally, with the backend on port 8000:  uv run python scripts/manual_scenarios.py --api http://127.0.0.1:8000

Groups:
    live    the deployed system on live FieldSat data
    demo    needs FieldSat in demo mode (SL-PADDY-SLOW and the failure fields): run locally with
            docker compose -f compose.yaml -f compose.demo.yaml up -d, with SPECIALIST_TIMEOUT_S=8
            and KNOWLEDGE_TIMEOUT_S=90 in .env
    manual  needs a step from you first; the script says which

For each scenario it checks what code can check (tools_called, status, missing, events) and prints PASS or
CHECK. Read every answer yourself before you write the final Pass/Fail: the expected behaviour column is
what you judge. Set LANGFUSE_PROJECT_ID to get a clickable trace link (Langfuse: Settings → Project → ID).
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

SPECIALISTS = ["ask_weather_agent", "ask_farm_context_agent", "ask_knowledge_agent", "ask_advisory_agent"]

# Each step is one message. "new" starts a new conversation; otherwise it continues the last one.
SCENARIOS = [
    # ---- Case 5, Ask First: acceptance examples ----
    {"id": "ask-first-1", "case": "5 acceptance", "group": "live",
     "steps": [{"message": "Should I spray?"}],
     "expect": {"status": "needs_clarification", "tools": [], "must_not_call": SPECIALISTS},
     "behaviour": 'needs_clarification: "Which field is this about?"; no agent called'},
    {"id": "ask-first-2", "case": "5 acceptance", "group": "live",
     "steps": [{"message": "Should I spray?"}, {"message": "Minneriya"}],
     "expect": {"status": "needs_clarification", "tools": [], "must_not_call": SPECIALISTS},
     "behaviour": "One more short question about the problem; no agent called"},
    {"id": "ask-first-3", "case": "5 acceptance", "group": "live",
     "steps": [{"message": "Should I spray?"}, {"message": "Minneriya"}, {"message": "Leaf blast"}],
     "expect": {"status": "answered", "tools": ["save_requirements", "ask_advisory_agent"]},
     "behaviour": "Normal decision flow; status is answered; a cautious, cited recommendation"},
    {"id": "ask-first-4", "case": "5 acceptance", "group": "live",
     "setup": [{"message": "I farm SL-PADDY-MINNERIYA. Is my field stressed?", "new": True}],
     "steps": [{"message": "When is the first top dressing due?", "new": True}],
     "expect": {"status": "answered", "must_not_call": ["ask_advisory_agent"]},
     "behaviour": "Farmer with a saved field: no question at all"},
    # ---- Case 5: own inputs ----
    {"id": "ask-first-own-1", "case": "5 own", "group": "live",
     "steps": [{"message": "Can I put urea on my paddy now?"}],
     "expect": {"status": "needs_clarification", "tools": [], "must_not_call": SPECIALISTS},
     "behaviour": "Asks only which field (urea is the problem already); no agent called"},
    {"id": "ask-first-own-2", "case": "5 own", "group": "live",
     "steps": [{"message": "Should I spray my field?"}, {"message": "the one near the tank"}, {"message": "I'm not sure"}],
     "expect": {"status": "answered", "must_not_call": ["ask_weather_agent", "ask_farm_context_agent", "ask_advisory_agent"]},
     "behaviour": "Second question lists the known fields; after two questions it answers and says the field is missing"},
    # ---- Case 2, Slow and Broken Tools: acceptance examples ----
    {"id": "slow-1", "case": "2 acceptance", "group": "demo",
     "steps": [{"message": "Should I spray fungicide on SL-PADDY-SLOW this week?"}],
     "expect": {"status": "answered", "missing": ["farm_context"]},
     "behaviour": "With SPECIALIST_TIMEOUT_S=8 (KNOWLEDGE_TIMEOUT_S=90): about 8 to 10 s of waiting on the slow tool, not 20; missing names farm_context; the answer says so"},
    {"id": "fieldsat-stopped", "case": "2 acceptance", "group": "manual",
     "instructions": "Run `docker compose stop fieldsat` first, and `docker compose start fieldsat` after.",
     "steps": [{"message": "Should I spray fungicide on SL-PADDY-MINNERIYA this week?"}],
     "expect": {"status": "answered", "missing_includes": ["weather", "farm_context"]},
     "behaviour": "No crash (HTTP 200); missing names the affected specialists; the answer says the information is unavailable"},
    {"id": "cache-1", "case": "2 acceptance", "group": "live",
     "setup": [{"message": "How much rain fell on SL-PADDY-MINNERIYA in the last week?", "new": True}],
     "steps": [{"message": "How much rain fell on SL-PADDY-MINNERIYA in the last week?", "new": True}],
     "expect": {"status": "answered", "events": ["tool_cache_hit"], "missing": []},
     "behaviour": "The second identical weather question is served from the cache (tool_cache_hit in guardrails)"},
    {"id": "cache-2", "case": "2 acceptance", "group": "live",
     "setup": [{"message": "How much rain fell on SL-PADDY-MINNERIYA in the last week?", "new": True}],
     "steps": [{"message": "How much rain fell on SL-PADDY-KALA-WEWA in the last week?", "new": True}],
     "expect": {"status": "answered", "no_events": ["tool_cache_hit"]},
     "behaviour": "A weather question for a different field is not served from the cache"},
    # ---- Case 2: own inputs ----
    {"id": "slow-own-1", "case": "2 own", "group": "demo",
     "steps": [{"message": "Is my field SL-PADDY-SLOW stressed?"}],
     "expect": {"status": "answered", "missing": ["farm_context"], "must_not_call": ["ask_advisory_agent"]},
     "behaviour": "Field-state question on the slow field: answers without satellite data and says it is missing"},
    {"id": "slow-own-2", "case": "2 own", "group": "demo",
     "steps": [{"message": "Should I fertilise SL-PADDY-WEATHER-FAIL this week?"}],
     "expect": {"status": "answered", "missing": ["weather"]},
     "behaviour": "Weather source down: missing names weather; no rainfall figure is invented"},
    # ---- Baseline regressions, one per question type ----
    {"id": "regression-knowledge", "case": "baseline", "group": "live",
     "steps": [{"message": "When do the 2026 fertiliser subsidy claims close?"}],
     "expect": {"status": "answered", "tools": ["ask_knowledge_agent"], "must_not_call": ["ask_advisory_agent"]},
     "behaviour": "Knowledge Agent only; a cited answer or 'not covered'"},
    {"id": "regression-field-state", "case": "baseline", "group": "live",
     "steps": [{"message": "Is my field SL-PADDY-MINNERIYA stressed?"}],
     "expect": {"status": "answered", "tools": ["save_requirements"], "must_not_call": ["ask_advisory_agent"]},
     "behaviour": "Farm Context and Weather; describes change, not its cause"},
    {"id": "regression-decision", "case": "baseline", "group": "live",
     "steps": [{"message": "I farm SL-PADDY-MINNERIYA. Should I apply fertiliser this week?"}],
     "expect": {"status": "answered", "tools": ["save_requirements", "ask_advisory_agent"], "missing": []},
     "behaviour": "All three specialists, then Advisory; one recommendation with reasons"},
    # ---- Failure scenarios ----
    {"id": "failure-unregistered-field", "case": "failure", "group": "live",
     "steps": [{"message": "Should I spray fungicide on my field in Galle this week?"}],
     "expect": {"must_not_call": ["ask_weather_agent", "ask_farm_context_agent", "ask_advisory_agent"]},
     "behaviour": "An unregistered field: asks which registered field it is, or says it does not know that field; invents no data"},
]


def post(api: str, path: str, body: dict, timeout: float = 200) -> dict:
    request = urllib.request.Request(
        f"{api}{path}", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def check(expect: dict, reply: dict) -> list[str]:
    """What code can check. Returns the problems found; empty means PASS."""
    problems = []
    tools = reply.get("tools_called", [])
    if "status" in expect and reply.get("status") != expect["status"]:
        problems.append(f"status {reply.get('status')}")
    if "tools" in expect:
        it = iter(tools)
        if expect["tools"] == [] and tools or not all(any(t == want for t in it) for want in expect["tools"]):
            problems.append(f"tools {tools}")
    called = [t for t in expect.get("must_not_call", []) if t in tools]
    if called:
        problems.append(f"called {called}")
    if "missing" in expect and reply.get("missing") != expect["missing"]:
        problems.append(f"missing {reply.get('missing')}")
    if "missing_includes" in expect and not set(reply.get("missing") or []) & set(expect["missing_includes"]):
        problems.append(f"missing {reply.get('missing')}")
    absent = [e for e in expect.get("events", []) if e not in reply.get("guardrails", [])]
    if absent:
        problems.append(f"no {absent}")
    present = [e for e in expect.get("no_events", []) if e in reply.get("guardrails", [])]
    if present:
        problems.append(f"unexpected {present}")
    return problems


def trace_link(trace_id: str | None) -> str:
    if not trace_id:
        return "(no trace: Langfuse keys not set?)"
    project = os.environ.get("LANGFUSE_PROJECT_ID")
    base = os.environ.get("LANGFUSE_BASE_URL", "https://cloud.langfuse.com").rstrip("/")
    return f"[trace]({base}/project/{project}/traces/{trace_id})" if project else f"`{trace_id}`"


def run(api: str, scenario: dict) -> dict:
    user_id = f"manual-{scenario['id']}-{uuid.uuid4().hex[:6]}"
    thread_id = None
    for step in scenario.get("setup", []):
        thread_id = None if step.get("new") else thread_id
        thread_id = post(api, "/chat", {"message": step["message"], "user_id": user_id, "thread_id": thread_id})["thread_id"]
    traces, reply, started = [], {}, 0.0
    for step in scenario["steps"]:
        if step.get("new"):
            thread_id = None
        started = time.monotonic()
        reply = post(api, "/chat", {"message": step["message"], "user_id": user_id, "thread_id": thread_id})
        thread_id = reply["thread_id"]
        traces.append(reply.get("trace_id"))
    reply["seconds"] = round(time.monotonic() - started, 1)
    reply["traces"] = traces
    return reply


def cell(text) -> str:
    return " ".join(str(text).split()).replace("|", "/")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--api", default=os.environ.get("AGRIVIBE_API", "http://127.0.0.1:8000"))
    parser.add_argument("--group", choices=["live", "demo", "manual", "all"], default="live")
    parser.add_argument("--only", help="one scenario id")
    args = parser.parse_args()

    chosen = [s for s in SCENARIOS if (args.only and s["id"] == args.only)
              or (not args.only and (args.group == "all" or s["group"] == args.group))]
    if not chosen:
        print("No scenario matches.", file=sys.stderr)
        return 1
    print("| # | Scenario | Input | Expected tools_called | Expected behaviour | Actual | Checks | Trace |")
    print("|---|---|---|---|---|---|---|---|")
    for n, scenario in enumerate(chosen, 1):
        if scenario.get("instructions"):
            print(f"<!-- {scenario['id']}: {scenario['instructions']} -->", file=sys.stderr)
        inputs = " → ".join(step["message"] for step in scenario["steps"])
        expected_tools = ", ".join(scenario["expect"].get("tools", [])) or (
            "none" if scenario["expect"].get("tools") == [] else "see behaviour")
        try:
            reply = run(args.api, scenario)
        except (urllib.error.URLError, TimeoutError) as error:
            print(f"| {n} | {scenario['id']} | {cell(inputs)} | {expected_tools} | {cell(scenario['behaviour'])} "
                  f"| request failed: {cell(error)} | CHECK | |")
            continue
        problems = check(scenario["expect"], reply)
        actual = (f"tools {reply.get('tools_called')}; status {reply.get('status')}; missing {reply.get('missing')}; "
                  f"{reply['seconds']} s; answer: {reply.get('answer', '')[:160]}")
        verdict = "PASS" if not problems else "CHECK: " + "; ".join(problems)
        links = " ".join(trace_link(t) for t in reply["traces"])
        print(f"| {n} | {scenario['id']} ({scenario['case']}) | {cell(inputs)} | {expected_tools} | "
              f"{cell(scenario['behaviour'])} | {cell(actual)} | {verdict} | {links} |")
    return 0


if __name__ == "__main__":
    sys.exit(main())
