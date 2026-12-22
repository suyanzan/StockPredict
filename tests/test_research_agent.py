import io
import json
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

from stockpredict import (
    gemini,
    main,
    research_answer,
    research_api,
    research_data,
    research_tools,
)
from stockpredict.data import DataSourceError

NOW = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)
STATEMENT = {
    "revenue": "300000000",
    "gross_profit": "150000000",
    "operating_income": "90000000",
    "net_income_parent": "60000000",
    "eps": "9.00",
}
PREVIOUS = {
    "revenue": "180000000",
    "gross_profit": "80000000",
    "operating_income": "50000000",
    "net_income_parent": "35000000",
    "eps": "5.25",
}
NEWS = {
    "kind": "news",
    "title": "擴產",
    "published_on": "2026-12-21",
    "url": "https://udn.com/a",
    "content": "台積電擴充產能",
    "notice": None,
}


def call(name, **args):
    return {"functionCall": {"id": f"id-{name}", "name": name, "args": args}}


def submit(*statements, answerable=True):
    return call(
        "submit_answer",
        answerable=answerable,
        statements=[{"text": text, "sources": sources} for text, sources in statements],
    )


@pytest.fixture
def model(monkeypatch):
    """Script the model's turns and capture what it was sent."""

    def install(*turns):
        requests = []

        def urlopen(request, timeout):
            requests.append(json.loads(request.data))
            parts = turns[min(len(requests), len(turns)) - 1]
            content = {"role": "model", "parts": parts}
            return io.BytesIO(
                json.dumps({"candidates": [{"finishReason": "STOP", "content": content}]}).encode()
            )

        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(gemini, "urlopen", urlopen)
        return requests

    return install


@pytest.fixture
def tool(monkeypatch):
    def install(name, result):
        def run(arguments):
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setitem(research_tools.TOOLS, name, run)

    return install


def test_model_turn_is_returned_unchanged_with_matching_results(model, tool):
    tool("search_documents", [NEWS])
    signed = {**call("search_documents", query="台積電"), "thoughtSignature": "opaque"}
    requests = model([signed], [submit(("台積電擴產。", [1]))])
    result = research_answer.answer("台積電消息？")
    assert result["status"] == "answered"
    assert result["sources"][0]["url"] == "https://udn.com/a"
    question, turn, response = requests[1]["contents"]
    assert turn == {"role": "model", "parts": [signed]}
    reply = response["parts"][0]["functionResponse"]
    assert (reply["id"], reply["name"]) == ("id-search_documents", "search_documents")
    assert reply["response"]["results"][0]["編號"] == 1


def test_invented_sources_and_unsupported_statements_are_removed(model, tool):
    tool("search_documents", [NEWS])
    model(
        [call("search_documents", query="台積電")],
        [submit(("擴產。", [1, 99, True]), ("捏造。", [42]), ("沒有出處。", []))],
    )
    result = research_answer.answer("台積電消息？")
    assert result["statements"] == [{"text": "擴產。", "sources": [1]}]


def test_answer_without_looking_anything_up_is_not_shown(model):
    model([submit(("我記得是 60%。", [1]))])
    assert research_answer.answer("毛利率？")["status"] == "no_answer"


def test_source_marks_typed_by_the_model_are_removed():
    reply = {"answerable": True, "statements": [{"text": "漲 1% [3, 4]。[1]", "sources": [1]}]}
    assert research_answer.cited_statements(reply, 1) == [{"text": "漲 1%。", "sources": [1]}]


def test_unanswerable_reply_drops_its_statements(model):
    model([submit(("應該買。", [1]), answerable=False)])
    result = research_answer.answer("該買嗎？")
    assert (result["status"], result["statements"]) == ("no_answer", [])


def test_loop_stops_after_the_last_round(model, tool):
    tool("search_documents", [NEWS])
    requests = model([call("search_documents", query="台積電")])
    # A model that ignores the restriction must not loop or slip through.
    with pytest.raises(gemini.GeminiError, match="invalid_response"):
        research_answer.answer("台積電消息？")
    assert len(requests) == research_answer.MAX_ROUNDS
    allowed = [
        r["toolConfig"]["functionCallingConfig"].get("allowedFunctionNames") for r in requests
    ]
    assert allowed == [None] * (research_answer.MAX_ROUNDS - 1) + [["submit_answer"]]


