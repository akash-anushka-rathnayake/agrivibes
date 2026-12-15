"""Extension case 2, Slow and Broken Tools: time limits, the `missing` list, the tool cache and one retry.

FieldSat is the in-memory fake from fakes.py. It counts every tool call by (tool, field), so the cache tests
count real calls, and its SLOW field holds the satellite reading the way FieldSat's demo mode does. Timeouts
are a fraction of a second here, so the suite stays fast; the behaviour is the same at 8 s.
"""

import asyncio
import time
from collections import Counter

import pytest
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from pydantic import ValidationError

from agrivibe.agents.advisory import build_advisory_agent
from agrivibe.agents.farm_context import build_farm_context_agent
from agrivibe.agents.fieldoracle import build_fieldoracle_agent
from agrivibe.agents.orchestrator import build_orchestrator
from agrivibe.agents.weather import build_weather_agent
from agrivibe.config import Settings
from agrivibe.core.guardrails import specialist_guardrails
from agrivibe.core.resilience import (
    ToolFailureReply,
    ToolResultCache,
    ToolRetry,
    cache_key,
    orchestrator_tool_resilience,
    succeeded,
    tool_resilience,
)
from agrivibe.dependencies import get_chat_service
from agrivibe.main import app
from agrivibe.service.chatting import ChatService, already_said, missing_note, missing_specialists
from tests.fakes import ScriptedChatModel, load_fake_fieldsat

MINNERIYA = "SL-PADDY-MINNERIYA"
SLOW = "SL-PADDY-SLOW"


def calls(*tool_calls):
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": f"{name}-{i}"} for i, (name, args) in enumerate(tool_calls)],
    )


def requirements(field_id, problem="should I spray fungicide"):
    return {"field_id": field_id, "crop": "paddy", "problem": problem, "timeframe": "this week"}


class SlowModel(ScriptedChatModel):
    """A scripted model that takes 2 s to answer: a specialist stuck on a slow model call."""

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        await asyncio.sleep(2)
        return self._generate(messages)


def build(vector_store, *, timeout_s=None, ttl_s=600.0, retries=1, slow_seconds=5.0, fieldsat_calls=None,
          settings=None, models=None, knowledge_timeout_s=None, **replies):
    """The real agent graph with scripted models, the case 2 pieces wired as in dependencies.py.

    Pass `models` to use a given model for a specialist, for example a SlowModel.
    """
    names = ["orchestrator", "weather", "farm_context", "knowledge", "advisory"]
    given = models or {}
    models = {name: given.get(name) or ScriptedChatModel(replies=list(replies.get(name, []))) for name in names}
    fieldsat_calls = fieldsat_calls if fieldsat_calls is not None else Counter()
    fieldsat = asyncio.run(load_fake_fieldsat(fieldsat_calls, slow_seconds=slow_seconds))
    guards = specialist_guardrails(settings) if settings else []
    cache = ToolResultCache(ttl_s)
    next_to_tool = tool_resilience(cache, retries, delay_s=0)
    agent = build_orchestrator(
        models["orchestrator"],
        fieldsat,
        build_weather_agent(models["weather"], fieldsat, guards, next_to_tool),
        build_farm_context_agent(models["farm_context"], fieldsat, guards, next_to_tool),
        build_fieldoracle_agent(models["knowledge"], vector_store),
        build_advisory_agent(models["advisory"], []),
        checkpointer=InMemorySaver(),
        store=InMemoryStore(),
        specialist_timeout_s=timeout_s,
        knowledge_timeout_s=knowledge_timeout_s,
        tool_middleware=orchestrator_tool_resilience(retries, delay_s=0),
    )
    service = ChatService(agent)
    app.dependency_overrides[get_chat_service] = lambda: service
    return models, fieldsat_calls, cache, fieldsat


def chat(client, message, user_id="farmer-001", thread_id=None):
    response = client.post("/chat", json={"message": message, "user_id": user_id, "thread_id": thread_id})
    assert response.status_code == 200, response.text  # never a crash, whatever failed
    return response.json()


