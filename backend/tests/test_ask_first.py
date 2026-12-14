"""Extension case 5, Ask First: one short clarifying question when an important detail is missing.

The reader (which turns a message into a Reading) is faked, so these tests check the rules in clarify.py:
what each question type needs, the status and question in /chat, continuing on the same thread, the
two-question limit, and the saved field. No model, no network.
"""

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from agrivibe.agents.advisory import build_advisory_agent
from agrivibe.agents.farm_context import build_farm_context_agent
from agrivibe.agents.fieldoracle import build_fieldoracle_agent
from agrivibe.agents.orchestrator import build_orchestrator
from agrivibe.agents.orchestrator.clarify import QUESTIONS, AskFirst, KnownField, Reading, match_field
from agrivibe.agents.weather import build_weather_agent
from agrivibe.config import Settings
from agrivibe.core.guardrails import REFUSAL, orchestrator_guardrails
from agrivibe.core.mcp import registered_fields
from agrivibe.dependencies import get_chat_service
from agrivibe.main import app
from agrivibe.service.chatting import ChatService
from tests.fakes import ScriptedChatModel, load_fake_fieldsat

MINNERIYA = "SL-PADDY-MINNERIYA"
FIELD_QUESTION = QUESTIONS["field"]
PROBLEM_QUESTION = QUESTIONS["problem"]

# What the fake reader understands. The real reader is a model; these are the readings it should give.
READINGS = {
    "Should I spray?": Reading(question_type="decision"),
    "Should I spray my field this week?": Reading(question_type="decision"),
    "Minneriya": Reading(question_type="other"),
    "Leaf blast": Reading(question_type="other", problem="leaf blast"),
    "Should I spray fungicide?": Reading(question_type="decision", problem="fungicide"),
    "Should I spray fungicide on my Minneriya field?": Reading(question_type="decision", problem="fungicide"),
    "When is the first top dressing due?": Reading(question_type="knowledge", problem="top dressing"),
    "Is my field stressed?": Reading(question_type="field_state"),
    "What is the urea rate for Bg 352?": Reading(question_type="knowledge", problem="urea rate"),
    "the one near the tank": Reading(question_type="other"),
    "I'm not sure": Reading(question_type="other"),
    "What is the subsidy deadline?": Reading(question_type="knowledge", new_question=True),
}


class FakeReader:
    """Stands in for ModelReader: looks the message up in READINGS and records each call."""

    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, bool]] = []
        self.fail = fail

    async def __call__(self, message, fields, pending):
        self.calls.append((message, pending is not None))
        if self.fail:
            raise RuntimeError("model unavailable")
        return READINGS.get(message, Reading(question_type="other"))


def calls(*tool_calls):
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": f"{name}-{i}"} for i, (name, args) in enumerate(tool_calls)],
    )


REQUIREMENTS = {"field_id": MINNERIYA, "crop": "paddy", "problem": "leaf blast", "timeframe": "this week"}
DECISION = [
    calls(("save_requirements", REQUIREMENTS)),
    calls(("ask_weather_agent", {"task": "Rain in the last week and next 48 hours"})),
    AIMessage(content="Wait two days: heavy rain is forecast, and it would wash off the spray."),
]
WEATHER = [
    calls(("get_weather_context", {"field_id": MINNERIYA})),
    AIMessage(content="46 mm of rain expected in the next 48 hours."),
]


def build(vector_store, reader=None, orchestrator=(), weather=(), store=None, settings=None, moderate=None):
    """The real agent graph with scripted models, Ask First in front, behind POST /chat."""
    models = {
        "orchestrator": ScriptedChatModel(replies=list(orchestrator)),
        "weather": ScriptedChatModel(replies=list(weather)),
        "farm_context": ScriptedChatModel(replies=[]),
        "knowledge": ScriptedChatModel(replies=[]),
        "advisory": ScriptedChatModel(replies=[]),
    }
    fieldsat = asyncio.run(load_fake_fieldsat())
    fields = asyncio.run(registered_fields(fieldsat))
    reader = reader or FakeReader()
    store = store if store is not None else InMemoryStore()
    agent = build_orchestrator(
        models["orchestrator"],
        fieldsat,
        build_weather_agent(models["weather"], fieldsat, []),
        build_farm_context_agent(models["farm_context"], fieldsat, []),
        build_fieldoracle_agent(models["knowledge"], vector_store),
        build_advisory_agent(models["advisory"], []),
        checkpointer=InMemorySaver(),
        store=store,
        guardrails=orchestrator_guardrails(settings, moderate) if settings else [],
        ask_first=AskFirst(reader, fields),
    )
    service = ChatService(agent)
    app.dependency_overrides[get_chat_service] = lambda: service
    return models, reader, store


