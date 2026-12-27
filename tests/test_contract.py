"""Contract tests: ClickHouseAgent against the real mcp-clickhouse server.

The MCP server runs as a real stdio subprocess (tests/fixtures/fake_clickhouse_server.py);
only its ClickHouse network client is faked. The LLM is replaced by a scripted
``FunctionModel`` that issues exact tool calls, so these tests are deterministic and
need no API key.
"""

import asyncio
import gc
import json
import sys
from contextlib import aclosing
from pathlib import Path
from typing import Any

import anyio
import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage
from scripted_model import as_obj as _as_obj
from scripted_model import run_scripted as _run
from scripted_model import scripted_model

import agent.clickhouse_agent as clickhouse_agent
from agent.clickhouse_agent import ClickHouseAgent
from agent.exceptions import MCPConnectionError

FAKE_SERVER = Path(__file__).parent / "fixtures" / "fake_clickhouse_server.py"


class _FakeBackedServer(clickhouse_agent._MCPServer):
    """Same constructor shape as _MCPServer, but launches the fake-backed real server."""

    def __init__(self, command: str, args: list[str], **kwargs: Any) -> None:
        super().__init__(sys.executable, args=[str(FAKE_SERVER)], **kwargs)


@pytest.fixture
def real_server(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config import config

    monkeypatch.setattr(clickhouse_agent, "_MCPServer", _FakeBackedServer)
    monkeypatch.setattr(config, "ai_model", "test")


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_server_returns_json_strings() -> None:
    """Pins the wire format that hid the original bug: tool results arrive as JSON strings."""
    seen, _ = await _run([("list_databases", {})])

    assert isinstance(seen["list_databases"], str)
    assert json.loads(seen["list_databases"]) == ["default", "demo", "secret"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_allowed_databases_filters_list_databases() -> None:
    seen, _ = await _run([("list_databases", {})], allowed_databases=["demo"])

    assert _as_obj(seen["list_databases"]) == ["demo"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_allowed_databases_blocks_list_tables_on_other_database() -> None:
    seen, _ = await _run([("list_tables", {"database": "secret"})], allowed_databases=["demo"])

    assert _as_obj(seen["list_tables"]) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_allowed_tables_returns_matching_tables() -> None:
    seen, _ = await _run(
        [("list_tables", {"database": "demo"})],
        allowed_databases=["demo"],
        allowed_tables=["orders"],
    )

    tables = _as_obj(seen["list_tables"])
    assert [t["name"] for t in tables] == ["orders"]
    assert tables[0]["columns"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_allowed_tables_supports_like_patterns() -> None:
    seen, _ = await _run(
        [("list_tables", {"database": "demo"})],
        allowed_tables=["ord%", "prod%"],
    )

    tables = _as_obj(seen["list_tables"])
    assert sorted(t["name"] for t in tables) == ["orders", "products"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_run_query_is_not_restricted_by_allow_lists() -> None:
    """Documents a known limitation: allow-lists scope discovery, they do not filter SQL.

    Restricting what queries can read requires a ClickHouse user/role with limited GRANTs.
    If this test starts failing because queries ARE blocked, update the README accordingly.
    """
    sql = "SELECT * FROM secret.salaries"
    seen, result = await _run([("run_query", {"query": sql})], allowed_databases=["demo"])

    assert "EXECUTED" in str(seen["run_query"])
    assert result.sql_used == [sql]


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_broad_allowed_tables_pattern_lists_every_table_by_name() -> None:
    # Regression: only the first page (50 tables) of each pattern was returned. Full details for
    # all of them would overflow the model's context, so broad patterns return names only.
    seen, _ = await _run([("list_tables", {"database": "default"})], allowed_tables=["event%"])

    expected = [{"database": "default", "name": f"event_{i:04d}"} for i in range(1060)]
    assert _as_obj(seen["list_tables"]) == expected


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_allowed_tables_reports_an_outage_but_keeps_partial_results() -> None:
    # Regression: when every pattern failed, the model was told there were no tables.
    seen, _ = await _run([("list_tables", {"database": "demo"})], allowed_tables=["unreachable"])
    assert "ClickHouse is down" in str(seen["list_tables"])

    seen, _ = await _run([("list_tables", {"database": "demo"})], allowed_tables=["unreachable", "orders"])
    assert [t["name"] for t in _as_obj(seen["list_tables"])] == ["orders"]


# --- server lifecycle -------------------------------------------------------------


def _agent_with_model(model: FunctionModel, **kwargs: Any) -> ClickHouseAgent:
    agent = ClickHouseAgent(**kwargs)
    _use_model(agent, model)
    return agent


def _use_model(agent: ClickHouseAgent, model: FunctionModel) -> None:
    agent._ensure_agent()
    assert agent.agent is not None
    agent.agent.model = model


def _echo_model(prompts: list[str]) -> FunctionModel:
    """Runs the user prompt as SQL, then answers. Records each prompt it is asked."""

    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        last = messages[-1].parts[-1]
        if isinstance(last, UserPromptPart):
            prompts.append(str(last.content))
            return ModelResponse(parts=[ToolCallPart("run_query", {"query": str(last.content)})])
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"analysis": "done", "confidence": 5})])

    return FunctionModel(model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
@pytest.mark.parametrize("stream", [True, False])
async def test_dead_persistent_server_is_replaced_after_one_error(stream: bool) -> None:
    agent = _agent_with_model(_echo_model([]))
    dead = agent.server
    assert dead is not None
    async with agent:
        await agent.run(query="SELECT 'CRASH_SERVER'")
        with pytest.raises(MCPConnectionError):
            if stream:
                async for _ in agent.run_stream(query="SELECT 1"):
                    pass
            else:
                await agent.run(query="SELECT 1")
        assert not dead.is_running

        _use_model(agent, _echo_model([]))
        result = await agent.run(query="SELECT 1")
        assert "EXECUTED" in str(result.messages)

    _use_model(agent, _echo_model([]))
    async with agent:  # entering again gives a persistent server
        await agent.run(query="SELECT 1")
        assert agent.server is not None and agent.server.is_running


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_dead_server_is_replaced_while_other_runs_overlap() -> None:
    # Regression: the dead server was reused until no run was in flight, so steady traffic never recovered.
    waiting, release = asyncio.Event(), asyncio.Event()

    async def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        last = messages[-1].parts[-1]
        if not isinstance(last, UserPromptPart):
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"analysis": "done", "confidence": 5})])
        if last.content == "SELECT 'late'":
            waiting.set()
            await release.wait()
        return ModelResponse(parts=[ToolCallPart("run_query", {"query": str(last.content)})])

    agent = _agent_with_model(FunctionModel(model))
    late = asyncio.create_task(agent.run(query="SELECT 'late'"))
    await waiting.wait()
    await agent.run(query="SELECT 'CRASH_SERVER'")
    with pytest.raises(MCPConnectionError):
        await agent.run(query="SELECT 1")

    _use_model(agent, FunctionModel(model))
    replacement = agent.agent
    assert "EXECUTED" in str((await agent.run(query="SELECT 1")).messages)

    release.set()  # the old run now fails, which must not discard the replacement
    with pytest.raises(MCPConnectionError):
        await late
    assert agent.agent is replacement


