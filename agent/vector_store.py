"""Document storage and vector search in ClickHouse.

``VectorStore`` chunks documents, embeds them and stores them in a ClickHouse table, then
finds the chunks closest to a query. Pass one to ``ClickHouseAgent(vector_store=...)`` to let
the agent retrieve documents while it answers (RAG).

It talks to ClickHouse directly rather than through ``mcp-clickhouse``, whose queries are
read-only, so writes stay in application code and are never available to the model.
"""

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import clickhouse_connect
from pydantic_ai.embeddings import Embedder, EmbeddingModel, EmbeddingSettings

from agent.exceptions import VectorStoreError

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

    from agent.config import ClickHouseConfig

logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_COLUMNS = ["doc_id", "chunk_index", "text", "metadata", "embedding", "version"]
_ID_BATCH = 500  # ids per IN (...) list, to stay well under ClickHouse's max_query_size


@dataclass
class Document:
    """A text to store. Adding a document whose ``id`` already exists replaces it."""

    id: str
    text: str
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass
class SearchResult:
    """A stored chunk returned by a search. ``score`` is cosine similarity (higher is closer)."""

    doc_id: str
    chunk_index: int
    text: str
    score: float
    metadata: dict[str, str] = field(default_factory=dict)


def chunk_text(text: str, chunk_size: int = 1000, overlap: int = 200) -> list[str]:
    """Split ``text`` into chunks of at most ``chunk_size`` characters.

    Breaks at the last paragraph, line, sentence or word boundary in the second half of each
    chunk, if there is one. Consecutive chunks share up to ``overlap`` characters.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    # Chunks are at least half full, so this guarantees each one adds a quarter chunk of new text.
    if not 0 <= overlap <= chunk_size // 4:
        raise ValueError("overlap must be between 0 and a quarter of chunk_size")

    text = text.strip()
    chunks: list[str] = []
    start = 0
    while len(text) - start > chunk_size:
        end = start + chunk_size
        for separator in ("\n\n", "\n", ". ", " "):
            cut = text.rfind(separator, start + chunk_size // 2, end)
            if cut != -1:
                end = cut + len(separator)
                break
        chunks.append(text[start:end].strip())
        next_start = end - overlap
        if overlap:
            # Start the overlap on a word boundary where possible.
            space = text.find(" ", next_start, end)
            if space != -1:
                next_start = space + 1
        start = next_start
    chunks.append(text[start:].strip())
    return [c for c in chunks if c]


def _quote_identifier(name: str) -> str:
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"Invalid ClickHouse identifier: {name!r}")
    return f"`{name}`"


class VectorStore:
    """Documents and their embeddings in one ClickHouse table.

    The table is created by the first ``add_documents()`` call. It records the embedding model
    and vector size it was built with, and using it with a different model raises
    ``VectorStoreError``, because vectors from different models can't be compared.

    Args:
        table: Table that holds the chunks.
        database: Defaults to ``config.clickhouse_database``, then ``"default"``.
        embedding_model: A pydantic-ai embedding model or name such as
            ``"openai:text-embedding-3-small"``. Defaults to ``config.embedding_model``.
        dimensions: Vector size to request, for models that support choosing one.
        connection: Connection to use instead of the global ``config``, for example a user
            that may write while the agent's own user is read-only.
        chunk_size: Maximum characters per chunk.
        chunk_overlap: Characters shared by consecutive chunks.
        batch_size: Texts sent per embedding request.
        vector_index: Create the table with an approximate HNSW index (ClickHouse 25.8+).
            Without it searches are exact and scan every row, as filtered searches always do.
    """

    def __init__(
        self,
        table: str = "documents",
        *,
        database: str | None = None,
        embedding_model: str | EmbeddingModel | None = None,
        dimensions: int | None = None,
        connection: "ClickHouseConfig | None" = None,
        chunk_size: int = 1000,
        chunk_overlap: int = 200,
        batch_size: int = 64,
        vector_index: bool = False,
    ) -> None:
        from .config import config

        if batch_size <= 0:
            raise ValueError("batch_size must be positive")
        chunk_text("", chunk_size, chunk_overlap)  # validate now rather than on first add

        self.database = database or config.clickhouse_database or "default"
        self.table = table
        self._table_sql = f"{_quote_identifier(self.database)}.{_quote_identifier(table)}"
        self._embedding_model = embedding_model
        self._dimensions = dimensions
        self._connection = connection
        self._chunk_size = chunk_size
        self._chunk_overlap = chunk_overlap
        self._batch_size = batch_size
        self._vector_index = vector_index
        self._embedder: Embedder | None = None
        self._model_name = ""
        self._client: Client | None = None
        self._client_lock = threading.Lock()
        self._table_dimensions: int | None = None  # set once the table is known to match

    async def add_documents(self, documents: Sequence[Document]) -> int:
        """Chunk, embed and store ``documents``; return the number of chunks stored.

        Existing documents with the same ids are replaced once the new chunks are stored, so a
        failure never loses the old version. All embeddings of one call are held in memory:
        load large collections in several calls.
        """
        ids = [d.id for d in documents]
        if len(set(ids)) != len(ids):
            raise ValueError("Document ids must be unique within one add_documents() call")

        chunks = [
            (d, i, chunk)
            for d in documents
            for i, chunk in enumerate(chunk_text(d.text, self._chunk_size, self._chunk_overlap))
        ]
        empty = set(ids) - {d.id for d, _, _ in chunks}
        if empty:
            raise ValueError(f"Documents have no text: {sorted(empty)}")
        if not chunks:
            return 0

        vectors: list[list[float]] = []
        for start in range(0, len(chunks), self._batch_size):
            batch = [text for _, _, text in chunks[start : start + self._batch_size]]
            vectors.extend(await self._embed(batch, is_query=False))

        # Later calls get a higher version, so concurrent writers never delete each other's newest rows.
        version = time.time_ns()
        rows = [
            [d.id, i, text, d.metadata, vector, version] for (d, i, text), vector in zip(chunks, vectors, strict=True)
        ]
        await asyncio.to_thread(self._write, ids, rows, len(vectors[0]), version)
        return len(rows)

    async def search(
        self, query: str, limit: int = 5, metadata_filter: dict[str, str] | None = None
    ) -> list[SearchResult]:
        """Return the ``limit`` stored chunks most similar to ``query``, best first.

        ``metadata_filter`` keeps only chunks whose metadata has all the given key/value pairs.
        """
        if limit <= 0:
            raise ValueError("limit must be positive")
        vector = (await self._embed([query], is_query=True))[0]
        return await asyncio.to_thread(self._search, vector, limit, metadata_filter or {})

    async def delete_documents(self, ids: Sequence[str]) -> None:
        """Delete all chunks of the given documents. Unknown ids are ignored."""
        await asyncio.to_thread(self._delete, list(ids))

    def close(self) -> None:
        """Close the ClickHouse connection. The store reconnects if it is used again."""
        with self._client_lock:
            if self._client is not None:
                self._client.close()
                self._client = None

    # --- embeddings ---------------------------------------------------------------

    def _get_embedder(self) -> Embedder:
        """Build the embedder on first use, so API keys set after construction still apply."""
        if self._embedder is None:
            from .config import apply_api_key, config, provider_from_model

            model = self._embedding_model or config.embedding_model
            if isinstance(model, str):
                provider = provider_from_model(model)
                if provider is not None:
                    apply_api_key(config.model_api, provider)
                prefix, _, name = model.partition(":")
                if prefix == "google":  # chat models accept "google:", embedding models don't
                    model = f"google-gla:{name}"
                self._model_name = name
            else:
                self._model_name = model.model_name
            settings = EmbeddingSettings(dimensions=self._dimensions) if self._dimensions else None
            self._embedder = Embedder(model, settings=settings)
        return self._embedder

    async def _embed(self, texts: list[str], *, is_query: bool) -> list[list[float]]:
        try:
            embedder = self._get_embedder()
            result = await (embedder.embed_query(texts) if is_query else embedder.embed_documents(texts))
        except Exception as e:
            raise VectorStoreError(f"Embedding request failed: {e}") from e
        if len(result.embeddings) != len(texts):
            raise VectorStoreError(f"Expected {len(texts)} embeddings, the model returned {len(result.embeddings)}")
        return [list(v) for v in result.embeddings]

    # --- ClickHouse (blocking; called through asyncio.to_thread) ----------------------

    def _get_client(self) -> "Client":
        from .config import config

        with self._client_lock:
            if self._client is None:
                source = self._connection
                options: dict[str, Any] = {
                    "host": source.host if source else config.clickhouse_host,
                    "port": int(source.port if source else config.clickhouse_port),
                    "username": source.user if source else config.clickhouse_user,
                    "password": source.password if source else config.clickhouse_password,
                    "secure": (source.secure if source else config.clickhouse_secure).lower() == "true",
                    "verify": (config.clickhouse_verify or "true").lower() == "true",
                    "connect_timeout": config.clickhouse_connect_timeout,
                    "send_receive_timeout": config.clickhouse_send_receive_timeout,
                }
                if source is None and config.clickhouse_role:
                    options["settings"] = {"role": config.clickhouse_role}
                self._client = clickhouse_connect.get_client(
                    # ClickHouse rejects concurrent queries that share a session.
                    autogenerate_session_id=False,
                    **{k: v for k, v in options.items() if v is not None},
                )
            return self._client

    def _write(self, ids: list[str], rows: list[list[Any]], dimensions: int, version: int) -> None:
        try:
            client = self._get_client()
            self._create_table(client, dimensions)
            self._check_table(client, dimensions)
            client.insert(self.table, rows, column_names=_COLUMNS, database=self.database)
            for batch in _batched(ids):
                params = {"ids": batch, "version": version}
                condition = "doc_id IN %(ids)s AND version < %(version)s"
                # A DELETE is a mutation even when nothing matches, so skip it for new documents.
                if client.query(f"SELECT 1 FROM {self._table_sql} WHERE {condition} LIMIT 1", params).result_rows:
                    client.command(f"DELETE FROM {self._table_sql} WHERE {condition}", params)
        except VectorStoreError:
            raise
        except Exception as e:
            raise VectorStoreError(f"Storing documents in {self._table_sql} failed: {e}") from e

    def _delete(self, ids: list[str]) -> None:
        try:
            for batch in _batched(ids):
                self._get_client().command(f"DELETE FROM {self._table_sql} WHERE doc_id IN %(ids)s", {"ids": batch})
        except Exception as e:
            raise VectorStoreError(f"Deleting documents from {self._table_sql} failed: {e}") from e

    def _search(self, vector: list[float], limit: int, metadata_filter: dict[str, str]) -> list[SearchResult]:
        params: dict[str, Any] = {"vector": vector, "limit": limit}
        conditions = []
        for n, (key, value) in enumerate(metadata_filter.items()):
            params[f"key{n}"], params[f"value{n}"] = key, value
            conditions.append(f"(mapContains(metadata, %(key{n})s) AND metadata[%(key{n})s] = %(value{n})s)")
        where = f"WHERE {' AND '.join(conditions)} " if conditions else ""
        # ClickHouse can apply a filter after the HNSW lookup has already picked the nearest rows,
        # which drops matches. The index only serves "ORDER BY distance", so filtered searches
        # sort by similarity instead, which makes them exact.
        order = "1 - distance DESC" if conditions else "distance ASC"
        try:
            client = self._get_client()
            self._check_table(client, len(vector))
            rows = client.query(
                "SELECT doc_id, chunk_index, text, metadata, cosineDistance(embedding, %(vector)s) AS distance "
                f"FROM {self._table_sql} {where}ORDER BY {order} LIMIT %(limit)s",
                params,
            ).result_rows
        except VectorStoreError:
            raise
        except Exception as e:
            raise VectorStoreError(f"Searching {self._table_sql} failed: {e}") from e
        return [
            SearchResult(doc_id=doc_id, chunk_index=index, text=text, score=1 - distance, metadata=dict(metadata))
            for doc_id, index, text, metadata, distance in rows
        ]

    def _create_table(self, client: "Client", dimensions: int) -> None:
        if self._table_dimensions is not None:
            return
        index = ""
        if self._vector_index:
            index = f", INDEX embedding_hnsw embedding TYPE vector_similarity('hnsw', 'cosineDistance', {dimensions})"
        client.command(
            f"CREATE TABLE IF NOT EXISTS {self._table_sql} ("
            "doc_id String, chunk_index UInt32, text String, metadata Map(String, String), "
            f"embedding Array(Float32), version UInt64{index}) "
            "ENGINE = MergeTree ORDER BY (doc_id, chunk_index) COMMENT %(comment)s",
            {"comment": json.dumps({"embedding_model": self._model_name, "dimensions": dimensions})},
        )

    def _check_table(self, client: "Client", dimensions: int) -> None:
        """Raise unless the table was built by a VectorStore with this embedding model and vector size."""
        if self._table_dimensions is None:
            rows = client.query(
                "SELECT comment FROM system.tables WHERE database = %(database)s AND name = %(table)s",
                {"database": self.database, "table": self.table},
            ).result_rows
            if not rows:
                raise VectorStoreError(f"Table {self._table_sql} does not exist. Call add_documents() first.")
            try:
                built_with = json.loads(rows[0][0])
                model, table_dimensions = built_with["embedding_model"], int(built_with["dimensions"])
            except (ValueError, KeyError, TypeError) as e:
                raise VectorStoreError(f"Table {self._table_sql} was not created by VectorStore.") from e
            if model != self._model_name:
                raise VectorStoreError(
                    f"Table {self._table_sql} holds embeddings from {model!r}, not {self._model_name!r}. "
                    "Use that model, or re-embed the documents into a new table."
                )
            self._table_dimensions = table_dimensions
        if dimensions != self._table_dimensions:
            raise VectorStoreError(
                f"Table {self._table_sql} holds {self._table_dimensions}-dimensional embeddings, got {dimensions}."
            )


def _batched(ids: list[str]) -> list[list[str]]:
    return [ids[i : i + _ID_BATCH] for i in range(0, len(ids), _ID_BATCH)]
