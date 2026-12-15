from types import SimpleNamespace

import gradio as gr
import pytest

import app
from api import client
from api.client import BackendUnavailable, ConversationNotFound
from api.models import ChatReply, Finding, Source, Thread, ThreadSummary, Turn
from contracts import messages
from handlers import chat, conversations
from handlers import farmer as farmer_handlers

UPDATED = "2026-11-01T10:00:24Z"


class FakeClient:
    """Stands in for AgriVibeClient: canned replies, optional errors, and a record of each call."""

    def __init__(self, reply=None, error=None, threads=(), thread=None):
        self.reply, self.error, self.threads, self.thread, self.calls = reply, error, list(threads), thread, []
        self.user_ids = []

    def is_up(self):
        return self.error is None

    def chat(self, message, thread_id=None, user_id=None):
        self.calls.append(("chat", message, thread_id))
        self.user_ids.append(user_id)
        if self.error:
            raise self.error
        return self.reply

    def list_threads(self):
        return self.threads

    def get_thread(self, thread_id):
        self.calls.append(("get_thread", thread_id))
        if self.thread is None:
            raise ConversationNotFound("That conversation no longer exists. Start a new one.")
        return self.thread

    def delete_thread(self, thread_id):
        self.calls.append(("delete_thread", thread_id))

    def feedback(self, trace_id, positive):
        self.calls.append(("feedback", trace_id, positive))


TURN = Turn(
    message="Should I spray?",
    answer="Wait. Heavy rain is expected. [cg-06-fertiliser-3]",
    tools_called=["list_fields", "save_requirements", "ask_weather_agent", "ask_farm_context_agent",
                  "ask_knowledge_agent", "ask_advisory_agent"],
    requirements={"field_id": "SL-PADDY-SAT-FAIL", "crop": "paddy", "problem": "spraying", "timeframe": "this week"},
    findings={
        "weather": Finding(summary="**46 mm** forecast.", data={"rainfall_forecast_next_48_hours_mm": 46.0, "heavy_rain_expected": True}),
        "farm_context": Finding(summary="Satellite data timed out.", data={}),
        "knowledge": Finding(
            summary="Do not spray before rain. [cg-06-fertiliser-3]",
            data={"found": True, "citations": ["cg-06-fertiliser-3"]},
            sources=[Source(id="cg-06-fertiliser-3", source="CG-06.pdf", page=3, text="Avoid spraying…", rerank_score=0.991)],
        ),
    },
    seconds=44.9,
)
REPLY = ChatReply(**TURN.model_dump(), thread_id="thread-1")
SUMMARY = ThreadSummary(thread_id="thread-1", title="Should I spray?", updated_at=UPDATED, turns=1)
FOLLOW_UP = Turn(message="Thanks", answer="You're welcome.", tools_called=[], seconds=2.0)
THREAD = Thread(**SUMMARY.model_dump(), history=[TURN, FOLLOW_UP])


def opening(url_thread_id=None):
    """A stand-in for the gr.Request of a page opened at /?thread=<id>."""
    return SimpleNamespace(query_params={"thread": url_thread_id} if url_thread_id else {})


def text(messages):
    """All the text in a list of chat messages, titles included, for simple `in` checks."""
    return "\n".join(m["content"] + " " + " ".join(str(v) for v in m.get("metadata", {}).values()) for m in messages)


@pytest.fixture
def fake(monkeypatch):
    def use(**kwargs):
        fake_client = FakeClient(**kwargs)
        monkeypatch.setattr(client, "agrivibe", fake_client)  # handlers look it up when they run
        return fake_client
    return use


def test_asking_shows_the_question_and_a_pending_thought_at_once():
    box, messages, question = chat.ask("  Should I spray?  ", [])

    assert box == "" and question == "Should I spray?"
    assert messages[0] == {"role": "user", "content": "Should I spray?"}
    assert messages[1]["metadata"]["status"] == "pending"


def test_an_empty_question_is_refused():
    with pytest.raises(gr.Error):
        chat.ask("   ", [])


def test_a_suggestion_is_asked_as_if_typed():
    _, messages, question = chat.suggest([], gr.SelectData(None, {"index": 0, "value": {"text": "Is it raining?"}}))
    assert question == "Is it raining?" and messages[0]["content"] == "Is it raining?"