@pytest.mark.asyncio
async def test_failed_start_is_a_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config import config

    class _BrokenServer(clickhouse_agent._MCPServer):
        def __init__(self, command: str, args: list[str], **kwargs: Any) -> None:
            super().__init__(sys.executable, args=["-c", "raise SystemExit(1)"], **kwargs)

    monkeypatch.setattr(clickhouse_agent, "_MCPServer", _BrokenServer)
    monkeypatch.setattr(config, "ai_model", "test")

    with pytest.raises(MCPConnectionError):
        async with ClickHouseAgent():
            pass


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_cache_expires_and_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    prompts: list[str] = []
    monkeypatch.setattr(clickhouse_agent, "_CACHE_MAX_ENTRIES", 2)
    async with _agent_with_model(_echo_model(prompts), enable_cache=True) as agent:
        for query in ("SELECT 1", "SELECT 2", "SELECT 2", "SELECT 3"):
            await agent.run(query=query)
        assert prompts == ["SELECT 1", "SELECT 2", "SELECT 3"]
        assert [key[0] for key in agent._cache] == ["SELECT 2", "SELECT 3"]

        agent._cache = {key: (0.0, result) for key, (_, result) in agent._cache.items()}  # expire everything
        await agent.run(query="SELECT 3")
        assert prompts[-2:] == ["SELECT 3", "SELECT 3"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_answers_after_a_failed_query_are_not_cached() -> None:
    prompts: list[str] = []
    async with _agent_with_model(_echo_model(prompts), enable_cache=True) as agent:
        for _ in range(2):
            await agent.run(query="SELECT 'BROKEN_QUERY'")
    assert len(prompts) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_run_batch_tries_a_failing_summarizer_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config import summarize_config

    attempts = 0

    def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("summarizer unavailable")

    monkeypatch.setattr(summarize_config, "ai_model", FunctionModel(fail))
    monkeypatch.setattr(summarize_config, "model_provider", "local")
    monkeypatch.setattr(summarize_config, "token_limit", 10)
    history: list[ModelMessage] = [
        ModelRequest(parts=[UserPromptPart("hi")]),
        ModelResponse(parts=[TextPart("hello")], usage=RequestUsage(input_tokens=100)),
    ]
    async with _agent_with_model(_echo_model([])) as agent:
        results = await agent.run_batch(["SELECT 1", "SELECT 2", "SELECT 3"], message_history=history)

    assert attempts == 1
    assert all(r.messages[:2] == history for r in results)


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
@pytest.mark.parametrize("mode", ["run", "run_stream", "persistent"])
async def test_cancelled_run_stops_the_server(mode: str) -> None:
    # Regression: cancelling mid-request, as web servers do when a client disconnects, also
    # cancelled the MCP server's shutdown and left it running.
    model_called = asyncio.Event()

    async def slow(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        model_called.set()
        await asyncio.sleep(60)
        raise AssertionError("not reached")

    agent = _agent_with_model(FunctionModel(slow))
    server = agent.server
    assert server is not None

    async def use_agent() -> None:
        if mode == "run_stream":
            async for _ in agent.run_stream(query="q"):
                pass
        elif mode == "persistent":
            async with agent:
                await agent.run(query="q")
        else:
            await agent.run(query="q")

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(use_agent)
        await model_called.wait()
        tasks.cancel_scope.cancel()

    await _wait_until_stopped(server)


async def _wait_until_stopped(server: Any) -> None:
    for _ in range(100):
        if not server.is_running:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("MCP server is still running")


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
@pytest.mark.parametrize(("answered", "expected"), [(0, 1), (7, 7), (95, 10)])
async def test_confidence_outside_the_scale_keeps_the_answer(answered: int, expected: int) -> None:
    def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        output = {"analysis": "done", "confidence": answered}
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, output)])

    result = await _agent_with_model(FunctionModel(model)).run(query="q")

    assert (result.analysis, result.confidence) == ("done", expected)