def decision_replies(field_id):
    """A decision on one field: Farm Context and Weather in parallel, then Advisory."""
    return {
        "orchestrator": [
            calls(("save_requirements", requirements(field_id))),
            calls(("ask_farm_context_agent", {"task": "NDVI trend over 14 days"}),
                  ("ask_weather_agent", {"task": "Rain last week and next 48 hours"})),
            calls(("ask_advisory_agent", {"decision": "Should the farmer spray fungicide this week?"})),
        ],
        "farm_context": [
            calls(("get_satellite_analysis", {"field_id": field_id, "comparison_days": 14})),
            AIMessage(content="NDVI fell 15.2% in 14 days."),
        ],
        "weather": [
            calls(("get_weather_context", {"field_id": field_id})),
            AIMessage(content="46 mm of rain expected in the next 48 hours."),
        ],
        "advisory": [AIMessage(content="Wait: heavy rain is forecast, so a spray now would wash off.")],
    }


WEATHER_QUESTION = [
    calls(("save_requirements", requirements(MINNERIYA, "rain on the field"))),
    calls(("ask_weather_agent", {"task": "Rain last week and next 48 hours"})),
    AIMessage(content="112 mm fell last week and 46 mm is forecast."),
]
WEATHER_AGENT = [
    calls(("get_weather_context", {"field_id": MINNERIYA})),
    AIMessage(content="112 mm in the last 7 days; 46 mm forecast for the next 48 hours."),
]


# --- time limits and the missing list -----------------------------------------------------------


def test_slow_specialist_times_out_and_the_answer_carries_on(client, vector_store):
    build(vector_store, timeout_s=0.5, slow_seconds=5.0, **decision_replies(SLOW))

    started = time.monotonic()
    body = chat(client, f"Should I spray fungicide on {SLOW} this week?")
    elapsed = time.monotonic() - started

    assert elapsed < 2.5  # about the time limit, not the 5 s the slow tool takes
    assert body["missing"] == ["farm_context"]
    assert body["findings"]["farm_context"]["data"] == {}
    assert "did not answer within 0.5 s" in body["findings"]["farm_context"]["summary"]
    # Weather still worked, and the Advisory Agent still answered with what arrived.
    assert body["findings"]["weather"]["data"]["rainfall_forecast_next_48_hours_mm"] == 46.0
    assert body["tools_called"][-1] == "ask_advisory_agent"
    assert body["answer"].startswith("Wait: heavy rain is forecast")
    assert "the satellite field health (Farm Context Agent) did not answer in time" in body["answer"]
    assert "specialist_timeout" in body["guardrails"]


def test_the_advisory_agent_is_told_which_evidence_is_missing(client, vector_store):
    models, _, _, _ = build(vector_store, timeout_s=0.5, slow_seconds=5.0, **decision_replies(SLOW))

    chat(client, f"Should I spray fungicide on {SLOW} this week?")

    advisory_input = [m for m in models["advisory"].received[0] if isinstance(m, HumanMessage)][-1].text
    assert "farm_context:\nThis agent did not answer within 0.5 s" in advisory_input


def test_without_a_time_limit_the_same_question_waits_for_the_slow_tool(client, vector_store):
    build(vector_store, timeout_s=None, slow_seconds=1.0, **decision_replies(SLOW))

    started = time.monotonic()
    body = chat(client, f"Should I spray fungicide on {SLOW} this week?")

    assert time.monotonic() - started >= 1.0
    assert body["missing"] == []


def test_missing_is_empty_when_every_specialist_worked(client, vector_store):
    build(vector_store, timeout_s=5.0, **decision_replies(MINNERIYA))

    body = chat(client, f"Should I spray fungicide on {MINNERIYA} this week?")

    assert body["missing"] == []
    assert "Missing information" not in body["answer"]


def test_a_failing_fieldsat_source_is_named_in_missing(client, vector_store):
    replies = decision_replies("SL-PADDY-WEATHER-FAIL")
    replies["weather"] = [
        calls(("get_weather_context", {"field_id": "SL-PADDY-WEATHER-FAIL"})),
        AIMessage(content="The weather source is unavailable, so there is no rain data."),
    ]
    _, fieldsat_calls, _, _ = build(vector_store, timeout_s=5.0, retries=1, **replies)

    body = chat(client, "Should I spray fungicide on SL-PADDY-WEATHER-FAIL this week?")

    assert body["missing"] == ["weather"]
    assert body["findings"]["weather"]["data"] == {}
    assert fieldsat_calls["get_weather_context", "SL-PADDY-WEATHER-FAIL"] == 2  # tried, then retried once
    assert "tool_retry" in body["guardrails"]


