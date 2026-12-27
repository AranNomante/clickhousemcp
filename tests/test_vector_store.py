"""VectorStore and RAG tests that need no ClickHouse server; see test_clickhouse_live.py for the SQL."""

from collections.abc import Iterator
from typing import Any

import pytest
from fake_embeddings import WordEmbeddingModel
from pydantic_ai.embeddings.google import GoogleEmbeddingModel
from scripted_model import scripted_model
from test_contract import real_server  # noqa: F401 (fixture)

from agent import ClickHouseAgent, Document, SearchResult, VectorStore, VectorStoreError, chunk_text
from agent.config import ModelAPIConfig, config

# --- chunking -------------------------------------------------------------------------


def test_short_text_is_one_chunk() -> None:
    assert chunk_text("  hello world ") == ["hello world"]
    assert chunk_text("   ") == []


def test_chunks_respect_size_and_lose_no_words() -> None:
    words = [f"word{i}" for i in range(500)]
    chunks = chunk_text(" ".join(words), chunk_size=200, overlap=50)

    assert all(len(c) <= 200 for c in chunks)
    assert list(dict.fromkeys(w for c in chunks for w in c.split())) == words
    # Consecutive chunks overlap.
    assert all(set(a.split()) & set(b.split()) for a, b in zip(chunks, chunks[1:], strict=False))


def test_chunks_prefer_paragraph_boundaries() -> None:
    first, second = "a " * 40, "b " * 40
    assert chunk_text(f"{first}\n\n{second}", chunk_size=100, overlap=0) == [first.strip(), second.strip()]


@pytest.mark.parametrize("overlap", [0, 25])
def test_text_without_boundaries_is_still_split(overlap: int) -> None:
    chunks = chunk_text("x" * 1000, chunk_size=100, overlap=overlap)
    assert all(len(c) <= 100 for c in chunks)
    assert len(chunks) == (10 if overlap == 0 else 13)


@pytest.mark.parametrize(("size", "overlap"), [(0, 0), (100, 26), (100, -1)])
def test_invalid_chunk_settings_are_rejected(size: int, overlap: int) -> None:
    with pytest.raises(ValueError):
        chunk_text("text", size, overlap)


# --- VectorStore input checks and embedding model ----------------------------------------


@pytest.mark.parametrize("name", ["docs; DROP TABLE x", "a`b", "", "a.b"])
def test_unsafe_table_names_are_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="identifier"):
        VectorStore(name)


async def test_add_documents_rejects_duplicate_ids_and_empty_text() -> None:
    store = VectorStore(embedding_model=WordEmbeddingModel())
    with pytest.raises(ValueError, match="unique"):
        await store.add_documents([Document("a", "x"), Document("a", "y")])
    with pytest.raises(ValueError, match="no text"):
        await store.add_documents([Document("a", "  ")])


def test_google_model_name_and_configured_key_are_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "model_api", ModelAPIConfig())
    monkeypatch.setattr(config, "embedding_model", "google:gemini-embedding-001")
    monkeypatch.setenv("GOOGLE_API_KEY", "stale")
    store = VectorStore()
    config.model_api.set_api_key("google", "configured")  # after construction

    embedder = store._get_embedder()

    import os

    assert os.environ["GOOGLE_API_KEY"] == "configured"
    assert isinstance(embedder._get_model(), GoogleEmbeddingModel)
    assert store._model_name == "gemini-embedding-001"


# --- agent wiring ------------------------------------------------------------------------


class _StubStore(VectorStore):
    """Returns fixed results (or raises) instead of querying ClickHouse."""

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__(embedding_model=WordEmbeddingModel())
        self.error = error
        self.limits: list[int] = []

    async def search(
        self, query: str, limit: int = 5, metadata_filter: dict[str, str] | None = None
    ) -> list[SearchResult]:
        self.limits.append(limit)
        if self.error:
            raise self.error
        return [SearchResult("returns-policy", 0, "Returns are accepted for 30 days.", 0.9)]


async def _run(store: VectorStore | None, calls: list[Any], **kwargs: Any) -> tuple[dict[str, Any], Any]:
    seen: dict[str, Any] = {}
    agent = ClickHouseAgent(vector_store=store, enable_cache=True)
    agent._ensure_agent()
    assert agent.agent is not None
    with agent.agent.override(model=scripted_model(calls, seen)):
        result = await agent.run(query="q", **kwargs)
        if kwargs == {}:
            assert (await agent.run(query="q")).sources == result.sources  # cached copy keeps sources
    return seen, result


@pytest.fixture(autouse=True)
def _agent_server(real_server: None) -> Iterator[None]:  # noqa: F811
    yield


async def test_agent_combines_document_search_and_sql() -> None:
    store = _StubStore()
    seen, result = await _run(
        store,
        [
            ("search_documents", {"query": "return window"}),
            ("search_documents", {"query": "returns", "limit": 1000}),
            ("run_query", {"query": "SELECT 1"}),
        ],
    )

    assert seen["search_documents"][0].text == "Returns are accepted for 30 days."
    assert [s.doc_id for s in result.sources] == ["returns-policy"]  # repeated hit listed once
    assert result.sql_used == ["SELECT 1"]
    assert store.limits == [5, 20]


async def test_empty_allowed_tables_blocks_document_search() -> None:
    store = _StubStore()
    seen, result = await _run(store, [("search_documents", {"query": "x"})], allowed_tables=[])

    assert seen["search_documents"] == [] and result.sources == [] and store.limits == []


async def test_store_errors_reach_the_caller() -> None:
    with pytest.raises(VectorStoreError, match="does not exist"):
        await _run(_StubStore(VectorStoreError("Table does not exist")), [("search_documents", {"query": "x"})])


async def test_tool_and_instructions_only_present_with_a_store() -> None:
    from pydantic_ai.models.test import TestModel

    for store in (None, _StubStore()):
        model = TestModel(call_tools=[], custom_output_args={"analysis": "a", "confidence": 1})
        agent = ClickHouseAgent(vector_store=store, instructions="Custom.")
        agent._ensure_agent()
        assert agent.agent is not None
        with agent.agent.override(model=model):
            result = await agent.run(query="q")
        params = model.last_model_request_parameters
        assert params is not None
        has_store = store is not None
        assert ("search_documents" in [t.name for t in params.function_tools]) is has_store
        instructions = str(result.messages[0].instructions)
        assert instructions.startswith("Custom.") and ("search_documents" in instructions) is has_store
