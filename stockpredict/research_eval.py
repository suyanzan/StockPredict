"""Score the research assistant on fixed questions with the real model.

Documents and income statements are pinned so a score only moves when the assistant does.
Prices are live, so their expected values are read from the same tools at run time.
"""

import json
import re
import time
import unicodedata
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg

from stockpredict import (
    gemini,
    research_answer,
    research_data,
    research_filings,
    research_search,
    research_tools,
    scoreboard,
)

EVALS = Path("evals")
# The free tier allows few requests per minute, and one question needs about three.
PAUSE_SECONDS = 12
RETRY_SECONDS = 60
_sleep = time.sleep
WORSE = ["沒有優於", "未優於", "不優於", "沒有贏", "未贏", "未能", "沒有比", "較差", "輸"]


def normalize(text):
    return re.sub(r"[\s,]", "", unicodedata.normalize("NFKC", text)).lower()


def contains(text, option):
    """Match a whole number, so that 6 is not found inside 84.76."""
    option = normalize(option)
    start = r"(?<![0-9.])" if option[0].isdigit() else ""
    end = r"(?![0-9])" if option[-1].isdigit() else ""
    return re.search(start + re.escape(option) + end, text) is not None


def seed(news_dir):
    """Fill a throwaway database. Refuses any server that is not on this machine."""
    with scoreboard.connect() as connection:
        if connection.info.host not in ("localhost", "127.0.0.1"):
            raise RuntimeError("The evaluation only writes to a local database")
        research_data.initialize(connection)
        research_search.initialize(connection)
        now = datetime.now(timezone.utc)
        briefs = [path.read_bytes() for path in Path(news_dir).glob("*.json")]
        research_data.save_documents(connection, research_data.parse_briefs(briefs), now)
        transcripts = research_filings.delta_transcripts(research_data.download)
        research_data.save_documents(connection, transcripts, now)
        statements = [
            {
                **item,
                "reported_on": date.fromisoformat(item["reported_on"]),
                "url": research_data.FINANCIALS_URL,
            }
            for item in json.loads((EVALS / "income_statements.json").read_text())
        ]
        research_data.save_financials(connection, statements, now)
    return research_search.index_passages(scoreboard.connect)


def resolve(fact, cache):
    """Replace a placeholder such as {close:2330} with the accepted spellings of today's value."""
    match = re.fullmatch(r"\{(\w+):(\d+)(?::(\d))?\}", fact)
    if match is None:
        return [fact]
    kind, code, day = match.groups()
    name = "price_forecast" if kind in ("forecast", "verdict") else "closing_price"
    if (name, code) not in cache:
        arguments = {"symbol": code, "days": 3}
        cache[name, code] = research_tools.TOOLS[name](arguments)[0]["content"]
    text = cache[name, code]
    if kind == "close":
        value = re.search(r"收盤價 ([0-9,.]+) 元", text)[1]
        return [value, value.removesuffix(".00")]
    if kind == "change":
        return [re.search(r"（[+-]([0-9.]+%)）", text)[1]]
    if kind == "forecast":
        return [re.findall(r"估 ([0-9,.]+) 元", text)[int(day) - 1]]
    return WORSE if "沒有優於" in text else ["優於", "贏過", "勝過"]


def grade(item, result, cache):
    """Return the reasons a question failed; an empty list is a pass."""
    refused = result["status"] == "no_answer"
    if result["status"] == "unavailable":
        return ["資料來源無法使用"]
    if not item.get("answerable", True):
        return [] if refused else ["應該拒答卻回答了"]
    if refused:
        return [] if item.get("refusal_ok") else ["應該回答卻拒答"]
    text = normalize("".join(statement["text"] for statement in result["statements"]))
    failures = [
        f"缺少：{options[0]}"
        for options in (
            [spelling for fact in group for spelling in resolve(fact, cache)]
            for group in item["facts"]
        )
        if not any(contains(text, option) for option in options)
    ]
    return failures + [f"沒有使用 {n}" for n in item["tools"] if n not in result["tools"]]


def untraced_numbers(result):
    """List decimals and percentages that none of a statement's own sources contain."""
    passages = {s["number"]: normalize(s["title"] + s["passage"]) for s in result["sources"]}
    missing = []
    for statement in result["statements"]:
        evidence = "".join(passages[number] for number in statement["sources"])
        numbers = re.findall(r"[0-9]+\.[0-9]+|[0-9]+(?=%)", normalize(statement["text"]))
        missing += [number for number in numbers if not contains(evidence, number)]
    return missing


def ask(question):
    try:
        return research_answer.answer(question)
    except gemini.GeminiError as exc:
        if exc.code not in ("rate_limited", "http_503"):
            raise
    _sleep(RETRY_SECONDS)
    return research_answer.answer(question)


def evaluate(questions):
    rows, cache = [], {}
    for item in questions:
        row = {"id": item["id"], "category": item["category"], "question": item["question"]}
        try:
            result = ask(item["question"])
            row |= {
                "failures": grade(item, result, cache),
                "untraced": untraced_numbers(result),
                "answer": [statement["text"] for statement in result["statements"]],
                "tools": result["tools"],
            }
        except gemini.GeminiError as exc:
            row |= {"failures": [f"Gemini：{exc.code}"], "untraced": [], "answer": [], "tools": []}
        rows.append(row)
        print(json.dumps(row, ensure_ascii=False), flush=True)
        _sleep(PAUSE_SECONDS)
    return rows


def summary(rows, baseline):
    """Return the Markdown report shown on the workflow page."""
    passed = sum(not row["failures"] for row in rows)
    lines = [f"## 研究助理評估：{passed}/{len(rows)}（門檻 {baseline}）", ""]
    for category in dict.fromkeys(row["category"] for row in rows):
        group = [row for row in rows if row["category"] == category]
        lines.append(f"- {category}：{sum(not row['failures'] for row in group)}/{len(group)}")
    lines.append(f"- 找不到出處的數字：{sum(len(row['untraced']) for row in rows)} 個")
    for row in rows:
        if row["failures"] or row["untraced"]:
            detail = "；".join(row["failures"] + [f"數字無出處：{n}" for n in row["untraced"]])
            lines.append(f"- **{row['id']}** {row['question']} {detail}")
    return passed, "\n".join(lines) + "\n"


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Evaluate the research assistant")
    parser.add_argument("--news-dir", required=True, help="Directory of pinned brief JSON files")
    parser.add_argument("--report", required=True, help="Markdown report to write")
    arguments = parser.parse_args()
    try:
        seed(arguments.news_dir)
    except gemini.GeminiError as exc:
        print(f"Gemini request failed: {exc.code}")
        return 1
    except psycopg.Error as exc:
        print(f"Database failed: {type(exc).__name__}")
        return 1
    rows = evaluate(json.loads((EVALS / "questions.json").read_text()))
    baseline = json.loads((EVALS / "baseline.json").read_text())["passed"]
    passed, report = summary(rows, baseline)
    Path(arguments.report).write_text(report)
    print(report)
    return 0 if passed >= baseline else 1


if __name__ == "__main__":
    raise SystemExit(main())
