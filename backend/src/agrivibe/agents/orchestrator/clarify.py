"""Ask First (extension case 5): one short clarifying question when an important detail is missing.

Before any specialist runs, the AskFirst middleware reads the farmer's message and checks it against what
that kind of question needs:

| Question type | Example                              | Needs           |
|---------------|--------------------------------------|-----------------|
| decision      | "Should I spray this week?"          | field, problem  |
| field_state   | "Is my field stressed?"              | field           |
| knowledge     | "What is the urea rate for Bg 352?"  | nothing         |
| other         | "Thank you"                          | nothing         |

A field counts as known when the message names a registered field, when this thread already saved
requirements, or when the store holds the farmer's saved field. If something is still missing, the
middleware ends the turn with ONE short question (status "needs_clarification") and keeps the
question in `pending` state, keyed by the thread, so the farmer's reply on the same thread_id
continues it. At most two questions are asked in a row; after that the orchestrator answers with
what it has and says what is missing.

The reading of the message is done by a small structured model call (`ModelReader`), and the field
it names is resolved deterministically against FieldSat's registered fields first (`match_field`).
Tests pass a fake reader, so the rules here run without a model.
"""

import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, NotRequired, TypedDict

from langchain.agents.middleware import AgentMiddleware, AgentState, hook_config
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel, Field

from agrivibe.core.guardrails import record

logger = logging.getLogger(__name__)

QuestionType = Literal["decision", "field_state", "knowledge", "other"]
Detail = Literal["field", "problem"]

# What each question type needs before a specialist may run. Knowledge questions need nothing:
# FieldOracle answers them from the documents, without a field.
NEEDS: dict[str, tuple[Detail, ...]] = {
    "decision": ("field", "problem"),
    "field_state": ("field",),
    "knowledge": (),
    "other": (),
}
# The questions, fixed and short, so a farmer gets the same wording every time and tests can check it.
QUESTIONS: dict[str, str] = {
    "field": "Which field is this about?",
    "problem": "What problem are you seeing, or what do you want to apply? For example leaf blast, yellow leaves or urea.",
}
MAX_QUESTIONS_IN_A_ROW = 2

# Tasks, inputs and problems a farmer names in so many words. If the reader misses one, this finds it, so a
# clear question ("Should I fertilise this week?") never gets an unneeded question. Deterministic backup only:
# the reader still handles everything else.
PROBLEM_WORDS = re.compile(
    r"\b(?:fertili[sz]\w*|urea|mop|tsp|top[ -]?dressing|fungicide|herbicide|insecticide|pesticide|weed\w*|"
    r"irrigat\w*|harvest\w*|plant(?:ing)?|sow\w*|lime|compost|manure|blast|blight|sheath|rot|"
    r"(?:brown )?plant ?hopper|bph|stem borer|leaf ?folder|gall midge|thrips|bug|pest|disease|yellow\w*|"
    r"brown spots?|lodging|drought|flood\w*)\b",
    re.IGNORECASE,
)

# Verification fields from FieldSat's demo mode. Only matched by their exact ID, because their names
# use ordinary words ("poor", "slow") that a farmer writes without meaning those fields.
TEST_FIELD = re.compile(r"verification", re.IGNORECASE)


@dataclass(frozen=True)
class KnownField:
    """A field FieldSat has registered."""

    id: str
    name: str


class Reading(BaseModel):
    """What the reader understood from one farmer message. It fills in a form; it never answers."""

    question_type: QuestionType = Field(
        description=(
            "decision: asks whether or when to do something on the field (spray, fertilise, apply, irrigate, "
            "harvest, plant). field_state: asks how the field is doing (stress, growth, greenness, rain on it) "
            "without asking what to do. knowledge: a general question the guides, policies or records answer "
            "(rates, schedules, due dates, varieties, subsidies). other: greetings, thanks, anything else."
        )
    )
    field_id: str | None = Field(
        default=None,
        description="One field ID from the list, only if the message names that field or its place. Null for 'my field'.",
    )
    problem: str | None = Field(
        default=None,
        description=(
            "What the decision or question is about, in a few words, only if the message says it: a pest, disease "
            "or symptom (leaf blast, brown planthopper, yellow leaves), or the specific input or task (fungicide, "
            "urea, fertiliser, top dressing, weeding, harvest). Fertilising, irrigating, weeding, harvesting or "
            "planting is the task itself, so it counts. Null only when the action could mean many things and "
            "nothing wrong is named, such as a bare 'spray' or 'treat it'."
        ),
    )
    new_question: bool = Field(
        default=False,
        description="Only when the farmer was asked a question: true if this message is a new, different question instead of an answer.",
    )


