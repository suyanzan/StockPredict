import io
import json
from datetime import date, datetime, timedelta, timezone
from urllib.error import HTTPError, URLError

import pytest

from stockpredict import gemini, research_filings
from stockpredict import research_data as research

NOW = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)


def announcement(code="2330", subject="董事會決議發放股利", text="1.日期:115/12/21\r\n2.說明:無"):
    # The upstream key for the subject really has a trailing space.
    return {
        "出表日期": "1151222",
        "發言日期": "1151221",
        "發言時間": "65008",
        "公司代號": code,
        "公司名稱": "公司",
        "主旨 ": subject,
        "說明": text,
    }


def feed(*rows):
    return json.dumps(rows, ensure_ascii=False).encode()


def brief(generated="2026-12-22T07:44:42+08:00", summary="台積電擴產。", url="https://udn.com/a"):
    def both(value):
        return {"zh-TW": value, "en": value}

    return json.dumps(
        {
            "version": 1,
            "status": "partial",
            "brief_date": generated[:10],
            "generated_at": generated,
            "articles": [
                {
                    "id": "story",
                    "category": "ai",
                    "published_date": "2026-12-21",
                    "published_at": None,
                    "title": both("晶片消息"),
                    "summary": both(summary),
                    "impact": both("需求增加"),
                    "sources": [{"publisher": "UDN", "url": url}],
                }
            ],
            "watchlist": [
                {
                    "symbol": "2308.TW",
                    "name": both("台達電"),
                    "sector": both("電源"),
                    "reason": both("電源需求"),
                    "risk": both("匯率"),
                    "article_ids": ["story"],
                    "relationship": "industry_inference",
                }
            ],
        }
    ).encode()


def income_csv(codes=("2303", "2330", "2308"), revenue="3898726974.00"):
    columns = ["出表日期", "年度", "季別", "公司代號", *research.METRICS.values()]
    lines = [",".join(columns)]
    lines += [f"1151222,115,3,{code},{revenue},200.00,100.00,90.00,78.75" for code in codes]
    return ("\ufeff" + "\n".join(lines)).encode()


def test_announcements_keep_only_covered_companies():
    documents = research.parse_announcements(feed(announcement(), announcement(code="2882")))
    assert len(documents) == 1
    assert documents[0]["symbols"] == ["2330.TW"]
    assert documents[0]["title"] == "台積電：董事會決議發放股利"
    assert documents[0]["published_on"] == date(2026, 12, 21)


def test_no_covered_company_is_normal_but_an_empty_feed_is_not():
    assert research.parse_announcements(feed(announcement(code="2882"))) == []
    with pytest.raises(ValueError):
        research.parse_announcements(b"[]")


def test_two_announcements_in_the_same_second_stay_separate():
    documents = research.parse_announcements(feed(announcement(), announcement(subject="更正公告")))
    assert len({item["external_id"] for item in documents}) == 2


def test_news_links_mentioned_and_watchlisted_companies():
    document = research.parse_briefs([brief()], NOW)[0]
    assert document["symbols"] == ["2330.TW", "2308.TW"]
    assert document["url"] == "https://udn.com/a"
    assert "編輯推論" in document["text"]


def test_newest_edit_of_an_article_wins_whatever_the_file_order():
    old = brief("2026-12-21T08:00:00+08:00", "舊摘要")
    new = brief("2026-12-22T08:00:00+08:00", "新摘要")
    for order in ([old, new], [new, old]):
        documents = research.parse_briefs(order, NOW)
        assert len(documents) == 1
        assert documents[0]["text"].startswith("新摘要")


def test_invalid_brief_is_skipped_but_none_valid_fails():
    assert len(research.parse_briefs([b"{}", brief()], NOW)) == 1
    with pytest.raises(ValueError):
        research.parse_briefs([b"{}"], NOW)


def test_financials_are_exact_year_to_date_figures():
    statement = research.parse_financials(income_csv())[1]
    assert (statement["symbol"], statement["fiscal_year"], statement["quarter"]) == (
        "2330.TW",
        2026,
        3,
    )
    assert statement["year_to_date"]["revenue"] == "3898726974.00"
    assert statement["year_to_date"]["eps"] == "78.75"


@pytest.mark.parametrize("raw", [income_csv(codes=("2303", "2330")), income_csv(revenue="--")])
def test_incomplete_financials_are_rejected(raw):
    with pytest.raises(ValueError):
        research.parse_financials(raw)


def test_passages_respect_the_limit_and_lose_no_text():
    text = "第一句。" * 60 + "\r\n短行\r\n" + "無標點" * 100
    passages = research.split_passages(text, 100)
    assert all(0 < len(passage) <= 100 for passage in passages)
    assert "".join(passages).replace("\n", "") == text.replace("\r\n", "")


@pytest.fixture
def research_database(database):
    with database() as connection:
        research.initialize(connection)
        research.initialize(connection)
    return database


def test_unchanged_documents_are_not_rewritten(research_database):
    documents = research.parse_announcements(feed(announcement()))
    with research_database() as connection:
        assert research.save_documents(connection, documents, NOW) == 1
        assert research.save_documents(connection, documents, NOW) == 0
        edited = research.parse_announcements(feed(announcement(text="更正內容")))
        assert research.save_documents(connection, edited, NOW) == 1
        rows = connection.execute("SELECT content FROM sp_research_passages").fetchall()
    assert [row["content"] for row in rows] == ["更正內容"]


