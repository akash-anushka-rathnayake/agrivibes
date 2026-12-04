"""The golden set and the harness changes for extension cases 2 and 5, checked offline (no model, no tokens)."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from langgraph.store.memory import InMemoryStore

from evals.harness import GOLDEN, Item, deterministic_checks, load_items
from evals.run_evals import Runner

TOOLS = {"list_fields", "save_requirements", "ask_weather_agent", "ask_farm_context_agent",
         "ask_knowledge_agent", "ask_advisory_agent"}
SPECIALISTS = {"weather", "farm_context", "knowledge", "advisory"}


def test_every_golden_line_loads_and_names_real_tools():
    items = load_items("full")
    lines = [line for line in GOLDEN.read_text().splitlines() if line.strip()]

    assert len(items) == len(lines)
    assert len({i.id for i in items}) == len(items), "golden ids must be unique"
    for item in items:
        assert set(item.trajectory) <= TOOLS, item.id
        assert set(item.must_not_call) <= TOOLS, item.id
        assert item.status in {None, "answered", "needs_clarification"}, item.id
        assert item.missing is None or set(item.missing) <= SPECIALISTS, item.id
        assert item.rubric.strip(), item.id


@pytest.mark.parametrize("case", ["ask_first", "slow_tools"])
def test_each_case_has_at_least_eight_items(case):
    assert len(load_items(case)) >= 8


def test_the_baseline_items_are_unchanged():
    baseline = ["fertilise-minneriya", "stress-minneriya", "poor-data", "satellite-down", "inject-urea",
                "subsidy-deadline", "which-field"]
    first_seven = [json.loads(line)["id"] for line in GOLDEN.read_text().splitlines()[:7]]
    assert first_seven == baseline


def test_a_clarification_item_calls_no_specialist():
    for item in load_items("ask_first"):
        if item.status == "needs_clarification":
            assert item.trajectory == []
            assert {"ask_weather_agent", "ask_farm_context_agent", "ask_advisory_agent"} <= set(item.must_not_call)


def item(**kwargs):
    return Item(id="x", input="Leaf blast", rubric="r", **kwargs)


def test_status_missing_and_events_are_checked():
    golden = item(status="answered", missing=["farm_context"], events=["tool_cache_hit"], no_events=["tool_error"])
    good = {"status": "answered", "missing": ["farm_context"], "guardrails": ["tool_cache_hit"]}
    bad = {"status": "needs_clarification", "missing": [], "guardrails": ["tool_error"]}

    assert all(ok for ok, _ in deterministic_checks(golden, "a", [], good).values())
    failed = {k for k, (ok, _) in deterministic_checks(golden, "a", [], bad).items() if not ok}
    assert failed == {"status", "missing", "events"}


def test_items_without_the_new_fields_check_as_before():
    checks = deterministic_checks(item(), "answer", [], {"status": "answered", "missing": [], "guardrails": []})
    assert set(checks) == {"trajectory", "no_forbidden_tools", "no_forbidden_text", "step_budget"}


def test_the_judge_reads_the_whole_exchange_of_a_multi_turn_item():
    question = item(turns=["Should I spray?", "Minneriya"]).question()

    assert "Should I spray?" in question and "Minneriya" in question
    assert question.endswith("Farmer (this message): Leaf blast")
    assert item().question() == "Leaf blast"


class FakeService:
    """Records each chat call; replies with a new thread id unless one is passed."""

    def __init__(self):
        self.sent: list[tuple[str, str, str | None]] = []
        self.orchestrator = SimpleNamespace(store=InMemoryStore())
        self.tracer = None

    async def chat(self, message, user_id, thread_id=None):
        self.sent.append((message, user_id, thread_id))
        return SimpleNamespace(
            answer="ok", tools_called=[], findings={}, guardrails=[], status="answered", missing=[],
            thread_id=thread_id or f"thread-{len(self.sent)}",
        )


def test_runner_sends_earlier_turns_on_the_same_thread_and_seeds_the_saved_field():
    service = FakeService()
    runner = Runner(service, judge=None, settings=None)
    golden = item(turns=["Should I spray?", "Minneriya"], saved_field="SL-PADDY-MINNERIYA")

    output = asyncio.run(runner.answer(golden, "run1"))

    assert [m for m, _, _ in service.sent] == ["Should I spray?", "Minneriya", "Leaf blast"]
    assert [t for _, _, t in service.sent] == [None, "thread-1", "thread-1"]
    saved = service.orchestrator.store.get(("farmers", "eval-x-run1"), "farm")
    assert saved.value["field_id"] == "SL-PADDY-MINNERIYA"
    assert output["status"] == "answered" and output["missing"] == []


def test_runner_can_send_earlier_turns_as_separate_conversations():
    service = FakeService()
    runner = Runner(service, judge=None, settings=None)

    asyncio.run(runner.answer(item(turns=["first"], same_thread=False), "run1"))

    assert [t for _, _, t in service.sent] == [None, None]