class ReadingForm(BaseModel):
    """The form the model fills in: Reading's fields, every one required (nullable where it may be empty).

    Like the baseline's Verdict and CitedAnswer, every field is required, so the schema is valid for OpenAI's
    strict structured output. Reading keeps defaults, which makes it easy to build in tests.
    """

    question_type: QuestionType = Field(description=Reading.model_fields["question_type"].description)
    field_id: str | None = Field(description=Reading.model_fields["field_id"].description)
    problem: str | None = Field(description=Reading.model_fields["problem"].description)
    new_question: bool = Field(description=Reading.model_fields["new_question"].description)


class Pending(TypedDict):
    """A question the farmer has not finished: kept in the thread's state between turns."""

    question: str  # the farmer's original message
    question_type: QuestionType
    field_id: str | None
    problem: str | None
    asked: Detail  # the detail the last clarifying question asked for


class AskFirstState(AgentState):
    """The state AskFirst reads and writes. The orchestrator's AgriVibeState includes these keys."""

    pending: NotRequired[Pending | None]
    questions_in_a_row: NotRequired[int]
    status: NotRequired[str]


Reader = Callable[[str, list[KnownField], Pending | None], Awaitable[Reading]]


def _words(text: str) -> str:
    return " " + re.sub(r"[^A-Z0-9]+", " ", text.upper()).strip() + " "


def match_field(text: str, fields: list[KnownField]) -> str | None:
    """Finds the registered field a message names, without a model.

    A field matches by its exact ID (SL-PADDY-MINNERIYA), or, for a real field, by its place name:
    the ID without its prefix (KALA WEWA) or the first word of its name (Minneriya, Sammanthurai).

    Returns:
        The field ID, or None when no field or more than one field matches.
    """
    upper = text.upper()
    exact = [f.id for f in fields if f.id in upper]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return max(exact, key=len)  # SL-PADDY-SAT-FAIL contains no other ID, but be safe with prefixes
    words = _words(text)
    matches = set()
    for f in fields:
        if TEST_FIELD.search(f.name):
            continue
        place = f.id.split("-", 2)[-1].replace("-", " ")  # SL-PADDY-KALA-WEWA -> KALA WEWA
        first = _words(f.name).split()[0] if f.name.strip() else ""
        if f" {place} " in words or (first and f" {first} " in words):
            matches.add(f.id)
    return matches.pop() if len(matches) == 1 else None


def compose(pending: Pending, field_known: bool, gave_up: list[Detail], known_fields: list[str] = ()) -> str:
    """The message the orchestrator reads once the details are in: the original question plus the answers.

    When the farmer could not say which field, the note lists the fields the system really knows, so the
    answer can name them instead of inventing field names.
    """
    details = []
    if pending["field_id"]:
        details.append(f"field {pending['field_id']}")
    if pending["problem"]:
        details.append(f"problem: {pending['problem']}")
    text = pending["question"]
    if details:
        text += f"\n(Details the farmer gave when asked: {'; '.join(details)}.)"
    if gave_up:
        missing = " and ".join("which field" if d == "field" and not field_known else d for d in gave_up)
        text += (
            f"\n(The farmer could not say {missing}. Do not ask again. Answer with what you can, "
            "and tell the farmer which information is missing.)"
        )
        if "field" in gave_up and not field_known and known_fields:
            text += f"\n(The only fields this system knows are: {', '.join(known_fields)}. Never name any other field.)"
    return text