def test_answer_fills_the_chat_the_header_and_the_sidebar(fake, caplog):
    client = fake(reply=REPLY, threads=[SUMMARY])

    messages, thread_id, turns, header, threads, _ = chat.answer("Should I spray?", None, [])

    assert client.calls == [("chat", "Should I spray?", None)]  # no farmer id is ever sent
    assert thread_id == "thread-1" and turns == [REPLY]
    assert messages[0] == {"role": "user", "content": "Should I spray?"}
    assert any(m["content"] == "Wait. Heavy rain is expected. [1]" for m in messages)  # the citation became [1]
    assert "Used 1 source" in text(messages)
    assert "Should I spray?" in header and "SL-PADDY-SAT-FAIL" in header
    assert threads.value == "thread-1" and threads.choices[0] == ("Should I spray?", "thread-1")
    assert '"farmer_id": "frm_7f3a9c2e"' in caplog.text
    assert '"specialists": {"weather": "ok", "farm_context": "no_data", "knowledge": "ok"}' in caplog.text


def test_a_backend_failure_is_shown_in_the_chat_not_a_crash(fake):
    fake(error=BackendUnavailable("AgriVibe took too long to answer."))

    messages, thread_id, turns, *_ = chat.answer("Should I spray again?", "thread-1", [TURN])

    assert "took too long" in messages[-1]["content"] and messages[-2]["content"] == "Should I spray again?"
    assert messages[0]["content"] == "Should I spray?"  # earlier turns stay
    assert thread_id == "thread-1" and turns == [TURN]  # the conversation is kept, so the farmer can try again


def test_a_deleted_conversation_starts_fresh(fake):
    fake(error=ConversationNotFound("That conversation no longer exists. Start a new one."))

    messages, thread_id, turns, *_ = chat.answer("Hi", "deleted-thread", [TURN])

    assert "no longer exists" in messages[-1]["content"]
    assert thread_id is None and turns == []


def test_opening_a_conversation_restores_it(fake):
    fake(thread=THREAD, threads=[SUMMARY])

    messages, thread_id, turns, header, _ = conversations.open_thread("thread-1")

    assert [m["content"] for m in messages if m["role"] == "user"] == ["Should I spray?", "Thanks"]
    assert messages[-1]["content"] == "You're welcome."
    assert thread_id == "thread-1" and turns == [TURN, FOLLOW_UP]
    assert "SL-PADDY-SAT-FAIL" in header  # the last field saved, even though the last turn saved none


def test_the_url_reopens_its_conversation(fake):
    fake(thread=THREAD, threads=[SUMMARY])

    alert, _, thread_id, turns, header, threads = conversations.on_load(opening("thread-1"))

    assert alert.visible is False and thread_id == "thread-1" and len(turns) == 2
    assert "Backend online" in header and threads.value == "thread-1"


def test_a_url_conversation_that_is_gone_starts_fresh(fake):
    fake(thread=None, threads=[])

    _, messages, thread_id, turns, *_ = conversations.on_load(opening("deleted-thread"))

    assert messages == [] and thread_id is None and turns == []


def test_a_plain_url_opens_a_new_conversation(fake):
    fake(threads=[SUMMARY])

    _, messages, thread_id, turns, *_ = conversations.on_load(opening())

    assert messages == [] and thread_id is None and turns == []


def test_an_offline_backend_shows_the_alert_and_keeps_the_url_conversation(fake):
    fake(error=BackendUnavailable("down"))

    alert, _, thread_id, _, header, _ = conversations.on_load(opening("thread-1"))

    assert alert.visible is True and "Backend offline" in header
    assert thread_id == "thread-1"  # the URL keeps it, so a reload reopens it once the backend is back


def test_deleting_clears_the_conversation(fake):
    client = fake(threads=[])

    messages, thread_id, turns, *_ = conversations.delete_thread("thread-1")

    assert ("delete_thread", "thread-1") in client.calls
    assert messages == [] and thread_id is None and turns == []


def test_cancelling_the_delete_does_nothing(fake):
    client = fake()
    conversations.delete_thread(None)  # the browser's confirm returned null
    assert client.calls == []


def test_the_chat_sanitises_html_from_the_backend():
    # The presenters emit Markdown only and rely on this for agent and document text.
    assert app.chat.sanitize_html is True


