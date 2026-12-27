"""Offline checks of the evals themselves: right expected values and a grader that can fail."""

import re
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from evals.run_evals import CASES, FORMAT, Case, grade, run_case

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
        (1787.68, "The total is high.\nANSWER: $1,787.68", True),
        (1787.68, "ANSWER: 1787.6800000000001", True),
        (1787.68, "ANSWER: 1787", False),
        (6, "Six orders.\n**ANSWER: 6**", True),
        (6, "**Answer:** 6 orders.", True),
        (6, "ANSWER: 60", False),
        (25, "24 orders, the last one on 25 May.\nANSWER: 24", False),
        (25, "There are 25 orders.", False),  # no ANSWER line
        ("Electronics", "ANSWER: electronics.", True),
        ("Electronics", 'ANSWER: "Electronics"', True),
        ("NONE", "ANSWER: ['NONE']", True),
        ("Electronics", "Sports is ahead of Electronics.\nANSWER: Sports", False),
        ("NONE", "There is no age column.\nANSWER: None (no ages stored)", True),
        ("NONE", "The average age is 34.5, with no missing values.\nANSWER: 34.5", False),
    ],
)
def test_grade(expected: Any, answer: str, passes: bool) -> None:
    assert (grade(Case("c", ["q"], expected, "SELECT 1"), answer, ["SELECT 1"]) is None) is passes


def test_guessing_without_a_query_fails() -> None:
    assert grade(Case("c", ["q"], 25, "SELECT 1"), "ANSWER: 25", []) == "answered without running a query"


async def test_follow_up_questions_share_history_and_errors_are_reported() -> None:
    histories: list[Any] = []

    async def run(query: str, message_history: Any, **_: Any) -> Any:
        histories.append(message_history)
        question = query.removesuffix(FORMAT)
        if question == "broken":
            raise RuntimeError("no connection")
        usage = SimpleNamespace(total_tokens=10)
        return SimpleNamespace(messages=[question], analysis=question, sql_used=["SELECT 1"], usage=usage)

    agent: Any = SimpleNamespace(run=run)
    assert await run_case(agent, Case("c", ["first", "ANSWER: 25"], 25, "SELECT 1")) == (None, 20)
    assert histories == [None, ["first"]]
    assert await run_case(agent, Case("c", ["first", "broken"], 25, "SELECT 1")) == ("RuntimeError: no connection", 10)