class AskFirst(AgentMiddleware[AskFirstState]):
    """Asks one short question, before any specialist runs, when the message lacks a detail it needs.

    Args:
        read: Reads a message into a `Reading`. `ModelReader` in the app; a fake in tests.
        fields: FieldSat's registered fields, read once at startup.
    """

    state_schema = AskFirstState

    def __init__(self, read: Reader, fields: list[KnownField]):
        super().__init__()
        self.read = read
        self.fields = fields

    def _field_known(self, state: AgentState, runtime) -> bool:
        """True when the thread already saved a field, or the store holds the farmer's saved field."""
        if (state.get("requirements") or {}).get("field_id"):
            return True
        store = getattr(runtime, "store", None)
        context = getattr(runtime, "context", None)
        if store is None or context is None:
            return False
        return store.get(("farmers", context.user_id), "farm") is not None

    @hook_config(can_jump_to=["end"])
    async def abefore_agent(self, state: AgentState, runtime) -> dict[str, Any] | None:
        human = [m for m in state["messages"] if isinstance(m, HumanMessage)]
        if not human:
            return None
        last = human[-1]
        text = last.text
        pending: Pending | None = state.get("pending")
        in_a_row: int = state.get("questions_in_a_row") or 0

        try:
            reading = await self.read(text, self.fields, pending)
        except Exception as error:  # noqa: BLE001 - fail open, visibly: a missing question beats a dead chat
            logger.warning("ask_first could not read the message, carrying on: %s", error)
            record("ask_first_unavailable", str(error))
            return {"pending": None, "questions_in_a_row": 0}

        if not reading.problem and (found := PROBLEM_WORDS.search(text)):
            reading = reading.model_copy(update={"problem": found.group(0).lower()})

        valid_ids = {f.id for f in self.fields}
        named = match_field(text, self.fields) or (reading.field_id if reading.field_id in valid_ids else None)
        if not self.fields and reading.field_id:  # no registry to check against: trust the reader
            named = reading.field_id

        continuing = pending is not None and not reading.new_question
        if continuing:
            assert pending is not None
            problem = reading.problem or pending["problem"]
            if pending["asked"] == "problem" and not problem:
                problem = text.strip()  # the farmer answered the problem question in their own words
            current = Pending(
                question=pending["question"],
                question_type=pending["question_type"],
                field_id=named or pending["field_id"],
                problem=problem,
                asked=pending["asked"],
            )
        else:
            current = Pending(
                question=text,
                question_type=reading.question_type,
                field_id=named,
                problem=reading.problem,
                asked="field",
            )

        field_known = self._field_known(state, runtime)
        have = {"field": bool(current["field_id"]) or field_known, "problem": bool(current["problem"])}
        missing = [d for d in NEEDS.get(current["question_type"], ()) if not have[d]]

        if missing and in_a_row < MAX_QUESTIONS_IN_A_ROW:
            ask = missing[0]
            question = QUESTIONS[ask]
            if ask == "field" and pending is not None and pending["asked"] == "field" and continuing:
                question = self._field_choices()  # the farmer's answer did not name a field we know
            return {
                "messages": [AIMessage(content=question)],
                "pending": Pending(**{**current, "asked": ask}),
                "questions_in_a_row": in_a_row + 1,
                "status": "needs_clarification",
                "jump_to": "end",
            }

        update: dict[str, Any] = {"pending": None, "questions_in_a_row": 0}
        if continuing or missing:
            # Replace the farmer's last message (same id) with the full question, so the orchestrator
            # sees the original question and the answers together and does not ask again.
            update["messages"] = [HumanMessage(id=last.id, content=compose(current, field_known, missing, self._field_names()))]
        return update

    def _field_names(self) -> list[str]:
        """The real registered fields, by name; demo verification fields are left out."""
        return [f.name for f in self.fields if not TEST_FIELD.search(f.name)]

    def _field_choices(self) -> str:
        names = self._field_names()
        if not names:
            return QUESTIONS["field"]
        return f"{QUESTIONS['field']} I know these fields: {', '.join(names)}."


READER_PROMPT = """You read one message from a paddy farmer in Sri Lanka and fill in a form about it. \
You never answer the message.

The fields this system knows (ID: name):
{fields}

{context}Fill in question_type, field_id, problem and new_question as their descriptions say. \
Only use a field ID from the list. Leave a value null when the message does not say it: never guess."""


class ModelReader:
    """Reads a farmer's message with the chat model's structured output."""

    def __init__(self, model: BaseChatModel):
        self.model = model.with_structured_output(ReadingForm)

    async def __call__(self, message: str, fields: list[KnownField], pending: Pending | None) -> Reading:
        listed = "\n".join(f"- {f.id}: {f.name}" for f in fields) or "- (no list available)"
        context = ""
        if pending is not None:
            context = (
                f"Earlier the farmer asked: \"{pending['question']}\"\n"
                f"You then asked them: \"{QUESTIONS[pending['asked']]}\"\n"
                "The message below is their reply. Read it as an answer to that question, unless it is "
                "clearly a new, different question.\n\n"
            )
        result = await self.model.ainvoke([
            {"role": "system", "content": READER_PROMPT.format(fields=listed, context=context)},
            {"role": "user", "content": message},
        ])
        form = result if isinstance(result, ReadingForm) else ReadingForm.model_validate(result)
        return Reading(**form.model_dump())