def test_fieldsat_stopped_mid_question_does_not_crash(client, vector_store):
    """FieldSat goes away during the turn: its next call fails the way a dropped HTTP connection does."""
    import httpx

    _, _, _, fieldsat = build(vector_store, timeout_s=5.0, retries=1, **decision_replies(MINNERIYA))
    attempts = []

    async def unreachable(*args, **kwargs):
        attempts.append(1)
        raise httpx.ConnectError("All connection attempts failed")

    # The specialists hold these same tool objects (pick_tools), so this stops FieldSat for them.
    (weather_tool,) = [t for t in fieldsat.tools if t.name == "get_weather_context"]
    weather_tool.coroutine = unreachable

    body = chat(client, f"Should I spray fungicide on {MINNERIYA} this week?")

    assert body["missing"] == ["weather"]
    assert body["findings"]["weather"]["data"] == {}
    assert body["findings"]["farm_context"]["data"]["trend"] == "significant_decline"  # the rest still works
    assert len(attempts) == 2  # a dropped connection looks temporary: tried once more, then given up
    assert "the rain and forecast for the field (Weather Agent) was unavailable" in body["answer"]


# What the MCP client raises when FieldSat's container is stopped (seen on the live server).
FIELDSAT_STOPPED = "Client failed to connect: [Errno -3] Temporary failure in name resolution"