# --- run_stream() -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_run_stream_yields_nodes_and_records_sql() -> None:
    agent = _agent_with_model(scripted_model([("run_query", {"query": "SELECT 1"})], {}))
    server = agent.server
    assert server is not None

    nodes = [type(node).__name__ async for node in agent.run_stream(query="q")]

    assert nodes[0] == "UserPromptNode" and nodes[-1] == "End"
    assert agent.last_sql_used == ["SELECT 1"]
    assert not server.is_running


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
async def test_run_stream_raises_the_runs_error() -> None:
    def fail(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        raise ValueError("model failed")

    with pytest.raises(clickhouse_agent.AgentExecutionError) as excinfo:
        async for _ in _agent_with_model(FunctionModel(fail)).run_stream(query="q"):
            pass
    assert isinstance(excinfo.value.__cause__, ValueError)


@pytest.mark.asyncio
@pytest.mark.usefixtures("real_server")
@pytest.mark.parametrize("explicit_close", [True, False])
@pytest.mark.parametrize("stop_after", [1, 2, 3])
async def test_run_stream_stopped_early_shuts_down_cleanly(stop_after: int, explicit_close: bool) -> None:
    # Regression: the MCP server kept running, and the caller got GeneratorExit or was cancelled.
    loop_errors: list[Any] = []
    asyncio.get_running_loop().set_exception_handler(lambda _, context: loop_errors.append(context))
    agent = _agent_with_model(scripted_model([("run_query", {"query": "SELECT 1"})], {}))
    server = agent.server
    assert server is not None

    async def read(stream: Any) -> None:
        for _ in range(stop_after):
            await anext(stream)

    stream = agent.run_stream(query="q")
    if explicit_close:
        async with aclosing(stream):
            await read(stream)
        assert not server.is_running  # already stopped, without waiting
    else:
        await read(stream)
    del stream
    gc.collect()

    await _wait_until_stopped(server)
    assert loop_errors == []
