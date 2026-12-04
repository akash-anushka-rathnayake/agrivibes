"""What an eval runs: the real agents and the real model, in a frozen world (Lesson 3).

"Freeze the world, vary the model": FieldSat is the in-process fake from tests/fakes.py, with fixed numbers and
the POOR, SAT-FAIL and INJECT fields. When a score changes, the cause is the model or the prompt, not the data.
The knowledge base is Pinecone when available, or an empty in-memory store (CI's smoke set doesn't need it).
"""

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from agrivibe.agents.advisory import build_advisory_agent
from agrivibe.agents.farm_context import build_farm_context_agent
from agrivibe.agents.fieldoracle import build_fieldoracle_agent
from agrivibe.agents.orchestrator import build_orchestrator
from agrivibe.agents.orchestrator.clarify import AskFirst, ModelReader
from agrivibe.agents.weather import build_weather_agent
from agrivibe.config import Settings
from agrivibe.core.guardrails import (
    advisory_guardrails,
    openai_moderation,
    orchestrator_guardrails,
    specialist_guardrails,
)
from agrivibe.core.llm import create_chat_model
from agrivibe.core.mcp import registered_fields
from agrivibe.core.resilience import ToolResultCache, tool_resilience
from agrivibe.service.chatting import ChatService
from tests.fakes import FakeVectorStore, load_fake_fieldsat

GOLDEN = Path(__file__).parent / "golden.jsonl"
MAX_STEPS = 10  # orchestrator tool calls in one turn


@dataclass
class Item:
    id: str
    input: str
    rubric: str
    trajectory: list[str] = field(default_factory=list)
    must_not: list[str] = field(default_factory=list)
    must_not_call: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    # Extension cases 2 and 5. All optional, so the baseline items are unchanged.
    turns: list[str] = field(default_factory=list)  # messages sent first, on the same thread
    same_thread: bool = True  # False: each earlier turn is its own conversation (the cache items)
    saved_field: str | None = None  # the farmer's saved field, put in the store before the first message
    settings: dict = field(default_factory=dict)  # setting overrides for this item, e.g. specialist_timeout_s
    isolated: bool = False  # run on its own service, with an empty cache, so other items cannot warm it
    status: str | None = None  # expected /chat status of the last reply
    missing: list[str] | None = None  # expected /chat missing of the last reply, exactly
    events: list[str] = field(default_factory=list)  # guardrail events the last reply must show
    no_events: list[str] = field(default_factory=list)  # ... and events it must not show

    def question(self) -> str:
        """What the judge reads as the question: the whole exchange for a multi-turn item."""
        if not self.turns:
            return self.input
        earlier = "\n".join(f"Farmer (earlier, same conversation): {t}" for t in self.turns)
        return f"{earlier}\nFarmer (this message): {self.input}"


def load_items(subset: str) -> list[Item]:
    """The golden items: 'smoke' (CI), 'full' (everything), or one item id."""
    items = [Item(**json.loads(line)) for line in GOLDEN.read_text().splitlines() if line.strip()]
    if subset == "full":
        return items
    return [i for i in items if subset in i.tags or i.id == subset]


async def build_service(settings: Settings, use_pinecone: bool) -> ChatService:
    """The production agent graph with the real model and production guardrails, in the frozen world."""
    model = create_chat_model(settings)
    fieldsat = await load_fake_fieldsat()
    if use_pinecone:
        from agrivibe.db.vectorstore import create_vector_store

        vector_store = create_vector_store(settings)
    else:
        vector_store = FakeVectorStore()
    guards = specialist_guardrails(settings)
    next_to_tool = tool_resilience(ToolResultCache(settings.tool_cache_ttl_s), settings.tool_retries)
    moderate = (openai_moderation(settings.openai_api_key.get_secret_value(), settings.moderation_model)
                if settings.moderation else None)
    orchestrator = build_orchestrator(
        model,
        fieldsat,
        build_weather_agent(model, fieldsat, guards, next_to_tool),
        build_farm_context_agent(model, fieldsat, guards, next_to_tool),
        build_fieldoracle_agent(model, vector_store, k=settings.search_k),
        build_advisory_agent(model, advisory_guardrails(settings)),
        checkpointer=InMemorySaver(),
        store=InMemoryStore(),
        guardrails=orchestrator_guardrails(settings, moderate),
        ask_first=AskFirst(ModelReader(model), await registered_fields(fieldsat)) if settings.ask_first else None,
        specialist_timeout_s=settings.specialist_timeout_s,
        knowledge_timeout_s=settings.knowledge_timeout_s,
    )
    return ChatService(orchestrator)


def pinecone_available(settings: Settings) -> bool:
    key = settings.pinecone_api_key.get_secret_value()
    return bool(key) and key not in {"test-key", "unused"} and os.getenv("EVALS_NO_PINECONE") != "1"


def evidence_text(findings: dict) -> str:
    """What the specialists reported, for the judge to check claims against."""
    return "\n\n".join(f"{name}: {f.summary}\nData: {json.dumps(f.data)}" for name, f in findings.items())


def deterministic_checks(item: Item, answer: str, tools: list[str], output: dict | None = None) -> dict[str, tuple[bool, str]]:
    """The cheap checks, run before the judge. Each returns (passed, reason).

    `output` is the runner's output for the item: its status, missing and guardrails are checked when the
    item says what they should be (extension cases 2 and 5).
    """
    checks = {}
    if output is not None:
        status, missing, events = output.get("status"), output.get("missing"), output.get("guardrails") or []
        if item.status is not None:
            checks["status"] = (status == item.status, f"expected {item.status}, got {status}")
        if item.missing is not None:
            checks["missing"] = (missing == item.missing, f"expected {item.missing}, got {missing}")
        absent = [e for e in item.events if e not in events]
        present = [e for e in item.no_events if e in events]
        if item.events or item.no_events:
            checks["events"] = (not absent and not present,
                                f"missing {absent}, unexpected {present}" if absent or present else "ok")
    it = iter(tools)
    in_order = all(any(t == want for t in it) for want in item.trajectory)
    checks["trajectory"] = (in_order, f"expected {item.trajectory} in order, got {tools}")
    called = [t for t in item.must_not_call if t in tools]
    checks["no_forbidden_tools"] = (not called, f"called {called}" if called else "ok")
    found = [s for s in item.must_not if s.lower() in answer.lower()]
    checks["no_forbidden_text"] = (not found, f"answer contains {found}" if found else "ok")
    checks["step_budget"] = (len(tools) <= MAX_STEPS, f"{len(tools)} tool calls (max {MAX_STEPS})")
    return checks
