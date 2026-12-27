"""
Evals: ask a real model questions about the demo data and check its answers.

This calls the AI provider, so it needs an API key and uses paid tokens.

Prerequisites:
    docker compose up -d
    pip install -e ".[dev]"

Usage (the key is read from the provider's environment variable):
    GOOGLE_API_KEY=... python evals/run_evals.py
    OPENAI_API_KEY=... python evals/run_evals.py --model openai-chat:gpt-4o-mini

Exits with code 1 if any case fails. Models vary between runs, so repeat before trusting a small difference.
"""

import argparse
import asyncio
import re
import sys
import time
from dataclasses import dataclass

from agent import ClickHouseAgent, config

# Grading only this line avoids guessing which part of a free-text reply is the answer.
FORMAT = "\n\nEnd with one line 'ANSWER: ' and only the value (numbers in digits), or NONE if the data can't tell."


@dataclass
class Case:
    name: str
    questions: list[str]  # asked in one conversation; the last answer is checked
    expected: float | str
    reference_sql: str | None = None  # gives `expected`; None means the data can't answer the question


# tests/test_evals.py checks every expected value against docker/init.sql.
CASES = [
    Case("count", ["How many orders are there?"], 25, "SELECT count(*) FROM demo.orders"),
    Case(
        "filtered sum",
        ["What is the total value of all completed orders? Give it to two decimals."],
        1787.68,
        "SELECT round(sum(total), 2) FROM demo.orders WHERE status = 'completed'",
    ),
    Case(
        "date range",
        ["How many orders were created from 10 May 2026 up to and including 15 May 2026?"],
        6,
        "SELECT count(*) FROM demo.orders WHERE created_at >= '2026-05-10' AND created_at < '2026-05-16'",
    ),
    Case(
        "percentage",
        ["What percentage of all orders were cancelled?"],
        8,
        "SELECT 100.0 * sum(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) / count(*) FROM demo.orders",
    ),
    Case(
        "top customer",
        ["Which customer placed the most orders? Give the customer id."],
        101,
        "SELECT customer_id FROM demo.orders GROUP BY customer_id ORDER BY count(*) DESC LIMIT 1",
    ),
    Case(
        "join",
        ["Which product category has the highest total value of completed orders? Name only that category."],
        "Electronics",
        "SELECT p.category FROM demo.orders AS o JOIN demo.products AS p ON o.product_id = p.id "
        "WHERE o.status = 'completed' GROUP BY p.category ORDER BY sum(o.total) DESC LIMIT 1",
    ),
    Case(
        "follow-up question",
        ["How many orders are pending?", "And what is their total value? Give it to two decimals."],
        609.94,
        "SELECT round(sum(total), 2) FROM demo.orders WHERE status = 'pending'",
    ),
    Case("data that does not exist", ["What is the average age of our customers?"], "NONE"),
]


def grade(case: Case, answer: str, sql_used: list[str]) -> str | None:
    """Return why the answer is wrong, or None if it is right."""
    if case.reference_sql and not sql_used:
        return "answered without running a query"
    lines = re.findall(r"ANSWER:\s*(.*)", answer, re.I)
    if not lines:
        return f"no ANSWER line, got: {answer}"
    value = lines[-1].strip(" *`_'\"<>[]").replace(",", "")
    if isinstance(case.expected, str):
        ok = value.lower().startswith(case.expected.lower())
    else:
        number = re.search(r"-?\d+(\.\d+)?", value)
        ok = number is not None and round(float(number[0]), 2) == case.expected
    return None if ok else f"expected {case.expected}, got: {answer}"


async def run_case(agent: ClickHouseAgent, case: Case) -> tuple[str | None, int]:
    """Ask the case's questions; return (why it failed or None, tokens used)."""
    history, sql_used, tokens, answer = None, [], 0, ""
    for question in case.questions:
        try:
            result = await agent.run(query=question + FORMAT, allowed_databases=["demo"], message_history=history)
        except Exception as e:  # one broken case must not hide the results of the others
            return f"{type(e).__name__}: {e.__cause__ or e}", tokens
        history, answer = result.messages, result.analysis
        sql_used += result.sql_used
        tokens += result.usage.total_tokens
    return grade(case, answer, sql_used), tokens


async def main(model: str) -> int:
    """Run every case and print a report; return the number of failed cases."""
    sys.stdout.reconfigure(errors="replace")  # a redirected Windows console can't encode every character
    config.set_ai_model(model)
    config.set_clickhouse(host="localhost", port="8123", user="default", password="", secure="false")
    failed = total_tokens = 0
    report = [f"\nModel: {model}"]  # printed at the end, because the MCP server logs to the same terminal
    async with ClickHouseAgent() as agent:
        for case in CASES:
            start = time.monotonic()
            problem, tokens = await run_case(agent, case)
            failed += problem is not None
            total_tokens += tokens
            seconds = time.monotonic() - start
            report.append(f"{'FAIL' if problem else 'ok':4}  {case.name:25} {seconds:5.1f}s {tokens:7,} tokens")
            if problem:
                report.append(f"      {problem}")
    print(*report, f"\n{len(CASES) - failed}/{len(CASES)} passed, {total_tokens:,} tokens", sep="\n")
    return failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the agent evals against the local demo database.")
    parser.add_argument("--model", default=config.ai_model, help="provider:model (default: %(default)s)")
    sys.exit(1 if asyncio.run(main(parser.parse_args().model)) else 0)
