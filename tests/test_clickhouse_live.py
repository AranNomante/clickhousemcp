"""Live tests against a real ClickHouse server (no LLM; tool calls are scripted).

Skipped unless CLICKHOUSE_LIVE_TESTS=1. In CI a ClickHouse service container is seeded
with docker/init.sql plus a ``secret.salaries`` table (tests/fixtures/seed_live.py).

Run locally:
    docker compose up -d
    CLICKHOUSE_LIVE_TESTS=1 python tests/fixtures/seed_live.py
    CLICKHOUSE_LIVE_TESTS=1 pytest tests/test_clickhouse_live.py -v
"""

import asyncio
import os
from collections.abc import Iterator
from typing import Any

import pytest
from fake_embeddings import WordEmbeddingModel
from scripted_model import as_obj, run_scripted

from agent import Document, VectorStore, VectorStoreError

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("CLICKHOUSE_LIVE_TESTS") != "1", reason="set CLICKHOUSE_LIVE_TESTS=1"),
]


@pytest.fixture(autouse=True)
def live_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config import config

    monkeypatch.setattr(config, "ai_model", "test")
    monkeypatch.setattr(config, "clickhouse_host", os.getenv("CLICKHOUSE_HOST", "localhost"))
    monkeypatch.setattr(config, "clickhouse_port", os.getenv("CLICKHOUSE_PORT", "8123"))
    monkeypatch.setattr(config, "clickhouse_user", os.getenv("CLICKHOUSE_USER", "default"))
    monkeypatch.setattr(config, "clickhouse_password", os.getenv("CLICKHOUSE_PASSWORD", ""))
    monkeypatch.setattr(config, "clickhouse_secure", "false")


async def test_list_databases_filtered_on_real_server() -> None:
    seen, _ = await run_scripted([("list_databases", {})], allowed_databases=["demo"])

    assert as_obj(seen["list_databases"]) == ["demo"]


async def test_list_databases_unrestricted_includes_secret() -> None:
    seen, _ = await run_scripted([("list_databases", {})])

    databases = as_obj(seen["list_databases"])
    assert "demo" in databases and "secret" in databases


async def test_allowed_tables_on_real_server() -> None:
    seen, _ = await run_scripted(
        [("list_tables", {"database": "demo"})],
        allowed_databases=["demo"],
        allowed_tables=["orders"],
    )

    assert [t["name"] for t in as_obj(seen["list_tables"])] == ["orders"]


async def test_run_query_returns_seeded_data() -> None:
    seen, result = await run_scripted([("run_query", {"query": "SELECT count() AS n FROM demo.orders"})])

    assert as_obj(seen["run_query"])["rows"] == [[25]]
    assert result.sql_used == ["SELECT count() AS n FROM demo.orders"]


async def test_run_query_is_read_only() -> None:
    await run_scripted([("run_query", {"query": "INSERT INTO demo.products VALUES (99, 'x', 'y', 1, 1)"})])

    count_seen, _ = await run_scripted([("run_query", {"query": "SELECT count() FROM demo.products WHERE id = 99"})])
    assert as_obj(count_seen["run_query"])["rows"] == [[0]]


async def test_run_query_not_restricted_by_allow_lists_known_limitation() -> None:
    """Allow-lists scope discovery only. Restricting reads needs ClickHouse GRANTs/roles."""
    seen, _ = await run_scripted(
        [("run_query", {"query": "SELECT count() FROM secret.salaries"})],
        allowed_databases=["demo"],
    )

    assert as_obj(seen["run_query"])["rows"] == [[2]]


# --- role= and query_timeout= (passed through to mcp-clickhouse) ----------------------

LIMITED_USER, LIMITED_PASSWORD = "agent_limited", "agent-limited-test"  # created by seed_live.py


