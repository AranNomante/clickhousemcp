"""Offline checks of the evals themselves: right expected values and a grader that can fail."""

import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from evals.run_evals import CASES, Case, grade, run_case

INIT_SQL = Path(__file__).parent.parent / "docker" / "init.sql"


@pytest.fixture(scope="module")
def demo_data() -> sqlite3.Connection:
    """The ClickHouse seed data in SQLite, which understands the reference SQL too."""
    db = sqlite3.connect(":memory:")
    db.execute("ATTACH ':memory:' AS demo")
    sql = INIT_SQL.read_text(encoding="utf-8").replace("LowCardinality(String)", "String")
    db.executescript(re.sub(r"ENGINE = MergeTree\(\)\s*ORDER BY [^;]+;", ";", sql))
    return db


@pytest.mark.parametrize("case", [c for c in CASES if c.reference_sql], ids=lambda c: c.name)
def test_expected_values_match_the_seed_data(case: Case, demo_data: sqlite3.Connection) -> None:
    assert case.reference_sql is not None
    assert demo_data.execute(case.reference_sql).fetchall() == [(case.expected,)]


@pytest.mark.parametrize(
    ("expected", "answer", "passes"),
    [
        (1787.68, "The total is $1,787.68.", True),
        (1787.68, "The total is $1,787.", False),
        (25, "There are **25** orders", True),
        (25, "There are 250 orders", False),
        ("Electronics", "electronics", True),
        ("Electronics", "Sports", False),
        (CASES[-1].expected, "There is no age column.", True),
        (CASES[-1].expected, "The average age is 34.5 years.", False),
    ],
)
def test_grade(expected: Any, answer: str, passes: bool) -> None:
    assert (grade(Case("c", ["q"], expected, "SELECT 1"), answer, ["SELECT 1"]) is None) is passes


def test_guessing_without_a_query_fails() -> None:
    assert grade(Case("c", ["q"], 25, "SELECT 1"), "25", []) == "answered without running a query"


async def test_follow_up_questions_share_history_and_errors_are_reported() -> None:
    histories: list[Any] = []

    async def run(query: str, message_history: Any, **_: Any) -> Any:
        histories.append(message_history)
        if query == "broken":
            raise RuntimeError("no connection")
        usage = SimpleNamespace(total_tokens=10)
        return SimpleNamespace(messages=[query], analysis=query, sql_used=["SELECT 1"], usage=usage)

    agent: Any = SimpleNamespace(run=run)
    assert await run_case(agent, Case("c", ["first", "is 25"], 25, "SELECT 1")) == (None, 20)
    assert histories == [None, ["first"]]
    assert await run_case(agent, Case("c", ["first", "broken"], 25, "SELECT 1")) == ("RuntimeError: no connection", 10)
