"""ClickHouse support agent that combines PydanticAI with ClickHouse MCP server.

This agent uses a similar pattern to the bank support example but integrates
with ClickHouse via MCP server for database queries.
"""

import asyncio
import contextvars
import json
import logging
import sys
import time
from collections.abc import AsyncGenerator, Coroutine
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, Literal, overload

import anyio
from pydantic import Field
from pydantic_ai import Agent, FunctionToolset
from pydantic_ai.mcp import CallToolFunc, MCPServerStdio, RunContext
from pydantic_ai.messages import ModelMessage, ModelResponse, RetryPromptPart
from pydantic_ai.usage import RunUsage

from agent.default_instruction import RAG_INSTRUCTIONS, DefaultInstructions
from agent.exceptions import AgentExecutionError, MCPConnectionError, VectorStoreError
from agent.vector_store import SearchResult, VectorStore

try:
    import structlog  # type: ignore[import-not-found]

    logger = structlog.get_logger(__name__)
except ImportError:
    logger = logging.getLogger(__name__)  # type: ignore[assignment]

# Per-task SQL accumulator — set at the start of each run() call so concurrent
# runs on the same agent instance each track their own SQL independently.
_sql_used_var: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("_sql_used", default=None)
# Same, for document chunks retrieved through search_documents.
_sources_var: contextvars.ContextVar[list[SearchResult] | None] = contextvars.ContextVar("_sources", default=None)

_MAX_SEARCH_RESULTS = 20
# mcp-clickhouse runs 10 queries at a time, and time spent queued counts towards its query timeout.
_MAX_CONCURRENT_QUERIES = 10
_MAX_CONCURRENT_RUNS = 10  # per run_batch() call, to avoid flooding the AI provider
_CACHE_TTL_SECONDS = 300
_CACHE_MAX_ENTRIES = 256


def _is_connection_error(e: BaseException) -> bool:
    """MCP stdio failures surface as an anyio TaskGroup exception group, or a closed stream once the server died."""
    names = ("ExceptionGroup", "BaseExceptionGroup", "ClosedResourceError", "BrokenResourceError")
    return type(e).__name__ in names or "TaskGroup" in str(e)


def _copy_result(r: "RunResult") -> "RunResult":
    """Shallow-copy a cached RunResult so callers can't mutate the cached lists."""
    return replace(
        r,
        messages=list(r.messages),
        new_messages=list(r.new_messages),
        sql_used=list(r.sql_used),
        sources=list(r.sources),
    )


def _parse_tool_result(result: Any) -> Any:
    """Decode a JSON-encoded MCP tool result into Python objects.

    ``mcp-clickhouse`` tools are annotated ``-> str`` and return ``json.dumps(...)``,
    so the value reaching ``process_tool_call`` is a JSON *string*, not a list/dict.
    Non-JSON strings and already-decoded values are returned unchanged.
    """
    if isinstance(result, str):
        text = result.strip()
        if text.startswith(("[", "{")):
            try:
                return json.loads(text)
            except ValueError:
                return result
    return result


async def _uninterrupted(cleanup: Coroutine[Any, Any, bool | None]) -> bool | None:
    """Run ``cleanup`` in its own task, so it finishes even if the caller is cancelled.

    When a web client disconnects or a timeout fires, the cancellation would otherwise interrupt
    pydantic-ai's shutdown too and leave the MCP subprocess running.
    """
    return await asyncio.shield(asyncio.create_task(cleanup))


class _MCPServer(MCPServerStdio):
    async def __aexit__(self, *args: Any) -> bool | None:
        return await _uninterrupted(super().__aexit__(*args))


@dataclass
class ClickHouseDependencies:
    """Dependencies for ClickHouse connection and MCP server configuration."""

    host: str
    port: str
    user: str
    password: str = ""
    secure: bool = True
    allowed_tables: list[str] | None = None
    allowed_databases: list[str] | None = None


@dataclass
class ClickHouseOutput:
    """Output structure for ClickHouse agent responses."""

    analysis: str
    confidence: Annotated[int, Field(description="Confidence in the analysis: 1 = guess, 10 = certain")]


@dataclass
class RunResult:
    """Result structure for agent run method."""

    messages: list[ModelMessage]
    new_messages: list[ModelMessage]
    usage: RunUsage
    analysis: str
    confidence: int
    sql_used: list[str] = field(default_factory=list)
    last_message: ModelMessage | None = None
    sources: list[SearchResult] = field(default_factory=list)