@pytest.fixture
def limited_user(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.config import config

    monkeypatch.setattr(config, "clickhouse_user", LIMITED_USER)
    monkeypatch.setattr(config, "clickhouse_password", LIMITED_PASSWORD)


def _set(monkeypatch: pytest.MonkeyPatch, **options: object) -> None:
    from agent.config import config

    for name, value in options.items():
        monkeypatch.setattr(config, f"clickhouse_{name}", value)


@pytest.mark.usefixtures("limited_user")
async def test_role_blocks_reads_outside_its_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, role="demo_reader")

    seen, result = await run_scripted([("run_query", {"query": "SELECT count() FROM secret.salaries"})])

    error = str(seen["run_query"])
    assert "ACCESS_DENIED" in error or "Not enough privileges" in error
    assert result.sql_used == ["SELECT count() FROM secret.salaries"]


@pytest.mark.usefixtures("limited_user")
async def test_role_allows_reads_inside_its_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, role="demo_reader")
    seen, _ = await run_scripted([("run_query", {"query": "SELECT count() FROM demo.orders"})])
    assert as_obj(seen["run_query"])["rows"] == [[25]]

    # Same user, other role: now the secret table is readable. Shows the role is what decides.
    _set(monkeypatch, role="secret_reader")
    seen, _ = await run_scripted([("run_query", {"query": "SELECT count() FROM secret.salaries"})])
    assert as_obj(seen["run_query"])["rows"] == [[2]]


async def test_query_timeout_is_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    _set(monkeypatch, query_timeout=1)

    seen, _ = await run_scripted([("run_query", {"query": "SELECT sleep(3)"})])

    assert "timed out" in str(seen["run_query"]).lower()


# --- VectorStore and RAG -----------------------------------------------------------------

DOCS = [
    Document("returns", "Customers may return shoes within 30 days for a refund.", {"kind": "policy", "lang": "en"}),
    Document("shipping", "Parcels ship by courier and arrive in three days.", {"kind": "policy", "lang": "de"}),
    Document("keyboard", "The keyboard has hot-swappable switches.", {"kind": "manual"}),
]


@pytest.fixture(params=[False, True], ids=["exact", "hnsw"])
def store(request: pytest.FixtureRequest) -> Iterator[VectorStore]:
    store = VectorStore(
        "rag_test", database="demo", embedding_model=WordEmbeddingModel(), batch_size=2, vector_index=request.param
    )
    store._get_client().command("DROP TABLE IF EXISTS demo.rag_test")
    yield store
    store._get_client().command("DROP TABLE IF EXISTS demo.rag_test")
    store.close()


def _count(store: VectorStore, where: str = "1") -> int:
    return int(store._get_client().query(f"SELECT count() FROM demo.rag_test WHERE {where}").result_rows[0][0])


async def test_vector_search_ranks_by_similarity(store: VectorStore) -> None:
    assert await store.add_documents(DOCS) == 3

    results = await store.search("return shoes for a refund", limit=2)

    assert results[0].doc_id == "returns" and results[0].text == DOCS[0].text
    assert results[0].metadata == DOCS[0].metadata
    assert 1 >= results[0].score > results[1].score
    assert store._embedding_model.batches == [("document", 2), ("document", 1), ("query", 1)]  # type: ignore[union-attr]


async def test_vector_search_metadata_filter(store: VectorStore) -> None:
    await store.add_documents(DOCS)

    async def ids(**metadata: str) -> set[str]:
        return {r.doc_id for r in await store.search("return shoes", metadata_filter=metadata)}

    assert await ids(kind="policy") == {"returns", "shipping"}
    assert await ids(kind="policy", lang="de") == {"shipping"}
    assert await ids(lang="") == set()  # a missing key is not an empty value


async def test_metadata_filter_finds_matches_that_are_not_nearest(store: VectorStore) -> None:
    """An HNSW lookup picks the nearest rows before filtering, which would drop this match."""
    near = [Document(f"near{i}", "return shoes", {"kind": "near"}) for i in range(200)]
    await store.add_documents([*near, Document("far", "keyboard switches", {"kind": "far"})])

    results = await store.search("return shoes", limit=1, metadata_filter={"kind": "far"})
    assert [r.doc_id for r in results] == ["far"]