def test_slow_tools_force_the_final_round(model, tool, monkeypatch):
    tool("search_documents", [NEWS])
    times = iter([0, 0, 100])
    monkeypatch.setattr(research_answer, "_clock", lambda: next(times))
    requests = model([call("search_documents", query="x")], [submit(("擴產。", [1]))])
    assert research_answer.answer("台積電消息？")["status"] == "answered"
    assert len(requests) == 2


def test_answer_sent_together_with_a_lookup_is_deferred(model, tool):
    tool("search_documents", [NEWS])
    requests = model(
        [call("search_documents", query="x"), submit(("猜的。", [1]))],
        [submit(("擴產。", [1]))],
    )
    assert research_answer.answer("消息？")["statements"][0]["text"] == "擴產。"
    parts = requests[1]["contents"][2]["parts"]
    assert "error" in parts[1]["functionResponse"]["response"]


def test_broken_source_is_not_reported_as_missing_data(model, tool):
    tool("closing_price", DataSourceError("secret upstream detail"))
    requests = model([call("closing_price", symbol="2330")], [submit(answerable=False)])
    assert research_answer.answer("股價？")["status"] == "unavailable"
    assert "secret" not in json.dumps(requests)


def test_partly_broken_answer_is_marked_incomplete(model, tool):
    tool("closing_price", DataSourceError("down"))
    tool("search_documents", [NEWS])
    model(
        [call("closing_price", symbol="2330"), call("search_documents", query="x")],
        [submit(("擴產。", [1]))],
    )
    assert research_answer.answer("股價和消息？")["incomplete"] is True


@pytest.mark.parametrize("payload", [[], {}, {"answerable": True, "statements": [{"text": 1}]}])
def test_malformed_submission_is_an_error(payload):
    with pytest.raises(gemini.GeminiError, match="invalid_response"):
        research_answer.cited_statements(payload, 3)


def test_truncated_or_empty_turns_are_errors(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    for candidate, code in (
        ({"finishReason": "MAX_TOKENS"}, "incomplete_response"),
        ({"finishReason": "STOP", "content": {"parts": [{"text": "hi"}]}}, "invalid_response"),
    ):
        monkeypatch.setattr(gemini, "_post", lambda *a, c=candidate, **k: {"candidates": [c]})
        with pytest.raises(gemini.GeminiError, match=code):
            gemini.generate_calls("s", [], [])


def test_short_overloads_are_retried(monkeypatch):
    waits = []
    turn = {"parts": [submit()]}
    good = json.dumps({"candidates": [{"finishReason": "STOP", "content": turn}]}).encode()
    outcomes = [503, 503, 503, good]

    def urlopen(request, timeout):
        outcome = outcomes.pop(0)
        if outcome == 503:
            raise HTTPError(request.full_url, 503, "overloaded", {}, io.BytesIO())
        return io.BytesIO(outcome)

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(gemini, "urlopen", urlopen)
    monkeypatch.setattr(gemini, "_sleep", waits.append)
    assert gemini.generate_calls("s", [], [])[0] == turn
    assert waits == [2, 5, 10]


def test_the_same_item_keeps_its_number(tool):
    tool("search_documents", [NEWS])
    evidence = research_tools.Evidence()
    numbers = [evidence.run("search_documents", {})["results"][0]["編號"] for _ in range(2)]
    assert numbers == [1, 1]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("closing_price", {"symbol": "2317"}),
        ("closing_price", []),
        ("income_statement", {}),
        ("price_forecast", {"symbol": "2330", "days": 11}),
        ("price_forecast", {"symbol": "2330", "days": True}),
        ("price_forecast", {"symbol": "2330", "days": 1.5}),
        ("search_documents", {"query": " "}),
        ("delete_everything", {}),
    ],
)
def test_bad_tool_arguments_are_reported_to_the_model(name, arguments):
    evidence = research_tools.Evidence()
    assert set(evidence.run(name, arguments)) == {"error"}
    assert evidence.failed is False


def statement(quarter, values):
    return {
        "symbol": "2330.TW",
        "fiscal_year": 2026,
        "quarter": quarter,
        "year_to_date": values,
        "reported_on": date(2026, 11, 14),
        "url": "https://mopsfin.twse.com.tw/x",
    }


def income_text():
    return research_tools.income_statement({"symbol": "2330"})[0]["content"]