class ClickHouseAgent:
    """
    ClickHouse MCP Agent that uses PydanticAI for database queries.

    Supports both one-shot calls (MCP server starts/stops per run) and persistent
    server mode via ``async with ClickHouseAgent() as agent:``.

    With ``vector_store``, the agent also gets a ``search_documents`` tool and can answer from
    the stored documents (RAG). The chunks it retrieved are in ``RunResult.sources``.
    """

    server: MCPServerStdio | None
    env: dict[str, str]
    agent: Agent[ClickHouseDependencies, ClickHouseOutput] | None
    _in_context: bool
    _sql_used: list[str]
    _sources: list[SearchResult]
    # Values are (expiry on the monotonic clock, result), oldest first.
    _cache: dict[tuple[str, frozenset[str] | None, frozenset[str] | None], tuple[float, "RunResult"]]
    _enable_cache: bool

    def __init__(
        self,
        instructions: str | None = None,
        retries: int = 3,
        output_retries: int = 3,
        enable_cache: bool = False,
        vector_store: VectorStore | None = None,
    ):
        from .config import config

        # Set up environment for MCP server
        self.env = config.mcp_server_env()
        # Defer heavy initialization (model provider may require API keys).
        self.server = None
        self.agent = None
        self._in_context = False
        self._sql_used = []
        self._sources = []
        self._cache = {}
        # Not asyncio.Semaphore: that one can't be reused across asyncio.run() calls.
        self._query_slots = anyio.Semaphore(_MAX_CONCURRENT_QUERIES)
        self._enable_cache = enable_cache
        self._vector_store = vector_store
        self._model: Any = None  # set when a crashed agent is replaced; otherwise config decides
        self._instructions = instructions
        self._retries = retries
        self._output_retries = output_retries

    def _ensure_agent(self) -> None:
        """Lazy-initialize MCP server and Agent to avoid requiring API keys at import/instantiation time."""
        if self.agent is not None and self.server is not None:
            return

        from .config import apply_api_key, config, provider_from_model

        model: Any = self._model or config.ai_model

        # Export the API key now (not at __init__) so keys set after construction still apply.
        if self._model is None:
            apply_api_key(config.model_api, provider_from_model(config.ai_model) or config.model_provider)

        # Initialize MCP server and agent when first needed
        # MCPServerStdio is deprecated in pydantic-ai 1.102+ but the replacement
        # (MCPToolset + StdioTransport) requires fastmcp>=2.14 which conflicts with
        # mcp-clickhouse's fastmcp constraint. Revisit when mcp-clickhouse upgrades.
        # Launch via this interpreter so it works without the venv's scripts dir on PATH.
        self.server = _MCPServer(
            sys.executable,
            args=["-m", "mcp_clickhouse.main"],
            env=self.env,
            process_tool_call=self.process_tool_call,
        )

        if self._instructions is None:
            self._instructions = DefaultInstructions().instructions

        instructions = self._instructions
        toolsets: list[Any] = [self.server]
        if self._vector_store is not None:
            instructions = f"{instructions}\n\n{RAG_INSTRUCTIONS}"
            toolsets.append(FunctionToolset([self.search_documents]))

        self.agent = Agent[ClickHouseDependencies, ClickHouseOutput](  # type: ignore[call-overload]
            model=model,
            deps_type=ClickHouseDependencies,
            output_type=ClickHouseOutput,
            toolsets=toolsets,
            instructions=instructions,
            tool_retries=self._retries,
            output_retries=self._output_retries,
        )

    async def __aenter__(self) -> "ClickHouseAgent":
        """Enter persistent-server mode: MCP subprocess starts once and stays running.

        If the subprocess dies, runs that hit it raise ``MCPConnectionError`` and later runs each start
        their own; leave and re-enter to get a persistent one again.
        """
        self._ensure_agent()
        if self.agent is None:
            raise MCPConnectionError("Agent failed to initialize.")
        try:
            await self.agent.__aenter__()
        except Exception as e:
            raise MCPConnectionError("MCP server failed to start.") from e
        self._in_context = True
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Exit persistent-server mode and shut down the MCP subprocess."""
        try:
            if self._in_context and self.agent is not None:
                await _uninterrupted(self.agent.__aexit__(*args))
        finally:
            self._in_context = False
            self._model = None
            self.server = None
            self.agent = None

    async def _discard(self, broken: Agent[ClickHouseDependencies, ClickHouseOutput] | None) -> None:
        """Forget an agent whose MCP server died, so the next run starts a new one."""
        if broken is None or self.agent is not broken:
            return  # already replaced; a late error must not discard the replacement
        entered = self._in_context
        self._in_context = False
        self._model = broken.model  # config may have been changed for another agent since
        self.server = None
        self.agent = None
        if entered:
            await _uninterrupted(broken.__aexit__(None, None, None))

    async def reset(self) -> None:
        """Tear down and reset the agent so the next run() re-initializes from scratch.

        Safe to call outside a context manager. In persistent-server mode, exit the
        ``async with`` block instead — ``reset()`` is intended for one-shot usage.
        """
        if self.agent is not None:
            try:
                await self.agent.__aexit__(None, None, None)
            except Exception:
                pass
        self._model = None
        self.server = None
        self.agent = None
        self._in_context = False
        self._sql_used = []
        self._sources = []
        self._cache = {}

    async def _use_history_processor(self, message_history: list[ModelMessage] | None = None) -> list[ModelMessage]:
        from .config import config
        from .history_processor import history_processor

        # Each response's input tokens already include all earlier messages, so the latest
        # response's usage is the current context size. Summing every response overcounts.
        total_tokens = 0
        for m in reversed(message_history or []):
            if isinstance(m, ModelResponse):
                total_tokens = m.usage.total_tokens
                break

        # Ensure we always pass a concrete list to the processor
        concrete_history: list[ModelMessage] = message_history or []
        return await history_processor(total_tokens, concrete_history, config.model_provider)

    def _get_clickhouse_deps(
        self,
        allowed_tables: list[str] | None = None,
        allowed_databases: list[str] | None = None,
    ) -> ClickHouseDependencies:
        """Build ClickHouseDependencies and set per-call allowed_tables and allowed_databases.

        allowed_tables=[] blocks all table-listing tool calls.
        allowed_databases=[] blocks all databases (returns empty for every list_tables call).
        Pass None for unrestricted access.
        """
        deps = ClickHouseDependencies(
            host=self.env["CLICKHOUSE_HOST"],
            port=self.env["CLICKHOUSE_PORT"],
            user=self.env["CLICKHOUSE_USER"],
            password=self.env["CLICKHOUSE_PASSWORD"],
            secure=self.env["CLICKHOUSE_SECURE"].lower() == "true",
        )

        # Assign per-call allow-lists directly (no merge/dedupe).
        if allowed_tables is not None:
            deps.allowed_tables = allowed_tables
        if allowed_databases is not None:
            deps.allowed_databases = allowed_databases

        return deps

    def _make_cache_key(
        self,
        query: str,
        allowed_tables: list[str] | None,
        allowed_databases: list[str] | None,
    ) -> tuple[str, frozenset[str] | None, frozenset[str] | None]:
        return (
            query,
            frozenset(allowed_tables) if allowed_tables is not None else None,
            frozenset(allowed_databases) if allowed_databases is not None else None,
        )

    async def run(
        self,
        allowed_tables: list[str] | None = None,
        allowed_databases: list[str] | None = None,
        message_history: list[ModelMessage] | None = None,
        query: str = "SHOW_TABLES",
    ) -> RunResult:
        return await self._run(
            query=query,
            allowed_tables=allowed_tables,
            allowed_databases=allowed_databases,
            message_history=message_history,
            summarize=True,
        )

    async def _run(
        self,
        *,
        query: str,
        allowed_tables: list[str] | None,
        allowed_databases: list[str] | None,
        message_history: list[ModelMessage] | None,
        summarize: bool,
    ) -> RunResult:
        """``run()``, with ``summarize=False`` for a history that was already processed."""
        # Cache lookup — only for stateless (no history) calls.
        # Capture now: _use_history_processor always returns a list (never None),
        # so we can't re-check message_history is None after calling it.
        is_stateless = message_history is None
        if self._enable_cache and is_stateless:
            cached = self._cache.get(self._make_cache_key(query, allowed_tables, allowed_databases))
            if cached is not None and time.monotonic() < cached[0]:
                return _copy_result(cached[1])

        agent: Agent[ClickHouseDependencies, ClickHouseOutput] | None = None
        try:
            self._ensure_agent()
            agent = self.agent
            if agent is None:
                raise MCPConnectionError("Agent failed to initialize.")

            # Use a per-call list via contextvar so concurrent run() calls on the same
            # agent instance each track their own SQL without mixing.
            local_sql: list[str] = []
            local_sources: list[SearchResult] = []
            token = _sql_used_var.set(local_sql)
            sources_token = _sources_var.set(local_sources)
            try:
                if summarize:
                    message_history = await self._use_history_processor(message_history)
                deps = self._get_clickhouse_deps(allowed_tables=allowed_tables, allowed_databases=allowed_databases)
                if self._in_context:
                    # MCP server is already running — call directly without restarting it.
                    result = await agent.run(query, deps=deps, message_history=message_history)
                else:
                    await agent.__aenter__()
                    try:
                        result = await agent.run(query, deps=deps, message_history=message_history)
                    finally:
                        await _uninterrupted(agent.__aexit__(None, None, None))
            finally:
                _sql_used_var.reset(token)
                _sources_var.reset(sources_token)
                self._sql_used = local_sql  # keep instance var updated for backward compat
                self._sources = local_sources

            all_messages = result.all_messages()
            new_messages = result.new_messages()
            usage = result.usage
            output = result.output
            run_result = RunResult(
                messages=all_messages,
                last_message=all_messages[-1] if all_messages else None,
                new_messages=new_messages,
                usage=usage,
                analysis=output.analysis,
                confidence=min(max(output.confidence, 1), 10),
                sql_used=list(local_sql),
                sources=list(local_sources),
            )
            # A failed tool call can mean an outage, so don't keep serving that answer.
            tool_failed = any(isinstance(part, RetryPromptPart) for m in new_messages for part in m.parts)
            if self._enable_cache and is_stateless and not tool_failed:
                cache_key = self._make_cache_key(query, allowed_tables, allowed_databases)
                self._cache.pop(cache_key, None)  # re-insert at the end, so the first entry is always the oldest
                if len(self._cache) >= _CACHE_MAX_ENTRIES:
                    del self._cache[next(iter(self._cache))]
                self._cache[cache_key] = (time.monotonic() + _CACHE_TTL_SECONDS, _copy_result(run_result))
            return run_result
        except (MCPConnectionError, AgentExecutionError, VectorStoreError):
            raise
        except Exception as e:
            logger.error("MCP agent execution failed: %s", e)
            if _is_connection_error(e):
                await self._discard(agent)
                raise MCPConnectionError(
                    "MCP server connection failed. This might be due to network issues or UV environment conflicts."
                ) from e
            raise AgentExecutionError("MCP agent execution failed.") from e

    @property
    def last_sql_used(self) -> list[str]:
        """SQL executed by the most recently finished run()/run_stream() call.

        Use this after consuming ``run_stream()``, which yields nodes rather than a RunResult.
        With concurrent runs on one instance it reflects whichever finished last; use
        ``RunResult.sql_used`` there instead.
        """
        return list(self._sql_used)

    @property
    def last_sources(self) -> list[SearchResult]:
        """Document chunks retrieved by the most recently finished run; see ``last_sql_used``."""
        return list(self._sources)

    @overload
    async def run_batch(
        self,
        queries: list[str],
        *,
        allowed_tables: list[str] | None = ...,
        allowed_databases: list[str] | None = ...,
        message_history: list[ModelMessage] | None = ...,
        return_exceptions: Literal[False] = ...,
    ) -> list[RunResult]: ...

    @overload
    async def run_batch(
        self,
        queries: list[str],
        *,
        allowed_tables: list[str] | None = ...,
        allowed_databases: list[str] | None = ...,
        message_history: list[ModelMessage] | None = ...,
        return_exceptions: Literal[True],
    ) -> list[RunResult | BaseException]: ...

    async def run_batch(
        self,
        queries: list[str],
        *,
        allowed_tables: list[str] | None = None,
        allowed_databases: list[str] | None = None,
        message_history: list[ModelMessage] | None = None,
        return_exceptions: bool = False,
    ) -> list[RunResult] | list[RunResult | BaseException]:
        """Run multiple queries concurrently against this agent.

        Each query executes in its own asyncio task with an independent SQL-tracking
        context, so ``RunResult.sql_used`` is correct per-query even under concurrency.
        At most 10 of them run at the same time; the rest wait their turn.

        Prefer using ``async with ClickHouseAgent() as agent:`` before calling
        ``run_batch()`` to keep the MCP subprocess alive across all queries.

        By default raises the first exception encountered and discards partial results.
        With ``return_exceptions=True``, failed queries appear as exception objects in
        the returned list (in input order) and the other results are kept.
        """
        # Summarize shared history once, not once per query.
        if message_history:
            message_history = await self._use_history_processor(message_history)
        slots = asyncio.Semaphore(_MAX_CONCURRENT_RUNS)

        async def run_one(query: str) -> RunResult:
            async with slots:
                return await self._run(
                    query=query,
                    allowed_tables=allowed_tables,
                    allowed_databases=allowed_databases,
                    message_history=message_history,
                    summarize=False,
                )

        tasks = [asyncio.create_task(run_one(q)) for q in queries]
        if return_exceptions:
            return list(await asyncio.gather(*tasks, return_exceptions=True))
        try:
            return list(await asyncio.gather(*tasks))
        except Exception:
            for t in tasks:
                t.cancel()
            raise

    async def run_stream(
        self,
        allowed_tables: list[str] | None = None,
        allowed_databases: list[str] | None = None,
        message_history: list[ModelMessage] | None = None,
        query: str = "SHOW_TABLES",
    ) -> AsyncGenerator[Any, None]:
        """Run one query and yield each agent node as it completes.

        To stop early, wrap the generator in ``contextlib.aclosing()`` so the run and its MCP
        server are shut down right away; after a plain ``break`` that happens a little later.
        """
        # MCPServerStdio uses reference counting in __aenter__/__aexit__, so entering
        # agent.iter() while already inside `async with agent:` is safe — no double-start.
        agent: Agent[ClickHouseDependencies, ClickHouseOutput] | None = None
        try:
            self._ensure_agent()
            agent = self.agent
            if agent is None:
                raise MCPConnectionError("Agent failed to initialize.")

            local_sql: list[str] = []
            local_sources: list[SearchResult] = []
            message_history = await self._use_history_processor(message_history)
            deps = self._get_clickhouse_deps(allowed_tables=allowed_tables, allowed_databases=allowed_databases)
            nodes: asyncio.Queue[Any] = asyncio.Queue()
            keep_going: asyncio.Queue[None] = asyncio.Queue()

            # The run gets its own task: its cancel scopes and contextvars must not live in the
            # caller's task, which may abandon this generator or close it from another task.
            async def pump() -> None:
                _sql_used_var.set(local_sql)
                _sources_var.set(local_sources)
                async with agent.iter(query, deps=deps, message_history=message_history) as agent_run:
                    async for node in agent_run:
                        nodes.put_nowait(node)
                        await keep_going.get()  # don't start the next step before the caller asks for it

            task = asyncio.create_task(pump())
            task.add_done_callback(lambda _: nodes.put_nowait(None))  # None marks the end
            try:
                while (node := await nodes.get()) is not None:
                    yield node
                    keep_going.put_nowait(None)
                await task  # raise the run's error, if any
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self._sql_used = local_sql
                self._sources = local_sources

        except (MCPConnectionError, AgentExecutionError, VectorStoreError):
            raise
        except Exception as e:
            logger.error("MCP agent execution failed: %s", e)
            if _is_connection_error(e):
                await self._discard(agent)
                raise MCPConnectionError(
                    "MCP server connection failed. This might be due to network issues or UV environment conflicts."
                ) from e
            raise AgentExecutionError("MCP agent execution failed.") from e

    async def search_documents(
        self, ctx: RunContext[ClickHouseDependencies], query: str, limit: int = 5
    ) -> list[SearchResult]:
        """Search the document collection by meaning and return the most relevant passages.

        Args:
            query: What to look for, as a natural-language phrase or question.
            limit: Maximum number of passages to return (1-20).
        """
        # allowed_tables=[] blocks every tool call, as in process_tool_call.
        if self._vector_store is None or ctx.deps.allowed_tables == []:
            return []
        results = await self._vector_store.search(query, limit=min(max(limit, 1), _MAX_SEARCH_RESULTS))
        sources = _sources_var.get()
        if sources is not None:
            seen = {(s.doc_id, s.chunk_index) for s in sources}
            sources.extend(r for r in results if (r.doc_id, r.chunk_index) not in seen)
        return results

    async def process_tool_call(
        self,
        ctx: RunContext[Any],
        call_tool_func: CallToolFunc,
        tool_name: str,
        tool_args: dict[str, Any],
    ) -> Any:
        allowed_tables = ctx.deps.allowed_tables if ctx.deps else None
        allowed_databases = ctx.deps.allowed_databases if ctx.deps else None

        # allowed_tables=[] explicitly blocks all tool calls (returns empty result immediately).
        # Pass allowed_tables=None to allow unrestricted access.
        if allowed_tables is not None and len(allowed_tables) == 0:
            return []

        if tool_name == "list_databases":
            if allowed_databases is not None and len(allowed_databases) == 0:
                return []
            result = await call_tool_func(tool_name, tool_args, None)
            if allowed_databases is None:
                return result
            databases = _parse_tool_result(result)
            if not isinstance(databases, list):
                # Fail closed: never pass an unfiltered listing through when an allow-list is set.
                logger.warning("list_databases returned an unexpected shape; returning empty list")
                return []
            return [db for db in databases if isinstance(db, str) and db in allowed_databases]

        if tool_name == "list_tables":
            db = tool_args.get("database")
            if not isinstance(db, str):
                return []
            # Block databases not in the allow-list.
            if allowed_databases is not None and db not in allowed_databases:
                return []
            if not isinstance(allowed_tables, list) or not all(isinstance(x, str) for x in allowed_tables):
                # Fallback to single call if allow-list is not a proper list of strings
                return await call_tool_func(tool_name, tool_args, None)
            return await self.list_tables_multi(
                call_tool_func,
                database=db,
                allowed_tables=allowed_tables,
            )

        # Capture SQL from query tool calls for RunResult.sql_used.
        # Prefer the per-call contextvar list (set by run()/run_stream()); fall back to
        # the instance attribute so direct test calls still work.
        query_arg = tool_args.get("query")
        if isinstance(query_arg, str):
            sql_list = _sql_used_var.get(None)
            if sql_list is not None:
                sql_list.append(query_arg)
            else:
                self._sql_used.append(query_arg)

        async with self._query_slots:
            return await call_tool_func(tool_name, tool_args, None)

    async def list_tables_multi(
        self,
        call_tool_func: CallToolFunc,
        database: str,
        allowed_tables: list[str],
    ) -> list[dict[str, Any]]:
        async def fetch(**args: Any) -> tuple[list[Any], str | None]:
            page = _parse_tool_result(await call_tool_func("list_tables", {"database": database, **args}, None))
            # mcp-clickhouse returns {"tables": [...], ...}; fall back to raw list for compat
            if not isinstance(page, dict):
                page = {"tables": page}
            tables = page.get("tables")
            return (tables if isinstance(tables, list) else []), page.get("next_page_token")

        async def list_pattern(pattern: str) -> list[Any]:
            tables, token = await fetch(like=pattern)
            if not token:
                return tables
            # More than one page (50 tables): full details could exceed the model's context, so list
            # every table by name only. The merged list can't carry page tokens, so read all pages.
            names: list[Any] = []
            token = None
            while True:
                tables, token = await fetch(
                    like=pattern, include_detailed_columns=False, page_size=1000, page_token=token
                )
                names.extend({"database": t.get("database"), "name": t.get("name")} for t in tables)
                if not token:
                    return names

        # Run all concurrently; keep going if one pattern fails, but don't report an outage as "no tables"
        results = await asyncio.gather(*(list_pattern(pat) for pat in allowed_tables), return_exceptions=True)
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors and len(errors) == len(results):
            raise errors[0]

        # Merge + de-dupe by (db, name)
        seen: set[tuple[Any, Any]] = set()
        merged: list[dict[str, Any]] = []
        for batch in results:
            if isinstance(batch, BaseException):
                logger.warning("list_tables call failed for one pattern: %s", batch)
                continue
            for r in batch:
                if not isinstance(r, dict):
                    continue
                db, name = r.get("database"), r.get("name")
                if not isinstance(db, str) or not isinstance(name, str):
                    continue
                key = (db, name)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(r)

        return merged