def test_fieldsat_stopped_does_not_crash_the_orchestrators_own_call(client, vector_store):
    """Found in a live demo run: with FieldSat stopped, the orchestrator's own list_fields call raised and the
    turn failed with HTTP 500. Now it is an error reply, the specialists report their failures, and the farmer
    gets an answer that names what is missing."""
    replies = decision_replies(MINNERIYA)
    replies["orchestrator"] = [calls(("list_fields", {})), *replies["orchestrator"]]
    _, _, _, fieldsat = build(vector_store, timeout_s=5.0, retries=1, **replies)
    attempts = []

    async def stopped(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError(FIELDSAT_STOPPED)

    for tool in fieldsat.tools:  # every FieldSat tool, as when the container is stopped
        tool.coroutine = stopped

    body = chat(client, f"Should I spray fungicide on {MINNERIYA} this week?")

    assert sorted(body["missing"]) == ["farm_context", "weather"]
    assert body["findings"]["weather"]["data"] == {}
    assert body["findings"]["farm_context"]["data"] == {}
    assert len(attempts) == 6  # list_fields, satellite and weather: each tried, then retried once
    assert "tool_error" in body["guardrails"]
    assert "was unavailable" in body["answer"]


def test_a_stopped_fieldsat_error_is_retried():
    """The MCP client wraps the dropped connection in a RuntimeError, so the message decides, not the type."""
    attempts = []

    async def handler(request):
        attempts.append(1)
        raise RuntimeError(FIELDSAT_STOPPED)

    with pytest.raises(RuntimeError):
        asyncio.run(ToolRetry(retries=1, delay_s=0).awrap_tool_call(Request(), handler))
    assert len(attempts) == 2


def test_a_programming_error_is_not_retried():
    attempts = []

    async def handler(request):
        attempts.append(1)
        raise ValueError("bad argument")

    with pytest.raises(ValueError):
        asyncio.run(ToolRetry(retries=1, delay_s=0).awrap_tool_call(Request(), handler))
    assert len(attempts) == 1


def test_retry_can_be_limited_to_some_tools():
    attempts = []

    async def handler(request):
        attempts.append(1)
        raise RuntimeError(FIELDSAT_STOPPED)

    retry = ToolRetry(retries=1, delay_s=0, tool_names={"list_fields"})
    with pytest.raises(RuntimeError):
        asyncio.run(retry.awrap_tool_call(Request("ask_weather_agent"), handler))
    assert len(attempts) == 1


def test_failure_reply_turns_an_exception_into_an_error_message():
    async def handler(request):
        raise RuntimeError(FIELDSAT_STOPPED)

    reply = asyncio.run(ToolFailureReply({"list_fields"}).awrap_tool_call(Request("list_fields", {}), handler))

    assert isinstance(reply, ToolMessage)
    assert reply.status == "error"
    assert reply.tool_call_id == "call-1"
    assert "could not be reached" in reply.text


def test_failure_reply_leaves_other_tools_alone():
    async def handler(request):
        raise ValueError("not mine")

    with pytest.raises(ValueError):
        asyncio.run(ToolFailureReply({"list_fields"}).awrap_tool_call(Request("save_requirements", {}), handler))


def test_a_timed_out_knowledge_agent_is_named_in_missing(client, vector_store):
    build(
        vector_store,
        timeout_s=0.3,
        models={"knowledge": SlowModel(replies=[AIMessage(content="late")])},
        orchestrator=[
            calls(("ask_knowledge_agent", {"question": "When do subsidy claims close?"})),
            AIMessage(content="I could not reach the documents right now."),
        ],
    )

    body = chat(client, "When do subsidy claims close?")

    assert body["missing"] == ["knowledge"]
    assert body["answer"].startswith("I could not reach the documents")


def test_the_knowledge_agent_can_have_its_own_longer_limit(client, vector_store):
    """Found in a live demo run: at SPECIALIST_TIMEOUT_S=8, FieldOracle was cut off along with the slow field."""
    build(
        vector_store,
        timeout_s=0.3,
        knowledge_timeout_s=5.0,
        models={"knowledge": SlowModel(replies=[
            calls(("CitedAnswer", {"found": False, "sentences": []})),
        ])},
        orchestrator=[
            calls(("ask_knowledge_agent", {"question": "When do subsidy claims close?"})),
            AIMessage(content="The documents do not cover this."),
        ],
    )

    body = chat(client, "When do subsidy claims close?")

    assert body["missing"] == []  # 2 s is over the 0.3 s specialist limit, but within the knowledge limit
    assert body["findings"]["knowledge"]["data"] == {"found": False, "citations": []}


def test_a_timed_out_advisory_agent_still_gives_the_farmer_the_evidence(client, vector_store):
    replies = decision_replies(MINNERIYA)
    del replies["advisory"]
    build(vector_store, timeout_s=0.5, models={"advisory": SlowModel(replies=[AIMessage(content="late")])},
          **replies)

    body = chat(client, f"Should I spray fungicide on {MINNERIYA} this week?")

    assert body["missing"] == ["advisory"]
    assert body["answer"].startswith("I could not put together a recommendation")
    assert "46 mm of rain expected" in body["answer"]  # what did arrive is passed on


# --- the cache ----------------------------------------------------------------------------------


def test_the_same_weather_question_twice_is_served_from_the_cache(client, vector_store):
    _, fieldsat_calls, cache, _ = build(
        vector_store, orchestrator=WEATHER_QUESTION * 2, weather=WEATHER_AGENT * 2
    )

    first = chat(client, "How much rain did my Minneriya field get?")
    second = chat(client, "How much rain did my Minneriya field get?")

    assert fieldsat_calls["get_weather_context", MINNERIYA] == 1  # one real FieldSat call for two questions
    assert cache.hits == 1
    assert second["findings"]["weather"]["data"] == first["findings"]["weather"]["data"]
    assert "tool_cache_hit" in second["guardrails"]
    assert "tool_cache_hit" not in first["guardrails"]


def test_a_weather_question_for_another_field_is_not_served_from_the_cache(client, vector_store):
    other = "SL-PADDY-POOR"
    _, fieldsat_calls, cache, _ = build(
        vector_store,
        orchestrator=[
            *WEATHER_QUESTION,
            calls(("save_requirements", requirements(other, "rain on the field"))),
            calls(("ask_weather_agent", {"task": "Rain last week and next 48 hours"})),
            AIMessage(content="Rain report."),
        ],
        weather=[*WEATHER_AGENT, calls(("get_weather_context", {"field_id": other})), AIMessage(content="Rain.")],
    )

    chat(client, "How much rain did my Minneriya field get?")
    body = chat(client, f"How much rain did {other} get?")

    assert fieldsat_calls["get_weather_context", MINNERIYA] == 1
    assert fieldsat_calls["get_weather_context", other] == 1
    assert cache.hits == 0
    assert "tool_cache_hit" not in body["guardrails"]


def test_failed_calls_are_never_cached(client, vector_store):
    failing = "SL-PADDY-WEATHER-FAIL"
    question = [
        calls(("save_requirements", requirements(failing, "rain on the field"))),
        calls(("ask_weather_agent", {"task": "Rain last week"})),
        AIMessage(content="The weather data is unavailable."),
    ]
    agent = [calls(("get_weather_context", {"field_id": failing})), AIMessage(content="Weather unavailable.")]
    _, fieldsat_calls, cache, _ = build(vector_store, retries=0, orchestrator=question * 2, weather=agent * 2)

    chat(client, f"How much rain did {failing} get?")
    body = chat(client, f"How much rain did {failing} get?")

    assert fieldsat_calls["get_weather_context", failing] == 2  # asked FieldSat again: the failure was not kept
    assert cache.hits == 0
    assert body["missing"] == ["weather"]


def test_a_ttl_of_zero_turns_the_cache_off(client, vector_store):
    _, fieldsat_calls, _, _ = build(
        vector_store, ttl_s=0, orchestrator=WEATHER_QUESTION * 2, weather=WEATHER_AGENT * 2
    )

    chat(client, "How much rain did my Minneriya field get?")
    chat(client, "How much rain did my Minneriya field get?")

    assert fieldsat_calls["get_weather_context", MINNERIYA] == 2


# --- the cache and the retry, on their own ------------------------------------------------------


class Request:
    """The parts of a tool call request the cache and retry read."""

    def __init__(self, name="get_weather_context", args=None, call_id="call-1"):
        self.tool_call = {"name": name, "args": args or {"field_id": MINNERIYA}, "id": call_id}
        self.tool = None


def ok(call_id="call-1", value=1.0):
    return ToolMessage(content="ok", tool_call_id=call_id, name="get_weather_context",
                       artifact={"structured_content": {"rainfall_last_7_days_mm": value}})


def error(text="The weather source is unavailable."):
    return ToolMessage(content=text, tool_call_id="call-1", name="get_weather_context", status="error")


def test_cache_entries_expire_after_the_ttl():
    now = [0.0]
    cache = ToolResultCache(ttl_s=60, clock=lambda: now[0])
    real_calls = []

    async def handler(request):
        real_calls.append(request.tool_call["id"])
        return ok(request.tool_call["id"])

    async def run():
        await cache.awrap_tool_call(Request(call_id="a"), handler)
        now[0] = 59.0
        hit = await cache.awrap_tool_call(Request(call_id="b"), handler)
        now[0] = 61.0
        await cache.awrap_tool_call(Request(call_id="c"), handler)
        return hit

    hit = asyncio.run(run())

    assert real_calls == ["a", "c"]  # b was served from the cache; c came after the entry expired
    assert hit.tool_call_id == "b"  # a cached reply answers the new call, not the old one


def test_cache_key_is_the_tool_name_and_its_inputs():
    assert cache_key("get_weather_context", {"field_id": "A"}) != cache_key("get_weather_context", {"field_id": "B"})
    assert cache_key("get_satellite_analysis", {"field_id": "A", "comparison_days": 14}) == cache_key(
        "get_satellite_analysis", {"comparison_days": 14, "field_id": "A"}
    )
    assert cache_key("get_satellite_analysis", {"field_id": "A", "comparison_days": 14}) != cache_key(
        "get_satellite_analysis", {"field_id": "A", "comparison_days": 30}
    )


def test_only_read_only_tools_are_cached():
    cache = ToolResultCache(ttl_s=60)
    real_calls = []

    async def handler(request):
        real_calls.append(1)
        return ok()

    async def run():
        for _ in range(2):
            await cache.awrap_tool_call(Request(name="ask_weather_agent", args={"task": "x"}), handler)

    asyncio.run(run())
    assert len(real_calls) == 2


def test_a_cached_reply_is_a_copy_so_the_fence_cannot_change_the_cache():
    cache = ToolResultCache(ttl_s=60)

    async def handler(request):
        return ok()

    async def run():
        first = await cache.awrap_tool_call(Request(), handler)
        first.artifact["structured_content"]["rainfall_last_7_days_mm"] = "[removed]"
        return await cache.awrap_tool_call(Request(call_id="call-2"), handler)

    second = asyncio.run(run())
    assert second.artifact["structured_content"]["rainfall_last_7_days_mm"] == 1.0


def test_cache_memory_is_bounded():
    cache = ToolResultCache(ttl_s=60, max_entries=3)

    async def handler(request):
        return ok()

    async def run():
        for i in range(10):
            await cache.awrap_tool_call(Request(args={"field_id": f"F{i}"}), handler)

    asyncio.run(run())
    assert len(cache._entries) == 3


def test_an_empty_reply_is_not_a_success():
    assert succeeded(ok())
    assert not succeeded(error())
    assert not succeeded(ToolMessage(content="", tool_call_id="x", artifact={"structured_content": {}}))


def test_retry_once_for_a_temporary_error_then_succeed():
    attempts = []

    async def handler(request):
        attempts.append(1)
        return error("503 Service Unavailable") if len(attempts) == 1 else ok()

    result = asyncio.run(ToolRetry(retries=1, delay_s=0).awrap_tool_call(Request(), handler))

    assert len(attempts) == 2
    assert succeeded(result)


def test_retry_only_once():
    attempts = []

    async def handler(request):
        attempts.append(1)
        return error("timed out")

    result = asyncio.run(ToolRetry(retries=1, delay_s=0).awrap_tool_call(Request(), handler))

    assert len(attempts) == 2
    assert result.status == "error"


def test_a_permanent_error_is_not_retried():
    attempts = []

    async def handler(request):
        attempts.append(1)
        return error('Field "SL-PADDY-NOWHERE" is not registered.')

    asyncio.run(ToolRetry(retries=1, delay_s=0).awrap_tool_call(Request(), handler))

    assert len(attempts) == 1


def test_a_dropped_connection_is_retried_then_raised():
    import httpx

    attempts = []

    async def handler(request):
        attempts.append(1)
        raise httpx.ConnectError("All connection attempts failed")

    with pytest.raises(httpx.ConnectError):
        asyncio.run(ToolRetry(retries=1, delay_s=0).awrap_tool_call(Request(), handler))
    assert len(attempts) == 2


# --- ten farmers at once (stretch) ---------------------------------------------------------------


class RuleModel(BaseChatModel):
    """A fake model that answers from the conversation, not from a script, so concurrent runs don't share replies."""

    role: str

    @property
    def _llm_type(self) -> str:
        return "rules"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        tools = [m for m in messages if isinstance(m, ToolMessage)]
        human = [m for m in messages if isinstance(m, HumanMessage)][-1].text
        if self.role == "orchestrator":
            field_id = MINNERIYA if MINNERIYA in human else "SL-PADDY-POOR"
            if not tools:
                reply = calls(("save_requirements", requirements(field_id, "rain on the field")))
            elif len(tools) == 1:
                reply = calls(("ask_weather_agent", {"task": "Rain last week and next 48 hours"}))
            else:
                reply = AIMessage(content=f"Rain report for {field_id}.")
        else:  # weather
            field_id = MINNERIYA
            reply = calls(("get_weather_context", {"field_id": field_id})) if not tools else AIMessage(content="Rain.")
        return ChatResult(generations=[ChatGeneration(message=reply)])


def test_ten_concurrent_requests_all_answer_and_share_one_fieldsat_call(vector_store):
    fieldsat_calls = Counter()
    fieldsat = asyncio.run(load_fake_fieldsat(fieldsat_calls))
    cache = ToolResultCache(600)
    next_to_tool = tool_resilience(cache, 1, delay_s=0)
    weather_model = RuleModel(role="weather")
    agent = build_orchestrator(
        RuleModel(role="orchestrator"),
        fieldsat,
        build_weather_agent(weather_model, fieldsat, [], next_to_tool),
        build_farm_context_agent(weather_model, fieldsat, [], next_to_tool),
        build_fieldoracle_agent(ScriptedChatModel(replies=[]), vector_store),
        build_advisory_agent(ScriptedChatModel(replies=[]), []),
        checkpointer=InMemorySaver(),
        store=InMemoryStore(),
        specialist_timeout_s=5.0,
    )
    service = ChatService(agent)

    async def ten():
        return await asyncio.gather(*(
            service.chat(f"How much rain did {MINNERIYA} get?", user_id=f"farmer-{i}") for i in range(10)
        ))

    replies = asyncio.run(ten())

    assert len({r.thread_id for r in replies}) == 10  # ten separate conversations
    assert all(r.answer == f"Rain report for {MINNERIYA}." for r in replies)
    assert all(r.missing == [] for r in replies)
    assert all(r.findings["weather"].data["rainfall_last_7_days_mm"] == 112.0 for r in replies)
    assert fieldsat_calls["get_weather_context", MINNERIYA] == 1  # single flight: one call served all ten


# --- settings -----------------------------------------------------------------------------------


def test_settings_have_defaults():
    settings = Settings()

    assert settings.specialist_timeout_s == 90.0
    assert settings.knowledge_timeout_s is None
    assert settings.tool_cache_ttl_s == 600.0
    assert settings.tool_retries == 1


def test_settings_read_the_environment(monkeypatch):
    monkeypatch.setenv("SPECIALIST_TIMEOUT_S", "8")
    monkeypatch.setenv("TOOL_CACHE_TTL_S", "0")
    monkeypatch.setenv("TOOL_RETRIES", "0")

    settings = Settings()

    assert (settings.specialist_timeout_s, settings.tool_cache_ttl_s, settings.tool_retries) == (8.0, 0.0, 0)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("SPECIALIST_TIMEOUT_S", "0", "SPECIALIST_TIMEOUT_S must be more than 0"),
        ("SPECIALIST_TIMEOUT_S", "-5", "SPECIALIST_TIMEOUT_S must be more than 0"),
        ("SPECIALIST_TIMEOUT_S", "200", "at most 170 seconds"),
        ("SPECIALIST_TIMEOUT_S", "eight", "SPECIALIST_TIMEOUT_S must be a number, got 'eight'"),
        ("TOOL_CACHE_TTL_S", "-1", "TOOL_CACHE_TTL_S must be between 0"),
        ("TOOL_CACHE_TTL_S", "ten minutes", "TOOL_CACHE_TTL_S must be a number"),
        ("TOOL_RETRIES", "5", "TOOL_RETRIES must be between 0 and 3"),
        ("KNOWLEDGE_TIMEOUT_S", "0", "KNOWLEDGE_TIMEOUT_S must be more than 0"),
        ("KNOWLEDGE_TIMEOUT_S", "ninety", "KNOWLEDGE_TIMEOUT_S must be a number or empty"),
        ("TOOL_RETRIES", "1.5", "TOOL_RETRIES must be a whole number"),
    ],
)
def test_invalid_settings_fail_with_a_clear_error(monkeypatch, name, value, message):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValidationError, match=message):
        Settings()