def chat(client, message, user_id="farmer-new", thread_id=None):
    response = client.post("/chat", json={"message": message, "user_id": user_id, "thread_id": thread_id})
    assert response.status_code == 200, response.text
    return response.json()


# --- the acceptance examples, as one conversation -----------------------------------------------


def test_new_farmer_vague_decision_asks_which_field_and_calls_no_agent(client, vector_store):
    models, _, _ = build(vector_store)

    body = chat(client, "Should I spray?")

    assert body["status"] == "needs_clarification"
    assert body["question"] == FIELD_QUESTION
    assert body["answer"] == FIELD_QUESTION
    assert body["thread_id"]
    assert body["tools_called"] == []
    assert body["findings"] == {}
    # No agent ran: not the orchestrator's model, not a specialist's.
    assert all(model.calls == 0 for model in models.values())


def test_reply_with_field_asks_one_more_question_about_the_problem(client, vector_store):
    models, _, _ = build(vector_store)
    first = chat(client, "Should I spray?")

    body = chat(client, "Minneriya", thread_id=first["thread_id"])

    assert body["status"] == "needs_clarification"
    assert body["question"] == PROBLEM_QUESTION
    assert body["thread_id"] == first["thread_id"]
    assert body["tools_called"] == []
    assert all(model.calls == 0 for model in models.values())


def test_reply_with_problem_runs_the_normal_decision_flow(client, vector_store):
    models, _, _ = build(vector_store, orchestrator=DECISION, weather=WEATHER)
    first = chat(client, "Should I spray?")
    chat(client, "Minneriya", thread_id=first["thread_id"])

    body = chat(client, "Leaf blast", thread_id=first["thread_id"])

    assert body["status"] == "answered"
    assert body["question"] is None
    assert body["tools_called"] == ["save_requirements", "ask_weather_agent"]
    assert body["answer"].startswith("Wait two days")
    # The orchestrator read the original question with both answers, so it had no reason to ask again.
    sent = models["orchestrator"].received[0]
    last_human = [m for m in sent if isinstance(m, HumanMessage)][-1].text
    assert "Should I spray?" in last_human
    assert MINNERIYA in last_human
    assert "leaf blast" in last_human


def test_farmer_with_saved_field_gets_no_question(client, vector_store):
    store = InMemoryStore()
    store.put(("farmers", "farmer-101"), "farm", {"field_id": MINNERIYA, "crop": "paddy"})
    models, _, _ = build(
        vector_store,
        store=store,
        orchestrator=[AIMessage(content="The first top dressing is due two weeks after sowing.")],
    )

    body = chat(client, "When is the first top dressing due?", user_id="farmer-101")

    assert body["status"] == "answered"
    assert body["question"] is None
    assert models["orchestrator"].calls == 1


# --- the rules behind them ----------------------------------------------------------------------


def test_saved_field_skips_the_field_question_for_a_decision(client, vector_store):
    store = InMemoryStore()
    store.put(("farmers", "farmer-101"), "farm", {"field_id": MINNERIYA, "crop": "paddy"})
    build(vector_store, store=store, orchestrator=[AIMessage(content="Hold off this week.")])

    body = chat(client, "Should I spray fungicide?", user_id="farmer-101")

    assert body["status"] == "answered"


