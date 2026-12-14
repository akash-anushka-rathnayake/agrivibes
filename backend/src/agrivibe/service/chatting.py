import re
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, BaseMessage

from agrivibe.agents.orchestrator.memory import FarmerContext
from agrivibe.agents.orchestrator.tools import PROVIDES
from agrivibe.core.guardrails import start_recording
from agrivibe.core.tracing import Observability, run_config
from agrivibe.models.chat import ChatResponse
from agrivibe.service.answering import current_turn


def tools_called(messages: list[BaseMessage]) -> list[str]:
    """Lists the tools the orchestrator called, in order.

    Args:
        messages: The orchestrator's messages for one turn.

    Returns:
        The tool names. A specialist's own tool calls are not here: they stay inside
        the specialist's run.
    """
    return [call["name"] for message in messages if isinstance(message, AIMessage) for call in message.tool_calls]


UNAVAILABLE = {"specialist_timeout", "specialist_failed"}


def missing_specialists(events: list[tuple[str, str]]) -> list[str]:
    """The specialists that failed or timed out this turn, once each, in the order it happened (case 2)."""
    names = [detail.split(":", 1)[0] for name, detail in events if name in UNAVAILABLE]
    return list(dict.fromkeys(names))


# Words that show an answer already names a specialist's information, and says it is missing.
TOPIC = {
    "weather": re.compile(r"weather|rain|forecast", re.IGNORECASE),
    "farm_context": re.compile(r"satellite|ndvi|field health|greenness|imagery", re.IGNORECASE),
    "knowledge": re.compile(r"document|guid(?:e|ance)|cultivation|knowledge|record|circular|polic|subsid", re.IGNORECASE),
    "advisory": re.compile(r"recommendation|advis", re.IGNORECASE),
}
GONE = re.compile(
    r"unavailable|missing|not available|could not|couldn't|did not (?:answer|arrive|respond)|no data|"
    r"timed out|failed|not (?:get|reach)",
    re.IGNORECASE,
)


def already_said(answer: str, name: str) -> bool:
    """True when the answer names this specialist's information and says it is missing, in one sentence."""
    topic = TOPIC.get(name)
    return topic is not None and any(
        topic.search(sentence) and GONE.search(sentence) for sentence in re.split(r"(?<=[.!?])\s+|\n", answer)
    )


def missing_note(missing: list[str], findings: dict) -> str:
    """One sentence that names the missing information, so every answer says it whatever the model wrote."""
    parts = []
    for name in missing:
        timed_out = (findings.get(name) or {}).get("status") == "timed_out"
        parts.append(f"{PROVIDES.get(name, name)} {'did not answer in time' if timed_out else 'was unavailable'}")
    return "Missing information: " + "; ".join(parts) + "."


class ChatService:
    """Runs the farmer's messages through the orchestrator."""

    def __init__(
        self,
        orchestrator,
        tracer: BaseCallbackHandler | None = None,
        observability: Observability | None = None,
        tags: list[str] | None = None,
    ):
        """Initializes the service.

        Args:
            orchestrator: The agent built by `build_orchestrator`.
            tracer: A callback handler to trace with, or None. Tests pass a recording one.
            observability: Langfuse, one trace per turn with a known id (Lesson 3). Takes precedence over `tracer`.
            tags: Tags for every trace, for example ["guardrails:on"].
        """
        self.orchestrator = orchestrator
        self.tracer = tracer
        self.observability = observability
        self.tags = tags or []

    async def chat(self, message: str, user_id: str, thread_id: str | None = None) -> ChatResponse:
        """Sends one message to the orchestrator and returns its reply.

        Args:
            message: What the farmer wrote.
            user_id: Who wrote it. Keys the farmer's long-term memory.
            thread_id: The conversation to continue. A new one is started when empty.

        Returns:
            The reply, the tools the orchestrator called for it, and the saved requirements
            and findings.
        """
        thread_id = thread_id or str(uuid4())
        trace_id, tracer = None, self.tracer
        if self.observability is not None:
            trace_id, tracer = self.observability.new_trace()
        events = start_recording()  # guardrails and tool errors append here during the run
        result = await self.orchestrator.ainvoke(
            # The empty findings clear the last question's evidence (see merge_findings). The status is reset
            # too: only Ask First changes it, when it ends the turn with a clarifying question.
            {"messages": [{"role": "user", "content": message}], "findings": {}, "status": "answered"},
            run_config("chat", thread_id, tracer, user_id, self.tags),
            context=FarmerContext(user_id=user_id),
        )
        if self.observability is not None and trace_id is not None:
            self.observability.record_events(trace_id, events)
        answer = result["messages"][-1].text
        status = "needs_clarification" if result.get("status") == "needs_clarification" else "answered"
        findings = result.get("findings") or {}
        # A specialist that failed and was then asked again successfully in the same turn is not missing:
        # its latest finding has data. (The Advisory Agent has no finding, so its failure always counts.)
        missing = [name for name in missing_specialists(events)
                   if (findings.get(name) or {}).get("status", "failed") != "ok"]
        unsaid = [name for name in missing if not already_said(answer, name)]
        if unsaid and status == "answered":  # the farmer is always told, even if the model forgot to say it
            answer = f"{answer}\n\n{missing_note(unsaid, findings)}"
        return ChatResponse(
            message=message,
            user_id=user_id,
            thread_id=thread_id,
            answer=answer,
            status=status,
            question=answer if status == "needs_clarification" else None,
            tools_called=tools_called(current_turn(result["messages"])),
            requirements=result.get("requirements"),
            findings=findings,
            missing=missing,
            trace_id=trace_id,
            guardrails=sorted({name for name, _ in events}),
        )
