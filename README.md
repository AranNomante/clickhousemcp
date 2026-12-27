# ClickHouse MCP Agent
[![PyPI Downloads](https://static.pepy.tech/personalized-badge/clickhouse-mcp-agent?period=total&units=INTERNATIONAL_SYSTEM&left_color=BLACK&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/clickhouse-mcp-agent)
[![PyPI](https://img.shields.io/pypi/v/clickhouse-mcp-agent)](https://pypi.org/project/clickhouse-mcp-agent/)
[![pydantic-ai-slim](https://img.shields.io/badge/pydantic--ai--slim-1.96.1-blue)](https://pypi.org/project/pydantic-ai-slim/)
[![mcp-clickhouse](https://img.shields.io/badge/mcp--clickhouse-0.4.0-blue)](https://pypi.org/project/mcp-clickhouse/)

AI agent for ClickHouse database analysis via MCP (Model Context Protocol).

A single MCP server (`mcp-clickhouse`) driven by a single agent instance. You can scope what the agent discovers per call with allow-lists (`allowed_tables`, `allowed_databases`). See [Security](#security) for what they do and do not restrict.

## Features

- Query ClickHouse databases using natural language with AI models
- Structured output: `analysis`, `confidence`, `sql_used`
- Easy connection management (predefined or custom)
- Conversational context with message-history pruning/summarization
- No CLI or external .env required — configure at runtime
- Per-call discovery scoping via allow-lists (`allowed_tables`, `allowed_databases`)
- Read-only queries by default (enforced by `mcp-clickhouse`)
- Streamable results via `run_stream()`
- Persistent MCP server mode via `async with ClickHouseAgent()`
- Parallel queries via `run_batch()`
- Lifecycle reset via `reset()`
- Query result cache via `enable_cache=True`
- Vector search and RAG over your documents, stored in ClickHouse (`VectorStore`)
- Typed exception hierarchy for reliable error handling
- Optional `structlog` integration (`pip install ".[logging]"`)

### Supported Providers

| Provider | Key env var | Notes |
|---|---|---|
| Google Gemini | `GOOGLE_API_KEY` | Default |
| OpenAI | `OPENAI_API_KEY` | |
| Anthropic | `ANTHROPIC_API_KEY` | |
| Grok (xAI) | `XAI_API_KEY` | Model prefix `xai:` (e.g. `xai:grok-4`) |
| Groq | `GROQ_API_KEY` | Fast open models (e.g. `groq:llama-3.3-70b-versatile`), free tier |
| Mistral | `MISTRAL_API_KEY` | |
| Cohere | `CO_API_KEY` | |

## Local Development (Docker)

The fastest way to get started — no cloud ClickHouse account needed:

```bash
# Start ClickHouse with seeded demo data (orders + products)
docker compose up -d

# Install the package with dev dependencies
pip install -e ".[dev]"

# Run the examples (set your Google API key first)
GOOGLE_API_KEY=... python examples/example_minimal.py
GOOGLE_API_KEY=... python examples/example_stream.py
GOOGLE_API_KEY=... python examples/example_0_11.py
GOOGLE_API_KEY=... python examples/example_integration.py
GOOGLE_API_KEY=... python examples/example_rag.py
```

The `docker/init.sql` file seeds `demo.orders` (25 orders, May 2026) and `demo.products` (10 products across Electronics, Sports, Home, Books) automatically on first start.

## Quickstart

```python
import asyncio
from agent.clickhouse_agent import ClickHouseAgent
from agent.config import config

config.set_ai_model("openai:gpt-4o-mini")
config.set_model_api_key("openai", "your_api_key_here")
config.set_clickhouse(host="localhost", port="8123", user="default", password="", secure="false")


async def main():
    agent = ClickHouseAgent()
    result = await agent.run(
        allowed_tables=["orders", "products"],
        allowed_databases=["demo"],
        query="give me some insights on the recent data",
    )
    print("Analysis:", result.analysis)
    print("Confidence:", result.confidence)
    print("SQL used:", result.sql_used)


asyncio.run(main())
```

### Persistent server (multiple queries)

Use the context manager to keep the MCP subprocess alive across calls — avoids subprocess startup overhead on every query:

```python
async def main():
    async with ClickHouseAgent() as agent:
        r1 = await agent.run(query="how many orders were placed last week?")
        r2 = await agent.run(query="which products are selling fastest?", message_history=r1.messages)
```

If the subprocess dies, calls that hit the dead one raise `MCPConnectionError`, and the next call starts a new one. After that, each call starts its own subprocess, which is slower. Leave the `async with` block and enter it again to keep one running.

### Streaming

`run_stream()` yields each agent step as it completes. If you may stop early, wrap it in `aclosing()` so the run and its MCP subprocess are shut down right away:

```python
from contextlib import aclosing

async with aclosing(agent.run_stream(query="how many orders?")) as stream:
    async for node in stream:
        print(node)
print(agent.last_sql_used)
```

### Parallel queries

`run_batch()` runs up to 10 questions at the same time. Each agent also sends at most 10 SQL queries to `mcp-clickhouse` at once, which is what it can execute in parallel; the rest wait without using up their query timeout.

```python
async with ClickHouseAgent() as agent:
    results = await agent.run_batch(
        ["how many orders?", "total revenue?", "top 5 products?"],
        allowed_databases=["demo"],
    )
    for r in results:
        print(r.analysis)

    # Keep successful results when some queries fail:
    mixed = await agent.run_batch(["ok query", "bad query"], return_exceptions=True)
    # -> [RunResult, Exception] in input order
```

### Connection presets and options

```python
config.use_connection("local")  # localhost:8123, no TLS (docker compose)
config.use_connection("playground")  # public ClickHouse demo server

# Ports and flags accept ints/bools; extra options are passed to mcp-clickhouse
config.set_clickhouse(
    host="ch.internal",
    port=8443,
    user="agent_reader",
    password="...",
    secure=True,
    database="demo",
    role="analyst",
    query_timeout=60,
    connect_timeout=10,
)
```

`use_connection()` clears `database`, `role` and `verify`, because they belong to the previous server. Set them afterwards if the new connection needs them.

### Query result cache

```python
agent = ClickHouseAgent(enable_cache=True)
result = await agent.run(query="how many orders?", allowed_databases=["demo"])
# identical call returns instantly from cache for 5 minutes (stateless queries only, latest 256 kept,
# answers after a failed query are not cached)
```

### Lifecycle reset

```python
agent = ClickHouseAgent()
await agent.run(query="...")
await agent.reset()  # tear down MCP subprocess
await agent.run(query="...")  # re-initializes on next call
```

### Switching providers

All providers use the same interface — just swap the model string and key. The provider is read from the model prefix (`openai:`, `anthropic:`, ...), and a key passed to `set_model_api_key` overrides one already in the environment:

```python
# Anthropic Claude 4
config.set_ai_model("anthropic:claude-sonnet-4-6")
config.set_model_api_key("anthropic", "your_key")

# Google Gemini
config.set_ai_model("google:gemini-3.1-flash-lite")
config.set_model_api_key("google", "your_key")

# Grok (xAI)
config.set_ai_model("xai:grok-4")
config.set_model_api_key("xai", "your_key")

# Groq (fast open models, free tier — good for testing)
config.set_ai_model("groq:llama-3.3-70b-versatile")
config.set_model_api_key("groq", "your_key")
```

## Vector Search and RAG

`VectorStore` splits documents into chunks, embeds them and keeps them in a ClickHouse table. Use it on its own for semantic search, or pass it to the agent so it can answer from documents and SQL together:

```python
from agent import ClickHouseAgent, Document, VectorStore, config

config.set_embedding_model("openai:text-embedding-3-small")  # default: google:gemini-embedding-001
config.set_model_api_key("openai", "your_key")

store = VectorStore("documents", database="demo")
await store.add_documents(
    [Document(id="returns-policy", text="Orders can be returned within 30 days...", metadata={"kind": "policy"})]
)

# Vector search
hits = await store.search("can I send my shoes back?", limit=5, metadata_filter={"kind": "policy"})
print(hits[0].score, hits[0].doc_id, hits[0].text)

# RAG: the agent gets a search_documents tool and decides when to use it
agent = ClickHouseAgent(vector_store=store)
result = await agent.run(query="How many running shoes did we sell, and can customers return them?")
print(result.analysis, result.sql_used, [s.doc_id for s in result.sources])
```

- **Embedding models:** Google, OpenAI and Cohere work out of the box, using the same API keys as chat models. Any other [pydantic-ai embedding model](https://ai.pydantic.dev/embeddings/) can be passed as `embedding_model=`. Anthropic, Groq and Mistral models can't be used for embeddings here, so pair them with one of the others.
- **Changing models:** a table only works with the embedding model and vector size it was created with; anything else raises `VectorStoreError`. Re-embed into a new table to switch.
- **Updating:** adding a document with an existing `id` replaces it. `delete_documents([...])` removes documents.
- **Scale:** searches are exact by default. For large tables, `VectorStore(..., vector_index=True)` creates the table with an approximate HNSW index (ClickHouse 25.8+). Searches with `metadata_filter` don't use the index, so that no matches are missed.
- **Permissions:** `add_documents()` writes directly to ClickHouse and needs `CREATE TABLE`, `INSERT`, `SELECT` and `ALTER DELETE` on the table; searching only needs `SELECT`. The agent itself stays read-only. To keep its user read-only too, load documents through a store with its own `connection=ClickHouseConfig(...)`.
- **Allow-lists:** a store passed to the agent is searchable whatever `allowed_databases` and `allowed_tables` say, except that `allowed_tables=[]` blocks it along with every other tool. Only add documents that everyone using that agent may read.

## Security

**Queries are read-only.** `mcp-clickhouse` runs every query with ClickHouse's `readonly` setting unless `CLICKHOUSE_ALLOW_WRITE_ACCESS=true` is set for the server, so the agent cannot modify data.

**Allow-lists scope discovery; they are not an access control.** `allowed_databases` and `allowed_tables` filter what the `list_databases` and `list_tables` tools return, which keeps the model focused on the right tables. An `allowed_tables` pattern that matches more than 50 tables lists them by name only. They do **not** inspect the SQL passed to `run_query`: a model that writes `SELECT * FROM other_db.other_table` directly can still read it.

**To restrict what can be read, use ClickHouse permissions.** Connect with a ClickHouse user that only has `SELECT` grants on the data the agent may see:

```sql
CREATE USER agent_reader IDENTIFIED BY '...';
GRANT SELECT ON demo.orders TO agent_reader;
GRANT SELECT ON demo.products TO agent_reader;
```

ClickHouse then rejects any query outside those grants, whatever SQL the model generates. You can also pass `role=` to `config.set_clickhouse()` to run the agent under a specific ClickHouse role.

## Message History & Summarization

Pass `message_history` between calls for multi-turn conversations. When the conversation's context size (the latest response's token usage) exceeds `summarize_config.token_limit`, the history is replaced by a short summary written by a separate summarizer agent. The summarizer can use a different provider from the main agent; give it its own key, or summarization is skipped with a warning. If the summarizer fails, the run continues with the full history. The default limit is 50,000 tokens:

```python
summarize_config.set_token_limit(20000)
summarize_config.set_ai_model("google:gemini-3.1-flash-lite")
summarize_config.set_model_api_key("google", "your_key")
```

## Output

Each call to `ClickHouseAgent.run()` returns a `RunResult`:

| Field | Description |
|---|---|
| `analysis` | Natural-language result text from the model |
| `confidence` | Confidence level (1–10) |
| `sql_used` | List of SQL strings executed during the run |
| `messages` | Full (possibly pruned/summarized) message history |
| `new_messages` | Only messages created in the latest turn |
| `last_message` | The last message in the conversation |
| `usage` | Token/usage statistics for the run (embedding requests not included) |
| `sources` | Document chunks retrieved during the run, when the agent has a `VectorStore` |

## Error Handling

All errors raise from a typed hierarchy so you can catch at the right level:

```python
from agent.exceptions import ClickHouseMCPError, MCPConnectionError, AgentExecutionError, VectorStoreError

try:
    result = await agent.run(query="...")
except MCPConnectionError:
    # MCP subprocess failed to start or connection dropped
    ...
except AgentExecutionError:
    # Agent logic failed during the run
    ...
except VectorStoreError:
    # Embedding, storing or searching documents failed
    ...
except ClickHouseMCPError:
    # Any library error
    ...
```

## Requirements

- Python 3.10+
- An AI provider API key (Google, OpenAI, Anthropic, Grok, Groq, Mistral, or Cohere)

All dependencies are managed via `pyproject.toml`.

## Evals

The tests use scripted models, so they can't tell how well a real model answers. The evals do: they ask a real model questions about the demo data (counts, sums, dates, a join, a follow-up question, and one the data can't answer) and compare the value in the reply's last line (`ANSWER: ...`) with the known one. They need the local ClickHouse from above, an API key, and use paid tokens:

```bash
docker compose up -d
GOOGLE_API_KEY=... python evals/run_evals.py
OPENAI_API_KEY=... python evals/run_evals.py --model openai-chat:gpt-4o-mini
```

At the end, the script prints pass or fail, time and tokens per question, and exits with code 1 if any fails. Use it to compare models, or to check a change to the instructions. Models vary between runs, so repeat it before trusting a small difference. RAG is not covered. Evals are not part of the PyPI package; run them from a clone of the repository.

## Roadmap

### ✅ Done (0.11.x)

- MCP integration via `pydantic_ai.mcp.MCPServerStdio`
- SQL generation/execution via MCP tools
- Schema inspection (databases/tables/columns)
- Config-driven connections (playground/local/custom)
- Discovery scoping via per-call allow-lists (`allowed_tables`, `allowed_databases`)
- Runtime provider/model selection and API key management
- Structured outputs (`ClickHouseOutput`) and `RunResult` with `sql_used`
- Message history pruning/summarization
- Streaming results via `run_stream()`
- Persistent MCP server via `async with ClickHouseAgent()`
- Typed exception hierarchy
- Local development via Docker (`docker compose up -d`)
- `ruff` linting, Python 3.13 support, CI hardened
- Async batch queries via `run_batch()`
- `reset()` for lifecycle control
- Query result cache (`enable_cache=True`)
- `structlog` optional dep (`pip install ".[logging]"`)

### ✅ 0.12 — Stable

- API locked — no breaking changes without a major version
- All known bugs resolved
- `py.typed` check added to CI
- `mypy agent/` added to CI matrix
- Updated to `mcp-clickhouse` 0.4.0; `list_databases` tool now enforced by `allowed_databases` allow-list
- Default model updated to `google:gemini-3.1-flash-lite`

### ✅ 0.12.1 — Fixes

- Allow-list filtering now works against real `mcp-clickhouse` responses (previously bypassed)
- Contract tests against the real `mcp-clickhouse` server, and live tests against ClickHouse in CI
- Grok (xAI) and Groq provider setup corrected

### ✅ 0.13 — Fixes and connection options

- Multi-turn history summarization fixed (it previously wiped the conversation); default `token_limit` raised to 50,000
- `role`, `database`, `verify` and timeout options passed to `mcp-clickhouse` (ClickHouse-enforced access control)
- `config.use_connection()` presets, `run_batch(return_exceptions=True)`, `last_sql_used`
- Provider derived from the model prefix; explicit API keys override env vars
- Wire tests against a fake OpenAI-compatible server; live tests for roles and timeouts

### ✅ 0.14 — Vector search, RAG and reliability

- Vector search and RAG over documents stored in ClickHouse (`VectorStore`, `ClickHouseAgent(vector_store=...)`)
- Cancelled runs and streams stopped early no longer leave the MCP server running; a crashed server is replaced on the next run
- At most 10 SQL queries at a time per agent, so large batches and many users no longer cause query timeouts
- Result cache expires after 5 minutes and is limited to 256 entries
- Full `allowed_tables` listings for patterns that match more than 50 tables
- Evals that grade a real model on the demo data

### 🚧 Next

- Migrate to pydantic-ai 2.x (`MCPToolset`) and `mcp-clickhouse` 0.7

### 🔭 Post-1.0 — Future

- FastAPI standalone deployment option

## Contributing

Open an issue or pull request for features or fixes.