async def test_adding_an_existing_document_replaces_all_its_chunks(store: VectorStore) -> None:
    await store.add_documents([Document("returns", "old refund text. " * 200), DOCS[1]])
    assert _count(store, "doc_id = 'returns'") > 1

    await store.add_documents([DOCS[0]])

    assert _count(store, "doc_id = 'returns'") == 1 and _count(store) == 2
    assert [r.doc_id for r in await store.search("old refund text", limit=5)].count("returns") == 1


async def test_delete_documents(store: VectorStore) -> None:
    await store.add_documents(DOCS)
    await store.delete_documents(["returns", "unknown"])

    assert {r.doc_id for r in await store.search("return shoes")} == {"shipping", "keyboard"}


async def test_special_characters_round_trip(store: VectorStore) -> None:
    text = "it's 100% `odd` \\ %(ids)s {x:String}\n') OR 1=1 -- ünï 🎉"
    await store.add_documents([Document(text, text, {text: text}), DOCS[0]])

    results = await store.search(text, metadata_filter={text: text})
    assert [(r.doc_id, r.text, r.metadata) for r in results] == [(text, text, {text: text})]

    await store.add_documents([Document(text, "replaced")])
    await store.delete_documents([text])
    assert {r.doc_id for r in await store.search("x")} == {"returns"}


async def test_concurrent_searches_and_writes(store: VectorStore) -> None:
    await store.add_documents(DOCS)
    results = await asyncio.gather(*(store.search(d.text, limit=1) for d in DOCS * 5))
    assert [r[0].doc_id for r in results] == [d.id for d in DOCS * 5]

    await asyncio.gather(*(store.add_documents([Document("returns", f"revision {i}")]) for i in range(5)))
    assert _count(store, "doc_id = 'returns'") >= 1  # never lost
    await store.add_documents([DOCS[0]])
    assert _count(store, "doc_id = 'returns'") == 1


async def test_store_rejects_mismatched_or_foreign_tables(store: VectorStore) -> None:
    with pytest.raises(VectorStoreError, match="does not exist"):
        await store.search("x")
    await store.add_documents(DOCS)

    def other(table: str = "rag_test", **model: Any) -> VectorStore:
        return VectorStore(table, database="demo", embedding_model=WordEmbeddingModel(**model))

    with pytest.raises(VectorStoreError, match="'words', not 'other'"):
        await other(model_name="other").search("x")
    with pytest.raises(VectorStoreError, match="256-dimensional embeddings, got 8"):
        await other(dimensions=8).add_documents([DOCS[0]])
    with pytest.raises(VectorStoreError, match="not created by VectorStore"):
        await other("orders").add_documents([DOCS[0]])
    assert _count(store) == 3


async def test_vector_index_is_used(store: VectorStore) -> None:
    await store.add_documents(DOCS)
    vector = [1.0] * 256
    sql = f"EXPLAIN indexes = 1 SELECT doc_id FROM demo.rag_test ORDER BY cosineDistance(embedding, {vector}) LIMIT 1"
    plan = "\n".join(row[0] for row in store._get_client().query(sql).result_rows)

    assert ("embedding_hnsw" in plan) is store._vector_index


async def test_agent_answers_from_documents_and_sql(store: VectorStore) -> None:
    await store.add_documents(DOCS)

    seen, result = await run_scripted(
        [
            ("search_documents", {"query": "return shoes refund", "limit": 1}),
            ("run_query", {"query": "SELECT count() FROM demo.orders WHERE product_id = 4"}),
        ],
        vector_store=store,
    )

    assert [s.doc_id for s in result.sources] == ["returns"]
    assert as_obj(seen["run_query"])["rows"] == [[3]]
