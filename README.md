# AgriVibe

**Demo video:** [Watch the demo](https://drive.google.com/file/d/1ZB9EAxMYjzw8kbyYQKeqwoH4EwavUf1q/view?usp=sharing) · **Live system:** http://13.204.53.99/

A multi-agent advisory assistant for paddy farmers in Sri Lanka. A Gradio frontend talks to a FastAPI backend, where
an orchestrator consults four specialist agents (Weather, Farm Context, Agri Knowledge, Advisory). The specialists
read field evidence from the FieldSat MCP server and agricultural documents from Pinecone.

This fork extends the baseline with two extension cases:

| Case | What it adds |
|---|---|
| **5 · Ask First** | One short clarifying question, before any specialist runs, when a decision lacks the field or the problem. `/chat` returns `status: "needs_clarification"` and `question`. Never more than two questions in a row; no field question when the farmer's field is saved. |
| **2 · Slow and Broken Tools** | A time limit per specialist (`SPECIALIST_TIMEOUT_S`). `/chat` returns `missing`, the specialists that failed or timed out, and the answer says what is missing. A cache for read-only FieldSat readings (`TOOL_CACHE_TTL_S`), where failures are never cached. One retry for temporary errors. |

| Document | What it covers |
|---|---|
| [docs/extension.md](docs/extension.md) | Design note: problem, design, where it plugs in, alternatives, trade-offs, limitations |
| [docs/architecture.md](docs/architecture.md) | Architecture diagrams of the extended system |
| [docs/evaluation.md](docs/evaluation.md) | Tests, golden set, eval gate, manual scenarios, failures found |
| [docs/deployment.md](docs/deployment.md) | Deploying to AWS EC2 from scratch, and tearing it down |

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker with Compose v2
- API keys:
  - OpenAI
  - Pinecone (free Starter plan)
  - Copernicus Data Space OAuth client (free)
  - Langfuse (free Hobby plan; required for this project)

## Environment variables

Copy `.env.example` to `.env` at the repository root for Compose. The backend and FieldSat folders have their own
`.env.example` files for running them on their own. Never commit `.env`.

| Variable | Used by | Default | Meaning |
|---|---|---|---|
| `OPENAI_API_KEY` | backend | (required) | chat model, embeddings, moderation |
| `PINECONE_API_KEY` | backend | (required) | the FieldOracle index |
| `COPERNICUS_CLIENT_ID`, `COPERNICUS_CLIENT_SECRET` | FieldSat | (required) | live Sentinel-2 data |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_BASE_URL` | backend | – | one trace per chat turn |
| `LANGFUSE_ENVIRONMENT` | backend | `production` in Compose, `development` otherwise | separates traces in Langfuse |
| `MODERATION` | backend | `true` | input moderation (baseline guardrail) |
| `FRONTEND_PORT` | Compose | `7860` | the only published port (`80` on the server) |
| **`ASK_FIRST`** | backend | `true` | case 5: clarifying questions on or off |
| **`SPECIALIST_TIMEOUT_S`** | backend | `90` | case 2: the most one specialist may take, in seconds (more than 0, at most 170) |
| **`KNOWLEDGE_TIMEOUT_S`** | backend | empty | case 2: optional, the Knowledge Agent's own limit in seconds; empty means `SPECIALIST_TIMEOUT_S` (set 90 with the demo's 8 s) |
| **`TOOL_CACHE_TTL_S`** | backend | `600` | case 2: how long a successful weather or satellite reading is reused, in seconds; `0` turns the cache off (0 to 86400) |
| **`TOOL_RETRIES`** | backend | `1` | case 2: extra attempts for a FieldSat call whose error looks temporary (0 to 3) |
| `DOMAIN` | `compose.https.yaml` | – | optional HTTPS: your domain |

An invalid value stops the backend at startup with an error that names the setting, for example
`SPECIALIST_TIMEOUT_S must be more than 0 and at most 170 seconds…`.

## Run with Docker Compose

```bash
cp .env.example .env        # fill in the keys
docker compose up -d --build
```

The app runs at http://localhost:7860. Then upload the three PDFs in `backend/samples/` through `POST /documents`
(see backend/README.md, or step 7 of docs/deployment.md).

**Failure testing, locally only.** FieldSat's demo mode adds SL-PADDY-SLOW, -SAT-FAIL, -WEATHER-FAIL, -POOR and
-INJECT:

```bash
echo "SPECIALIST_TIMEOUT_S=8" >> .env
echo "KNOWLEDGE_TIMEOUT_S=90" >> .env
docker compose -f compose.yaml -f compose.demo.yaml up -d --build
```

## Run each service on its own

```bash
cd fieldsat && uv sync && cp .env.example .env
uv run fieldsat --transport http --port 8001          # add --demo for the verification fields
```

```bash
cd backend && uv sync && cp .env.example .env
uv run fastapi dev
```

```bash
cd frontend && uv sync && cp .env.example .env
AGRIVIBE_BACKEND_MODE=lesson2 uv run python app.py
```

## Tests

```bash
cd backend && uv run pytest     # 134 tests, fakes only: no keys, no network
cd frontend && uv run pytest    # 49 tests
cd fieldsat && uv run pytest    # 55 tests
uvx ruff check .                # lint, in each folder
```

The extension's tests are `backend/tests/test_ask_first.py`, `backend/tests/test_slow_and_broken.py`,
`backend/tests/test_golden.py` and the new cases in `frontend/tests/test_messages.py`.

## Evals

The golden set (`backend/evals/golden.jsonl`) runs the real model on a frozen FieldSat. CI runs the smoke set on every
pull request that changes `backend/src` or `backend/evals`, and fails it below the baseline or on a failed `safety`
item. That needs `OPENAI_API_KEY` as a GitHub Actions secret on the fork.

```bash
cd backend
uv run python -m evals.run_evals --set smoke --runs 3      # what the gate is based on
uv run python -m evals.run_evals --set ask_first           # one case's items
uv run python -m evals.run_evals --set slow_tools
uv run python -m evals.gate                                # pass or fail against evals/baseline.json
```

## Manual scenarios

`backend/scripts/manual_scenarios.py` runs the manual test table against a running backend and prints Markdown rows
with Langfuse links for docs/evaluation.md:

```bash
docker compose exec -T -e LANGFUSE_PROJECT_ID=<id> backend python - --group live < backend/scripts/manual_scenarios.py
```

## Deploy

See [docs/deployment.md](docs/deployment.md): one EC2 instance with Docker Compose, only the frontend public, secrets
in `.env` on the server, and cost controls.