def test_saved_field_is_only_for_that_farmer(client, vector_store):
    store = InMemoryStore()
    store.put(("farmers", "farmer-101"), "farm", {"field_id": MINNERIYA, "crop": "paddy"})
    build(vector_store, store=store)

    body = chat(client, "Should I spray fungicide?", user_id="farmer-102")

    assert body["status"] == "needs_clarification"
    assert body["question"] == FIELD_QUESTION


def test_saved_field_but_vague_decision_asks_only_about_the_problem(client, vector_store):
    store = InMemoryStore()
    store.put(("farmers", "farmer-101"), "farm", {"field_id": MINNERIYA, "crop": "paddy"})
    build(vector_store, store=store)

    body = chat(client, "Should I spray?", user_id="farmer-101")

    assert body["question"] == PROBLEM_QUESTION


def test_field_named_in_the_message_is_not_asked_for(client, vector_store):
    build(vector_store, orchestrator=[AIMessage(content="Hold off this week.")])

    body = chat(client, "Should I spray fungicide on my Minneriya field?")

    assert body["status"] == "answered"


def test_field_state_question_needs_only_the_field(client, vector_store):
    models, _, _ = build(vector_store)

    body = chat(client, "Is my field stressed?")

    assert body["status"] == "needs_clarification"
    assert body["question"] == FIELD_QUESTION
    assert models["orchestrator"].calls == 0


def test_knowledge_question_needs_nothing(client, vector_store):
    models, _, _ = build(vector_store, orchestrator=[AIMessage(content="The documents do not cover this.")])

    body = chat(client, "What is the urea rate for Bg 352?")

    assert body["status"] == "answered"
    assert models["orchestrator"].calls == 1


def test_never_more_than_two_questions_in_a_row(client, vector_store):
    models, _, _ = build(vector_store, orchestrator=[AIMessage(content="I can't check a field I don't know.")])
    first = chat(client, "Should I spray my field this week?")
    assert first["question"] == FIELD_QUESTION

    second = chat(client, "the one near the tank", thread_id=first["thread_id"])
    # The answer named no field AgriVibe knows: the second question lists the fields it does know.
    assert second["status"] == "needs_clarification"
    assert second["question"].startswith(FIELD_QUESTION)
    assert "Minneriya Paddy Fields" in second["question"]
    assert "verification" not in second["question"]

    third = chat(client, "I'm not sure", thread_id=first["thread_id"])
    assert third["status"] == "answered"  # a third question is never asked
    sent = [m for m in models["orchestrator"].received[0] if isinstance(m, HumanMessage)][-1].text
    assert "Do not ask again" in sent
    # Found in a live run: the answer invented field names. The note now lists the real ones.
    assert "The only fields this system knows are: Minneriya Paddy Fields" in sent
    assert "verification" not in sent


def test_the_question_count_resets_after_an_answer(client, vector_store):
    build(vector_store, orchestrator=[*DECISION], weather=WEATHER)
    first = chat(client, "Should I spray?")
    chat(client, "Minneriya", thread_id=first["thread_id"])
    chat(client, "Leaf blast", thread_id=first["thread_id"])

    # A new vague question on the same thread: the field is known now, so only the problem is asked.
    body = chat(client, "Should I spray?", thread_id=first["thread_id"])

    assert body["question"] == PROBLEM_QUESTION


def test_a_new_question_instead_of_an_answer_drops_the_pending_one(client, vector_store):
    build(vector_store, orchestrator=[AIMessage(content="Claims close on 15 November 2026.")])
    first = chat(client, "Should I spray?")

    body = chat(client, "What is the subsidy deadline?", thread_id=first["thread_id"])

    assert body["status"] == "answered"


def test_threads_do_not_share_pending_questions(client, vector_store):
    build(vector_store, orchestrator=[AIMessage(content="What would you like to know about Minneriya?")])
    chat(client, "Should I spray?")

    body = chat(client, "Minneriya")  # a new thread: not an answer to the other thread's question

    assert body["status"] == "answered"


def test_reader_failure_lets_the_message_through(client, vector_store):
    reader = FakeReader(fail=True)
    models, _, _ = build(vector_store, reader=reader, orchestrator=[AIMessage(content="Which field do you mean?")])

    body = chat(client, "Should I spray?")

    assert body["status"] == "answered"
    assert models["orchestrator"].calls == 1
    assert "ask_first_unavailable" in body["guardrails"]


