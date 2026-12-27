"""ClickHouse support agent that combines PydanticAI with ClickHouse MCP server.

This agent uses a similar pattern to the bank support example but integrates
with ClickHouse via MCP server for database queries.
"""

import asyncio
import contextvars
import json
import logging
import sys
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field, replace
from typing import Any, Literal, overload

from pydantic_ai import Agent, FunctionToolset
from pydantic_ai.mcp import CallToolFunc, MCPServerStdio, RunContext
from pydantic_ai.messages import ModelMessage, ModelResponse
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


def _is_connection_error(e: BaseException) -> bool:
    """MCP stdio failures surface as an anyio TaskGroup exception group."""
    return type(e).__name__ in ("ExceptionGroup", "BaseExceptionGroup") or "TaskGroup" in str(e)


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
    confidence: int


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
    _cache: dict[tuple[str, frozenset[str] | None, frozenset[str] | None], "RunResult"]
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
        self._enable_cache = enable_cache
        self._vector_store = vector_store
        self._instructions = instructions
        self._retries = retries
        self._output_retries = output_retries

    def _ensure_agent(self) -> None:
        """Lazy-initialize MCP server and Agent to avoid requiring API keys at import/instantiation time."""
        if self.agent is not None and self.server is not None:
            return

        from .config import apply_api_key, config, provider_from_model

        model: Any = config.ai_model

        # Export the API key now (not at __init__) so keys set after construction still apply.
        apply_api_key(config.model_api, provider_from_model(config.ai_model) or config.model_provider)

        # Initialize MCP server and agent when first needed
        # MCPServerStdio is deprecated in pydantic-ai 1.102+ but the replacement
        # (MCPToolset + StdioTransport) requires fastmcp>=2.14 which conflicts with
        # mcp-clickhouse's fastmcp constraint. Revisit when mcp-clickhouse upgrades.
        # Launch via this interpreter so it works without the venv's scripts dir on PATH.
        self.server = MCPServerStdio(  # type: ignore[deprecated]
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
        """Enter persistent-server mode: MCP subprocess starts once and stays running."""
        self._ensure_agent()
        if self.agent is None:
            raise MCPConnectionError("Agent failed to initialize.")
        await self.agent.__aenter__()
        self._in_context = True
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Exit persistent-server mode and shut down the MCP subprocess."""
        if self.agent is not None:
            await self.agent.__aexit__(*args)
        self._in_context = False
        self.server = None
        self.agent = None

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

    def _get_clickhouse_params(self) -> dict[str, str]:
        return dict(
            host=self.env["CLICKHOUSE_HOST"],
            port=self.env["CLICKHOUSE_PORT"],
            user=self.env["CLICKHOUSE_USER"],
            password=self.env["CLICKHOUSE_PASSWORD"],
            secure=self.env["CLICKHOUSE_SECURE"],
        )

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
        # Cache lookup — only for stateless (no history) calls.
        # Capture now: _use_history_processor always returns a list (never None),
        # so we can't re-check message_history is None after calling it.
        is_stateless = message_history is None
        if self._enable_cache and is_stateless:
            cache_key = self._make_cache_key(query, allowed_tables, allowed_databases)
            if cache_key in self._cache:
                return _copy_result(self._cache[cache_key])

        try:
            self._ensure_agent()
            if self.agent is None:
                raise MCPConnectionError("Agent failed to initialize.")

            # Use a per-call list via contextvar so concurrent run() calls on the same
            # agent instance each track their own SQL without mixing.
            local_sql: list[str] = []
            local_sources: list[SearchResult] = []
            token = _sql_used_var.set(local_sql)
            sources_token = _sources_var.set(local_sources)
            try:
                message_history = await self._use_history_processor(message_history)
                deps = self._get_clickhouse_deps(allowed_tables=allowed_tables, allowed_databases=allowed_databases)
                agent = self.agent
                if self._in_context:
                    # MCP server is already running — call directly without restarting it.
                    result = await agent.run(query, deps=deps, message_history=message_history)
                else:
                    async with agent:
                        result = await agent.run(query, deps=deps, message_history=message_history)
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
                confidence=output.confidence,
                sql_used=list(local_sql),
                sources=list(local_sources),
            )
            if self._enable_cache and is_stateless:
                self._cache[self._make_cache_key(query, allowed_tables, allowed_databases)] = _copy_result(run_result)
            return run_result
        except (MCPConnectionError, AgentExecutionError, VectorStoreError):
            raise
        except Exception as e:
            logger.error("MCP agent execution failed: %s", e)
            if _is_connection_error(e):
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

        Prefer using ``async with ClickHouseAgent() as agent:`` before calling
        ``run_batch()`` to keep the MCP subprocess alive across all queries.

        By default raises the first exception encountered and discards partial results.
        With ``return_exceptions=True``, failed queries appear as exception objects in
        the returned list (in input order) and the other results are kept.
        """
        # Summarize shared history once, not once per query.
        if message_history:
            message_history = await self._use_history_processor(message_history)
        tasks = [
            asyncio.create_task(
                self.run(
                    query=q,
                    allowed_tables=allowed_tables,
                    allowed_databases=allowed_databases,
                    message_history=message_history,
                )
            )
            for q in queries
        ]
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
        # MCPServerStdio uses reference counting in __aenter__/__aexit__, so entering
        # agent.iter() while already inside `async with agent:` is safe — no double-start.
        try:
            self._ensure_agent()
            if self.agent is None:
                raise MCPConnectionError("Agent failed to initialize.")

            local_sql: list[str] = []
            local_sources: list[SearchResult] = []
            token = _sql_used_var.set(local_sql)
            sources_token = _sources_var.set(local_sources)
            try:
                message_history = await self._use_history_processor(message_history)
                deps = self._get_clickhouse_deps(allowed_tables=allowed_tables, allowed_databases=allowed_databases)
                agent = self.agent

                async with agent.iter(
                    query,
                    deps=deps,
                    message_history=message_history,
                ) as agent_run:
                    async for node in agent_run:
                        yield node
            finally:
                _sql_used_var.reset(token)
                _sources_var.reset(sources_token)
                self._sql_used = local_sql
                self._sources = local_sources

        except (MCPConnectionError, AgentExecutionError, VectorStoreError):
            raise
        except Exception as e:
            logger.error("MCP agent execution failed: %s", e)
            if _is_connection_error(e):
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

        result = await call_tool_func(tool_name, tool_args, None)

        return result

    async def list_tables_multi(
        self,
        call_tool_func: CallToolFunc,
        database: str,
        allowed_tables: list[str],
    ) -> list[dict[str, Any]]:
        # Build tasks: one call per allowed table/pattern
        tasks = [call_tool_func("list_tables", {"database": database, "like": pat}, None) for pat in allowed_tables]

        # Run all concurrently; keep going even if one pattern fails
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Merge + de-dupe by (db, name)
        seen: set[tuple[Any, Any]] = set()
        merged: list[dict[str, Any]] = []
        for batch in results:
            if isinstance(batch, BaseException):
                logger.warning("list_tables call failed for one pattern: %s", batch)
                continue
            batch = _parse_tool_result(batch)
            # mcp-clickhouse returns {"tables": [...], ...}; fall back to raw list for compat
            if isinstance(batch, dict):
                batch = batch.get("tables", [])
            if not isinstance(batch, list):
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
