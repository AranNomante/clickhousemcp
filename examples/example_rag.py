"""
RAG example: answer a question from documents and SQL together.

Prerequisites:
    docker compose up -d
    uv pip install -e ".[dev]"

Set GOOGLE_API_KEY, or set AI_MODEL, EMBEDDING_MODEL and the matching provider's key variable
(for example OPENAI_API_KEY with EMBEDDING_MODEL=openai:text-embedding-3-small).
"""

import asyncio
import os

from agent import ClickHouseAgent, Document, VectorStore, config

config.use_connection("local")
config.set_ai_model(os.environ.get("AI_MODEL", "google:gemini-3.1-flash-lite"))
config.set_embedding_model(os.environ.get("EMBEDDING_MODEL", "google:gemini-embedding-001"))

DOCUMENTS = [
    Document(
        id="returns-policy",
        text="Orders can be returned within 30 days. Sports items must be unused. Books can't be returned.",
        metadata={"kind": "policy"},
    ),
    Document(
        id="running-shoes-guide",
        text="Our running shoes fit half a size small. We recommend replacing them after 800 km.",
        metadata={"kind": "product"},
    ),
    Document(
        id="shipping-policy",
        text="Standard delivery takes three to five days. Orders over 100 dollars ship free.",
        metadata={"kind": "policy"},
    ),
]


async def main() -> None:
    store = VectorStore("documents", database="demo")
    print("Chunks stored:", await store.add_documents(DOCUMENTS))  # safe to re-run: same ids are replaced

    print("\nVector search:")
    for hit in await store.search("can I send my shoes back?", limit=2):
        print(f"  {hit.score:.2f}  {hit.doc_id}: {hit.text}")

    agent = ClickHouseAgent(vector_store=store)
    result = await agent.run(
        query="How many orders of running shoes do we have, and what is the return policy for them?",
        allowed_databases=["demo"],
    )
    print("\nAnalysis:", result.analysis)
    print("SQL used:", result.sql_used)
    print("Sources:", [s.doc_id for s in result.sources])
    store.close()


if __name__ == "__main__":
    asyncio.run(main())