def test_lesson2_answer_keeps_the_active_chat_without_a_saved_thread_list(fake, monkeypatch):
    monkeypatch.setattr(conversations.settings, "BACKEND_MODE", "lesson2")
    fake(reply=REPLY)

    messages, thread_id, turns, _, threads, _ = chat.answer("Should I spray?", None, [])

    assert messages and thread_id == "thread-1" and turns == [REPLY]
    assert threads.visible is False and threads.value is None


# 👍/👎 (Lesson 3)


def like(index, liked=True):
    return SimpleNamespace(index=index, liked=liked)


def test_a_thumbs_up_on_an_answer_is_sent_for_that_turns_trace(fake, monkeypatch):
    monkeypatch.setattr(gr, "Info", lambda *a, **k: None)
    fake_client = fake()
    turns = [TURN.model_copy(update={"trace_id": "t-1"}), FOLLOW_UP.model_copy(update={"trace_id": "t-2"})]
    shown = messages.chat_messages(turns)
    answers = [i for i, m in enumerate(shown) if m["role"] == "assistant" and not m.get("metadata")]

    chat.feedback(turns, like(answers[-1], liked=False))

    assert fake_client.calls == [("feedback", "t-2", False)]


def test_feedback_on_a_thought_or_an_untraced_reply_sends_nothing(fake):
    fake_client = fake()
    turns = [TURN]  # no trace_id: the backend runs without Langfuse

    chat.feedback(turns, like(1))
    chat.feedback(turns, like(0))

    assert fake_client.calls == []


# One farmer per browser


def test_a_new_browser_gets_its_own_farmer_id():
    first, second = farmer_handlers.farmer_id_for(""), farmer_handlers.farmer_id_for(None)

    assert first != second
    assert farmer_handlers.FARMER_ID.fullmatch(first) and farmer_handlers.FARMER_ID.fullmatch(second)


def test_a_browser_keeps_its_farmer_id():
    assert farmer_handlers.farmer_id_for("farmer-0123456789ab") == "farmer-0123456789ab"


def test_a_tampered_farmer_id_is_replaced():
    for saved in ("farmer-001", "x" * 200, "farmer-0123456789ab; drop", "<script>"):
        assert farmer_handlers.farmer_id_for(saved) != saved


def test_lesson2_sends_this_browsers_farmer_and_keeps_it(fake, monkeypatch, caplog):
    monkeypatch.setattr(chat.settings, "BACKEND_MODE", "lesson2")
    client = fake(reply=REPLY)

    *_, kept = chat.answer("Should I spray?", None, [], "farmer-0123456789ab")

    assert client.user_ids == ["farmer-0123456789ab"]
    assert kept == "farmer-0123456789ab"
    assert '"farmer_id": "farmer-0123456789ab"' in caplog.text


def test_an_answer_before_the_id_was_ready_makes_one_and_returns_it(fake, monkeypatch):
    monkeypatch.setattr(chat.settings, "BACKEND_MODE", "lesson2")
    client = fake(reply=REPLY)

    *_, made = chat.answer("Should I spray?", None, [], "")

    assert farmer_handlers.FARMER_ID.fullmatch(made) and client.user_ids == [made]


def test_the_id_is_kept_when_the_backend_fails(fake, monkeypatch):
    monkeypatch.setattr(chat.settings, "BACKEND_MODE", "lesson2")
    fake(error=BackendUnavailable("AgriVibe took too long to answer."))

    *_, kept = chat.answer("Should I spray?", None, [], "farmer-0123456789ab")

    assert kept == "farmer-0123456789ab"


def test_the_sidebar_shows_this_browsers_farmer_in_lesson2(monkeypatch):
    monkeypatch.setattr(farmer_handlers.settings, "BACKEND_MODE", "lesson2")

    farmer_id, sidebar = farmer_handlers.on_load("farmer-0123456789ab")

    assert farmer_id == "farmer-0123456789ab" and "farmer-0123456789ab" in sidebar


def test_the_full_stack_sidebar_keeps_its_configured_farmer(monkeypatch):
    monkeypatch.setattr(farmer_handlers.settings, "BACKEND_MODE", "fullstack")

    _, sidebar = farmer_handlers.on_load("farmer-0123456789ab")

    assert farmer_handlers.settings.FARMER_ID in sidebar


def test_the_page_keeps_the_farmer_in_the_browser():
    assert isinstance(app.farmer, gr.BrowserState)