# --- how the answer names what is missing -------------------------------------------------------


def test_an_empty_knowledge_timeout_means_the_same_limit_as_the_others(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_TIMEOUT_S", "")
    assert Settings().knowledge_timeout_s is None
    monkeypatch.setenv("KNOWLEDGE_TIMEOUT_S", "90")
    assert Settings().knowledge_timeout_s == 90.0


def test_missing_lists_each_specialist_once_in_order():
    events = [("tool_error", "x"), ("specialist_timeout", "farm_context"),
              ("specialist_failed", "weather: no data from FieldSat"), ("specialist_failed", "weather: ConnectError")]

    assert missing_specialists(events) == ["farm_context", "weather"]


def test_a_specialist_that_failed_then_worked_in_the_same_turn_is_not_missing(client, vector_store):
    """Found in a live run: FieldOracle's first call failed, the orchestrator asked again and got an answer,
    but missing still named knowledge."""
    class FailOnce(ScriptedChatModel):
        failed: bool = False

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            if not self.failed:
                self.failed = True
                raise ValueError("StructuredOutputValidationError")
            return self._generate(messages)

    build(
        vector_store,
        timeout_s=5.0,
        models={"knowledge": FailOnce(replies=[calls(("CitedAnswer", {"found": False, "sentences": []}))])},
        orchestrator=[
            calls(("ask_knowledge_agent", {"question": "When is the first top dressing due?"})),
            calls(("ask_knowledge_agent", {"question": "First top dressing timing"})),
            AIMessage(content="The documents do not cover this."),
        ],
    )

    body = chat(client, "When is the first top dressing due?")

    assert body["missing"] == []
    assert "Missing information" not in body["answer"]
    assert "specialist_failed" in body["guardrails"]  # the failure is still recorded and traced


def test_the_note_is_skipped_when_the_answer_already_says_it():
    assert already_said("Spray later. The weather data is unavailable right now.", "weather")
    assert not already_said("Spray later. Rain is likely.", "weather")
    assert not already_said("The satellite data is unavailable.", "weather")  # names another specialist
    # Seen in a live run: the model named the documents as "cultivation guidance".
    assert already_said("Cultivation guidance and approved product/rate information are unavailable.", "knowledge")
    assert missing_note(["farm_context"], {"farm_context": {"status": "timed_out"}}) == (
        "Missing information: the satellite field health (Farm Context Agent) did not answer in time."
    )
