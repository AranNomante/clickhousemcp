"""
ClickHouse MCP Agent Package

Provides a PydanticAI agent for querying ClickHouse databases via MCP server.
"""

from .clickhouse_agent import ClickHouseAgent, ClickHouseDependencies, ClickHouseOutput, RunResult
from .config import ClickHouseConfig, ClickHouseConnections, EnvConfig, config, summarize_config
from .default_instruction import DefaultInstructions
from .exceptions import (
    AgentExecutionError,
    ClickHouseMCPError,
    HistoryProcessorError,
    MCPConnectionError,
    VectorStoreError,
)
from .history_processor import history_processor, summarize_old_messages
from .vector_store import Document, SearchResult, VectorStore, chunk_text

__all__ = [
    "ClickHouseAgent",
    "ClickHouseDependencies",
    "ClickHouseOutput",
    "RunResult",
    "ClickHouseConfig",
    "ClickHouseConnections",
    "EnvConfig",
    "config",
    "summarize_config",
    "summarize_old_messages",
    "history_processor",
    "DefaultInstructions",
    "ClickHouseMCPError",
    "MCPConnectionError",
    "AgentExecutionError",
    "HistoryProcessorError",
    "VectorStoreError",
    "VectorStore",
    "Document",
    "SearchResult",
    "chunk_text",
]
