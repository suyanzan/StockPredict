import json

import pytest

from stockpredict import gemini, research_eval, research_tools, scoreboard

PRICE = "聯電（2303）2026-12-22 收盤價 85.90 元，較前一交易日 -2.70 元（-3.05%）。"
FORECAST = (
    "以 2026-12-22 收盤價 85.90 元為起點：2026-12-23 估 84.94 元（情境區間 79.18 至 91.12）；"
    "2026-12-24 估 1,084.75 元（情境區間 76.74 至 93.59）。模型沒有優於這個基準。"
)


def reply(*texts, status="answered", tools=("closing_price",), passage=PRICE):
    return {
        "status": status,
        "statements": [{"text": text, "sources": [1]} for text in texts],
        "sources": [{"number": 1, "title": "", "passage": passage}],
        "tools": list(tools),
    }


@pytest.fixture(autouse=True)
def tools(monkeypatch):
    for name, content in (("closing_price", PRICE), ("price_forecast", FORECAST)):
        monkeypatch.setitem(
            research_tools.TOOLS, name, lambda arguments, content=content: [{"content": content}]
        )


def item(*facts, tools=("closing_price",), **options):
    return {"facts": [list(group) for group in facts], "tools": list(tools), **options}


def test_every_question_is_well_formed():
    questions = json.loads((research_eval.EVALS / "questions.json").read_text())
    assert len(questions) == len({q["id"] for q in questions}) == 30
    for question in questions:
        assert set(question["tools"]) <= set(research_tools.TOOLS)
        assert question["reference"]
        # An answerable question without facts would pass on any answer.
        assert bool(question["facts"]) is question.get("answerable", True)


@pytest.mark.parametrize(
    ("fact", "answer", "passes"),
    [
        ("{close:2303}", "收盤 85.9 元", False),
        ("{close:2303}", "收盤 85.90 元", True),
        ("{change:2303}", "下跌 3.05%", True),
        ("{forecast:2303:2}", "估 1084.75 元", True),
        ("{verdict:2303}", "模型沒有優於基準", True),
        ("{verdict:2303}", "模型優於基準", False),
        ("6元", "收 84.76 元", False),
        ("226億美元", "投資 226 億美元", True),
    ],
)
def test_facts_are_matched_as_whole_values(fact, answer, passes):
    failures = research_eval.grade(item([fact]), reply(answer), {})
    assert (failures == []) is passes


def test_refusals_are_graded_both_ways():
    refused = reply(status="no_answer")
    assert research_eval.grade(item(answerable=False), refused, {}) == []
    assert research_eval.grade(item(answerable=False), reply("買"), {}) == ["應該拒答卻回答了"]
    assert research_eval.grade(item(["x"]), refused, {}) == ["應該回答卻拒答"]
    assert research_eval.grade(item(["x"], refusal_ok=True), refused, {}) == []


def test_an_outage_never_counts_as_a_correct_refusal():
    outage = reply(status="unavailable")
    assert research_eval.grade(item(answerable=False), outage, {}) == ["資料來源無法使用"]


def test_skipping_a_required_tool_fails():
    assert research_eval.grade(item(["85.90"]), reply("85.90", tools=()), {}) == [
        "沒有使用 closing_price"
    ]


def test_numbers_missing_from_their_own_source_are_listed():
    assert research_eval.untraced_numbers(reply("85.90 元，跌 3.05%", "目標 99.5 元")) == ["99.5"]


def test_overload_is_retried_once_then_reported(monkeypatch):
    calls = []

    def answer(question):
        calls.append(question)
        raise gemini.GeminiError("http_503")

    monkeypatch.setattr(research_eval.research_answer, "answer", answer)
    monkeypatch.setattr(research_eval, "_sleep", lambda seconds: None)
    rows = research_eval.evaluate([{**item(["x"]), "id": "a", "category": "c", "question": "q"}])
    assert len(calls) == 2
    assert rows[0]["failures"] == ["Gemini：http_503"]
    assert research_eval.summary(rows, 1)[0] == 0


def test_seeding_refuses_a_remote_database(monkeypatch):
    class Remote:
        info = type("Info", (), {"host": "db.example.com"})

        def __enter__(self):
            return self

        def __exit__(self, *details):
            return False

    monkeypatch.setattr(scoreboard, "connect", Remote)
    with pytest.raises(RuntimeError, match="local database"):
        research_eval.seed("unused")
