# Architecture of the extended AgriVibe

GitHub renders the diagrams below. New parts are drawn with a thick border: Ask First (extension case 5) and the
time limits, tool cache and retry (extension case 2).

## Services and what is public

```mermaid
flowchart LR
    farmer([Farmer's browser])

    subgraph ec2["EC2 instance · security group: frontend port + SSH from my IP only"]
        direction LR
        subgraph net["Compose network (private)"]
            direction LR
            fe["frontend<br/>Gradio · :7860"]
            be["backend<br/>FastAPI + agents · :8000"]
            fs["fieldsat<br/>FastMCP · :8001"]
        end
        env[(".env on the server<br/>chmod 600<br/>never in git or images")]
    end

    farmer -- "HTTP :80 (published)" --> fe
    fe -- "HTTP /chat · 180 s timeout" --> be
    be -- "MCP streamable HTTP" --> fs
    fs -- HTTPS --> cop["Copernicus Sentinel-2"]
    fs -- HTTPS --> om["Open-Meteo"]
    be -- HTTPS --> oai["OpenAI<br/>chat, embeddings, moderation"]
    be -- HTTPS --> pc["Pinecone<br/>index + bge reranker"]
    be -- "traces + scores" --> lf["Langfuse Cloud<br/>environment=production"]
    env -. env_file .-> be
    env -. env_file .-> fs
```

Only the frontend publishes a port. The backend and FieldSat have no `ports:` entry, so they are reachable only by
service name inside the Compose network. If FieldSat stops, the backend keeps serving: each specialist that needs it
is reported in `missing`. If the backend stops, the frontend shows "No answer this time". Every service has a health
check and `restart: unless-stopped`.

## One chat turn

```mermaid
flowchart TD
    msg["POST /chat<br/>message, user_id, thread_id"] --> mod["InputModeration · PII redaction<br/>(baseline guardrails)"]
    mod -- flagged --> refuse["Polite refusal · status answered"]
    mod --> ask{{"AskFirst (case 5)<br/>ModelReader + match_field<br/>what does this question type need?"}}
    ask -- "field or problem missing<br/>and fewer than 2 questions in a row" --> q["status: needs_clarification<br/>question · thread_id<br/>pending saved in the thread · no agent called"]
    ask -- "nothing missing<br/>(or the 2-question limit was reached)" --> orch["Orchestrator<br/>save_requirements → central memory"]
    orch --> par["Specialists in parallel<br/>each inside run_with_timeout (case 2)"]
    par --> w["Weather Agent"]
    par --> f["Farm Context Agent"]
    par --> k["Knowledge Agent · Pinecone"]
    w & f --> mw{{"FieldSatReport (field pin)<br/>ToolResultCache · ToolRetry (case 2)"}}
    mw -- "miss · or never-cached failure" --> fs["FieldSat MCP"]
    mw -- "hit within TOOL_CACHE_TTL_S" --> cached["cached reading<br/>event tool_cache_hit"]
    w & f & k --> find["findings in central memory<br/>status ok · failed · timed_out"]
    find --> adv["Advisory Agent (decisions)<br/>sees which evidence is missing"]
    adv --> out["ChatService builds the response<br/>missing = specialists that failed or timed out<br/>adds one 'Missing information' sentence if the answer did not say it"]
    orch --> out
    out --> resp["answer · status · question · tools_called<br/>requirements · findings · missing · guardrails · trace_id"]
```

## Where each piece lives

| Piece | File | Plugs in as |
|---|---|---|
| Ask First rules, `AskFirst`, `ModelReader`, `match_field` | `backend/src/agrivibe/agents/orchestrator/clarify.py` | orchestrator middleware, after the guardrails, before any model call |
| `pending`, `questions_in_a_row`, `status` | `agents/orchestrator/memory.py` (`AgriVibeState`) | thread state in the checkpointer |
| Registered fields for matching | `core/mcp.py` (`registered_fields`) | read once at startup in `main.py` |
| `run_with_timeout`, `ToolResultCache`, `ToolRetry` | `backend/src/agrivibe/core/resilience.py` | timeout around each `ask_*` specialist; cache and retry next to each FieldSat call |
| Finding status, timeout handling | `agents/orchestrator/tools.py` | inside the `ask_*` tools |
| `missing`, the missing-information sentence | `service/chatting.py` | after the run, from the turn's events |
| New response fields | `models/chat.py` | `status`, `question`, `missing` |
| Settings and validation | `config.py` | `ASK_FIRST`, `SPECIALIST_TIMEOUT_S`, `TOOL_CACHE_TTL_S`, `TOOL_RETRIES` |
| UI | `frontend/contracts/messages.py`, `api/models.py` | "Needs one more detail", missing specialists, "Timed out" |