def test_restated_financials_replace_the_same_quarter(research_database):
    with research_database() as connection:
        assert (
            research.save_financials(connection, research.parse_financials(income_csv()), NOW) == 3
        )
        assert (
            research.save_financials(connection, research.parse_financials(income_csv()), NOW) == 0
        )
        restated = research.parse_financials(income_csv(revenue="1.00"))
        assert research.save_financials(connection, restated, NOW) == 3
        rows = connection.execute("SELECT year_to_date FROM sp_income_statements").fetchall()
    assert [row["year_to_date"]["revenue"] for row in rows] == ["1.00"] * 3


def test_one_failed_source_keeps_the_others(research_database, monkeypatch, tmp_path):
    (tmp_path / "a.json").write_bytes(brief())

    def download(url):
        if url == research.ANNOUNCEMENTS_URL:
            raise OSError("secret detail")
        if url == research_filings.DELTA_PAGE:
            return b"<html>redesigned page</html>"
        return income_csv()

    def embed(documents):
        raise gemini.GeminiError("rate_limited")

    monkeypatch.setattr(research, "download", download)
    monkeypatch.setattr(gemini, "embed_documents", embed)
    report = research.run(tmp_path, NOW)
    assert report["announcements"] == {"status": "failed", "error": "OSError"}
    assert report["news"] == {"status": "ok", "found": 1, "changed": 1}
    assert report["delta_calls"] == {"status": "failed", "error": "ValueError"}
    assert report["financials"] == {"status": "ok", "found": 3, "changed": 3}
    assert report["index"] == {"status": "failed", "error": "rate_limited"}


def http_error(code):
    return HTTPError("https://example.com", code, "error", {}, None)


def fake_upstream(monkeypatch, results):
    """Serve the results in order and return the recorded waits."""
    waits, queue = [], iter(results)

    def urlopen(request, timeout):
        result = next(queue)
        if isinstance(result, Exception):
            raise result
        return io.BytesIO(result)

    monkeypatch.setattr(research, "urlopen", urlopen)
    monkeypatch.setattr(research, "_sleep", waits.append)
    return waits


def test_download_retries_temporary_failures(monkeypatch):
    failures = [http_error(503), http_error(429), URLError("reset")]
    waits = fake_upstream(monkeypatch, [*failures, b"data"])
    assert research.download("https://example.com") == b"data"
    assert waits == [5, 15, 30]


@pytest.mark.parametrize(("code", "expected_waits"), [(503, [5, 15, 30]), (403, []), (404, [])])
def test_download_gives_up_with_the_status(monkeypatch, code, expected_waits):
    waits = fake_upstream(monkeypatch, [http_error(code) for _ in range(4)])
    with pytest.raises(HTTPError) as caught:
        research.download("https://example.com")
    assert caught.value.code == code
    assert waits == expected_waits


def test_report_records_the_http_status(research_database, monkeypatch, tmp_path):
    def download(url):
        raise http_error(503)

    monkeypatch.setattr(research, "download", download)
    monkeypatch.setattr(research.research_search, "index_passages", lambda connect: 0)
    report = research.run(tmp_path)
    failed = {"status": "failed", "error": "HTTPError", "http_status": 503}
    assert report["announcements"] == report["financials"] == failed
    # With no stored transcript, an unreachable site fails at once.
    assert report["delta_calls"].pop("unreachable_since")
    assert report["delta_calls"] == failed
    assert report["news"] == {"status": "failed", "error": "ValueError"}


def test_delta_outage_warns_for_a_week_then_fails(research_database, monkeypatch, tmp_path):
    (tmp_path / "a.json").write_bytes(brief())
    filing = {
        "source_type": "filing",
        "external_id": "2308-2026Q3-transcript",
        "symbols": ["2308.TW"],
        "title": "call",
        "published_on": date(2026, 10, 30),
        "url": "https://example.com/call.pdf",
        "text": "call summary",
    }
    with research_database() as connection:
        research.save_documents(connection, [filing], NOW)

    def unreachable(download):
        raise http_error(502)

    def redesigned(download):
        raise ValueError("No transcript links")

    def download(url):
        return feed(announcement()) if url == research.ANNOUNCEMENTS_URL else income_csv()

    monkeypatch.setattr(research, "download", download)
    monkeypatch.setattr(research.research_search, "index_passages", lambda connect: 0)

    def delta(collect, days):
        monkeypatch.setattr(research_filings, "delta_transcripts", collect)
        report = research.run(tmp_path, NOW + timedelta(days=days))
        assert all(report[name]["status"] == "ok" for name in report if name != "delta_calls")
        return report["delta_calls"]

    first = delta(unreachable, 0)
    assert first == {
        "status": "warning",
        "error": "HTTPError",
        "http_status": 502,
        "unreachable_since": NOW.astimezone(timezone.utc).isoformat(),
    }
    assert delta(unreachable, 6)["status"] == "warning"
    assert delta(redesigned, 6) == {"status": "failed", "error": "ValueError"}
    assert delta(unreachable, 7)["status"] == "failed"
    # A success ends the outage, so the next one gets its own week.
    assert delta(lambda download: [filing], 8)["status"] == "ok"
    assert delta(unreachable, 9)["status"] == "warning"


@pytest.mark.parametrize(("status", "code"), [("ok", 0), ("warning", 0), ("failed", 1)])
def test_only_a_failed_source_fails_the_job(monkeypatch, status, code):
    monkeypatch.setattr("sys.argv", ["research_data", "--news-dir", "."])
    monkeypatch.setattr(research, "run", lambda news_dir: {"delta_calls": {"status": status}})
    assert research.main() == code
