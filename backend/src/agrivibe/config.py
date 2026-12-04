from typing import Literal

from pydantic import SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, read from the environment or the `.env` file.

    The two API keys have no default, so the app fails at startup when either is
    missing instead of failing on the first request.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: SecretStr
    pinecone_api_key: SecretStr

    chat_model: str = "openai:gpt-5.6-luna"
    embedding_model: str = "text-embedding-3-small"
    embedding_dimension: int = 1536

    pinecone_index: str = "fieldoracle"
    pinecone_cloud: str = "aws"
    pinecone_region: str = "us-east-1"

    chunk_size: int = 1000
    chunk_overlap: int = 150
    search_k: int = 4

    # Two-stage retrieval: fetch RERANK_CANDIDATES chunks, re-score them with a
    # cross-encoder and keep the best SEARCH_K. "none" skips the second stage.
    reranker: Literal["pinecone", "none"] = "pinecone"
    rerank_model: str = "bge-reranker-v2-m3"
    rerank_candidates: int = 20

    # The FieldSat MCP server from Level 6 Lesson 3. Port 8001, because this app uses 8000.
    fieldsat_url: str = "http://127.0.0.1:8001/mcp"

    cors_origins: list[str] = ["http://localhost:3000"]

    # Langfuse tracing. Optional: with no keys the app runs without it.
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"
    # Separates traces in Langfuse: "development" on a laptop, "production" in the deployed stack.
    langfuse_environment: str = "development"

    # Lesson 3: guardrails (core/guardrails.py). GUARDRAILS=false switches them all off, for the before/after demo.
    guardrails: bool = True
    # Input moderation calls OpenAI's Moderations endpoint. MODERATION=false skips it, for example when the
    # API key is not allowed to call it (HTTP 403), rather than recording "moderation_unavailable" on every turn.
    moderation: bool = True
    moderation_model: str = "omni-moderation-latest"
    # Output check: a fertiliser dose above this, per application, is withheld. A demo value, not agronomy advice.
    max_dose_kg_per_ha: int = 150
    # Limits per chat turn, so a confused orchestrator cannot loop and burn tokens.
    max_model_calls: int = 12
    max_tool_calls: int = 10

    # Extension case 5, Ask First: one short clarifying question before any specialist runs when a decision
    # question lacks the field or the problem. ASK_FIRST=false turns it off (the baseline behaviour).
    ask_first: bool = True

    # Extension case 2, Slow and Broken Tools (core/resilience.py).
    # SPECIALIST_TIMEOUT_S: the most one specialist may take. A slower one is reported in /chat's `missing`
    # and the answer goes on without it. It must stay below the frontend's 180 s wait. 90 s, because on live calls
    # FieldOracle (vector search, rerank, a cited answer) took longer than 45 s: the limit is for a stuck
    # specialist, not a normal one. The acceptance demo sets 8.
    specialist_timeout_s: float = 90.0
    # KNOWLEDGE_TIMEOUT_S, optional: the Knowledge Agent's own limit. Unset (the default): it uses
    # SPECIALIST_TIMEOUT_S like every specialist. Set it when a short SPECIALIST_TIMEOUT_S (the demo's 8 s) would
    # cut off FieldOracle, which embeds, searches, reranks and writes a cited answer.
    knowledge_timeout_s: float | None = None
    # TOOL_CACHE_TTL_S: how long a successful read-only FieldSat result is reused. 0 turns the cache off.
    # Open-Meteo updates hourly and Sentinel-2 passes every few days, so 10 minutes loses nothing.
    tool_cache_ttl_s: float = 600.0
    # TOOL_RETRIES: extra attempts for a FieldSat call whose error looks temporary (timeout, 503). 0 turns it off.
    tool_retries: int = 1

    # Lesson 3: the LLM-as-judge used by evals/ and post-deployment evaluation. Pin it; change it on purpose.
    judge_model: str = "openai:gpt-5.6-luna"

    @field_validator("specialist_timeout_s", "tool_cache_ttl_s", "tool_retries", mode="before")
    @classmethod
    def _a_number(cls, value, info: ValidationInfo):
        """Turns 'abc' or an empty value into an error that names the setting."""
        name = (info.field_name or "").upper()
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a number, got {value!r}") from None
        if name == "TOOL_RETRIES":
            if number != int(number):
                raise ValueError(f"TOOL_RETRIES must be a whole number, got {value!r}")
            return int(number)
        return number

    @field_validator("knowledge_timeout_s", mode="before")
    @classmethod
    def _an_optional_number(cls, value):
        """KNOWLEDGE_TIMEOUT_S may be left empty; anything else must be a number."""
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError(f"KNOWLEDGE_TIMEOUT_S must be a number or empty, got {value!r}") from None

    @field_validator("specialist_timeout_s", "knowledge_timeout_s")
    @classmethod
    def _timeout_in_range(cls, value: float | None, info: ValidationInfo) -> float | None:
        if value is not None and not 0 < value <= 170:
            raise ValueError(
                f"{(info.field_name or '').upper()} must be more than 0 and at most 170 seconds (the frontend waits "
                f"180 s for a whole answer), got {value:g}"
            )
        return value

    @field_validator("tool_cache_ttl_s")
    @classmethod
    def _ttl_in_range(cls, value: float) -> float:
        if not 0 <= value <= 86400:
            raise ValueError(f"TOOL_CACHE_TTL_S must be between 0 (cache off) and 86400 seconds (a day), got {value:g}")
        return value

    @field_validator("tool_retries")
    @classmethod
    def _retries_in_range(cls, value: int) -> int:
        if not 0 <= value <= 3:
            raise ValueError(f"TOOL_RETRIES must be between 0 and 3, got {value}")
        return value