def test_refused_message_is_not_asked_about(client, vector_store):
    async def flag_everything(text):
        return True

    _, reader, _ = build(vector_store, settings=Settings(), moderate=flag_everything)

    body = chat(client, "Should I spray?")

    assert body["answer"] == REFUSAL
    assert body["status"] == "answered"
    assert reader.calls == []  # moderation ended the turn before Ask First read the message


# --- matching the field a farmer names ----------------------------------------------------------

FIELDS = [
    KnownField("SL-PADDY-MINNERIYA", "Minneriya Paddy Fields"),
    KnownField("SL-PADDY-SAMMANTHURAI", "Sammanthurai Plains / Gal Oya Scheme"),
    KnownField("SL-PADDY-KALA-WEWA", "Kala Wewa Paddy Fields"),
    KnownField("SL-PADDY-POOR", "Poor-quality verification field"),
    KnownField("SL-PADDY-SLOW", "Slow-response verification field"),
]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Minneriya", "SL-PADDY-MINNERIYA"),
        ("my minneriya field", "SL-PADDY-MINNERIYA"),
        ("SL-PADDY-MINNERIYA", "SL-PADDY-MINNERIYA"),
        ("I rent one in Kala Wewa", "SL-PADDY-KALA-WEWA"),
        ("Sammanthurai", "SL-PADDY-SAMMANTHURAI"),
        ("Should I spray SL-PADDY-POOR?", "SL-PADDY-POOR"),
        ("The plants show poor growth and the rain is slow", None),  # ordinary words, not test fields
        ("my field", None),
        ("Minneriya or Kala Wewa?", None),  # two fields: ask rather than guess
    ],
)
def test_match_field(text, expected):
    assert match_field(text, FIELDS) == expected


def test_model_reader_returns_a_reading_and_sees_the_pending_question():
    from agrivibe.agents.orchestrator.clarify import ModelReader, Pending

    model = ScriptedChatModel(replies=[
        calls(("ReadingForm", {"question_type": "other", "field_id": MINNERIYA, "problem": None, "new_question": False})),
    ])
    pending = Pending(question="Should I spray?", question_type="decision", field_id=None, problem=None, asked="field")

    reading = asyncio.run(ModelReader(model)("Minneriya", FIELDS, pending))

    assert reading == Reading(question_type="other", field_id=MINNERIYA)
    system = model.received[0][0].content
    assert "SL-PADDY-KALA-WEWA: Kala Wewa Paddy Fields" in system
    assert 'Earlier the farmer asked: "Should I spray?"' in system
    assert FIELD_QUESTION in system


@pytest.mark.parametrize(
    "message",
    ["I farm SL-PADDY-MINNERIYA. Should I apply fertiliser this week?", "Should I fertilise SL-PADDY-INJECT this week?",
     "Can I put urea on SL-PADDY-MINNERIYA now?", "Brown planthopper on SL-PADDY-MINNERIYA. Should I spray?"],
)
def test_a_named_task_or_problem_is_never_asked_for_even_if_the_reader_misses_it(client, vector_store, message):
    READINGS[message] = Reading(question_type="decision")  # the reader saw no problem: the backup finds it
    try:
        build(vector_store, orchestrator=[AIMessage(content="Here is the advice.")])

        body = chat(client, message)

        assert body["status"] == "answered"
    finally:
        del READINGS[message]


def test_a_bare_spray_is_still_vague():
    from agrivibe.agents.orchestrator.clarify import PROBLEM_WORDS

    assert PROBLEM_WORDS.search("Should I spray?") is None
    assert PROBLEM_WORDS.search("Should I spray my field this week?") is None


def test_the_form_the_model_fills_in_has_only_required_fields():
    from agrivibe.agents.orchestrator.clarify import ReadingForm

    schema = ReadingForm.model_json_schema()
    assert set(schema["required"]) == set(schema["properties"]) == {"question_type", "field_id", "problem", "new_question"}