def test_single_quarter_needs_the_previous_quarter(database):
    with database() as connection:
        research_data.initialize(connection)
        research_data.save_financials(connection, [statement(3, STATEMENT)], NOW)
    text = income_text()
    assert "前 3 季累計（不是單季）：營業收入 3,000.00 億元、毛利率 50.00%" in text
    assert "缺少前一季，無法計算" in text
    with database() as connection:
        research_data.save_financials(connection, [statement(2, PREVIOUS)], NOW)
    text = income_text()
    assert "第 3 季單季（累計相減）：營業收入 1,200.00 億元、毛利率 58.33%" in text
    assert "EPS 3.75 元" in text


def test_no_statement_yields_no_evidence(database):
    with database() as connection:
        research_data.initialize(connection)
    assert research_tools.income_statement({"symbol": "2330"}) == []


def points():
    day, rows = date(2026, 8, 3), []
    while len(rows) < 80:
        if day.weekday() < 5:
            rows.append({"date": day.isoformat(), "close": 100 + len(rows) % 7})
        day += timedelta(days=1)
    return rows


def test_forecast_always_carries_its_backtest_and_notice(monkeypatch):
    monkeypatch.setattr(research_tools, "twse_data", lambda symbol: (points(), {}))
    monkeypatch.setattr(research_tools, "data_status", lambda *a: {"status": "current"})
    item = research_tools.price_forecast({"symbol": "2330", "days": 3.0})[0]
    assert item["content"].count("情境區間") == 3
    assert "這個基準" in item["content"]
    assert item["notice"] == "forecast"


def test_stale_prices_are_not_forecast(monkeypatch):
    monkeypatch.setattr(research_tools, "twse_data", lambda symbol: (points(), {}))
    monkeypatch.setattr(research_tools, "data_status", lambda *a: {"status": "missing"})
    evidence = research_tools.Evidence()
    assert "error" in evidence.run("price_forecast", {"symbol": "2330", "days": 3})
    assert evidence.failed is True


@pytest.fixture
def client(database, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(research_answer, "answer", lambda question: {"status": "no_answer"})
    return TestClient(main.app)


def post(client, **options):
    return client.post("/api/research/questions", json={"question": "台積電？"}, **options)


def test_each_browser_has_a_daily_limit(client):
    remaining = [post(client).json()["remaining"] for _ in range(research_api.VISITOR_LIMIT)]
    assert remaining == [4, 3, 2, 1, 0]
    refused = post(client)
    assert (refused.status_code, refused.json()) == (429, {"reason": "visitor_limit"})
    assert refused.headers["cache-control"] == "no-store"
    assert post(TestClient(main.app)).status_code == 200


def test_site_limit_applies_across_browsers(client, monkeypatch):
    monkeypatch.setattr(research_api, "SITE_LIMIT", 1)
    assert post(client).status_code == 200
    assert post(TestClient(main.app)).json() == {"reason": "site_limit"}


def test_limits_reset_at_taipei_midnight(database):
    before, after = (
        datetime(2026, 12, 22, h, m, tzinfo=timezone.utc) for h, m in ((15, 59), (16, 0))
    )
    with database() as connection:
        for _ in range(research_api.VISITOR_LIMIT):
            research_api.claim(connection, "a", before)
        assert research_api.claim(connection, "a", before) == ("visitor_limit", 0)
        assert research_api.claim(connection, "a", after) == (None, 4)


@pytest.mark.parametrize("code", ["rate_limited", "http_503"])
def test_failed_first_question_keeps_the_browser_identity(client, monkeypatch, code):
    def fail(question):
        raise gemini.GeminiError(code)

    monkeypatch.setattr(research_answer, "answer", fail)
    response = post(client)
    assert (response.status_code, response.json()) == (503, {"reason": "busy"})
    assert "sp_visitor" in response.cookies


def test_other_sites_cannot_spend_the_quota(client):
    assert post(client, headers={"Origin": "https://evil.example"}).status_code == 403


def test_invalid_questions_are_rejected(client):
    for question in ("  ", "問" * 301):
        response = client.post("/api/research/questions", json={"question": question})
        assert response.status_code == 422


def test_assistant_is_off_without_a_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    client = TestClient(main.app)
    assert client.get("/api/research/status").json()["enabled"] is False
    assert post(client).json() == {"reason": "not_configured"}
