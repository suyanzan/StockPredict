import io
import json
from datetime import date, datetime, timezone
from urllib.error import HTTPError

import pytest

from stockpredict import gemini, research_answer, research_data, research_search, scoreboard

NOW = datetime(2026, 12, 22, 15, tzinfo=timezone.utc)
CHIP, POWER, CODE = "晶片出口管制法案通過", "電源需求成長", "CoWoS 產能擴充"


def vector(*leading):
    return [*map(float, leading)] + [0.0] * (gemini.EMBEDDING_SIZE - len(leading))


def document(name, text, symbols=()):
    return {
        "source_type": "news",
        "external_id": name,
        "symbols": list(symbols),
        "title": name,
        "published_on": date(2026, 12, 21),
        "url": f"https://udn.com/{name}",
        "text": text,
    }


@pytest.fixture
def corpus(database, monkeypatch):
    vectors = {CHIP: vector(1), POWER: vector(0, 1), CODE: vector(0, 0, 1)}
    calls = []

    def embed(documents):
        calls.append(len(documents))
        return [vectors.get(text, vector(0, 0, 0, 1)) for _, text in documents]

    monkeypatch.setattr(gemini, "embed_documents", embed)
    with database() as connection:
        research_data.initialize(connection)
        research_search.initialize(connection)
        research_search.initialize(connection)
        research_data.save_documents(
            connection,
            [
                document("a", CHIP),
                document("b", POWER, ["2308.TW"]),
                document("c", CODE, ["2330.TW"]),
            ],
            NOW,
        )
    assert research_search.index_passages(database) == 3
    return database, calls


def titles(connection, question, query_vector, **options):
    return [
        row["title"]
        for row in research_search.search(connection, question, query_vector, **options)
    ]


def test_tokenizer_keeps_codes_whole_and_pairs_chinese():
    assert research_search.tokenize("台積電 2330 的CoWoS，毛利率66.4%") == sorted(
        ["台積", "積電", "2330", "的", "cowos", "毛利", "利率", "66.4"]
    )


def test_each_ranking_can_surface_a_passage_the_other_misses(corpus):
    connect, _ = corpus
    with connect() as connection:
        # Meaning matches b, the exact product name only appears in c.
        assert set(titles(connection, "CoWoS", vector(0, 1), limit=2)) == {"b", "c"}
        assert titles(connection, "晶片管制", vector(1), limit=1) == ["a"]


def test_symbol_filter_and_question_without_keywords(corpus):
    connect, _ = corpus
    with connect() as connection:
        assert titles(connection, "?", vector(1), symbol="2308.TW") == ["b"]
        assert titles(connection, "?", vector(1), limit=1) == ["a"]


def test_only_changed_passages_are_embedded_again(corpus):
    connect, calls = corpus
    assert research_search.index_passages(connect) == 0
    with connect() as connection:
        research_data.save_documents(connection, [document("a", "更正後內容")], NOW)
    assert research_search.index_passages(connect) == 1
    assert calls == [3, 1]


def test_changing_the_model_reindexes_everything(corpus, monkeypatch):
    connect, _ = corpus
    monkeypatch.setattr(gemini, "EMBEDDING_MODEL", "another-model")
    assert research_search.index_passages(connect) == 3


@pytest.fixture
def ask(corpus, monkeypatch):
    connect, _ = corpus
    monkeypatch.setattr(scoreboard, "connect", connect)
    monkeypatch.setattr(gemini, "embed_query", lambda question: vector(1))

    def run(reply, question="晶片管制進度？"):
        monkeypatch.setattr(gemini, "generate_json", lambda *args: reply)
        return research_answer.answer(question)

    return run


def test_answer_keeps_only_statements_with_a_retrieved_source(ask):
    result = ask(
        {
            "answerable": True,
            "statements": [
                {"text": "法案已通過。", "sources": [1, 99, True]},
                {"text": "捏造的說法。", "sources": [42]},
                {"text": "沒有出處。", "sources": []},
            ],
        }
    )
    assert result["status"] == "answered"
    assert result["statements"] == [{"text": "法案已通過。", "sources": [1]}]
    assert [(s["number"], s["url"]) for s in result["sources"]] == [(1, "https://udn.com/a")]


def test_no_supported_statement_becomes_no_answer(ask):
    unsupported = [{"text": "捏造", "sources": [42]}]
    for reply in (
        {"answerable": True, "statements": unsupported},
        {"answerable": False, "statements": [{"text": "其實不確定", "sources": [1]}]},
    ):
        assert ask(reply) == {"status": "no_answer", "statements": [], "sources": []}


@pytest.mark.parametrize("reply", [[], {}, {"answerable": True, "statements": [{"text": 1}]}])
def test_malformed_reply_is_an_error_not_an_answer(ask, reply):
    with pytest.raises(gemini.GeminiError, match="invalid_response"):
        ask(reply)


def test_question_length_is_checked_before_any_request(monkeypatch):
    monkeypatch.setattr(gemini, "embed_query", lambda question: pytest.fail("called"))
    for question in ("  ", "問" * 301):
        with pytest.raises(ValueError):
            research_answer.answer(question)


class Upstream:
    def __init__(self, *outcomes):
        self.outcomes, self.requests, self.sleeps = list(outcomes), [], []

    def open(self, request, timeout):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, int):
            raise HTTPError(request.full_url, outcome, "secret detail", {}, io.BytesIO())
        return io.BytesIO(json.dumps(outcome).encode())


@pytest.fixture
def upstream(monkeypatch):
    def install(*outcomes):
        fake = Upstream(*outcomes)
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setattr(gemini, "urlopen", fake.open)
        monkeypatch.setattr(gemini, "_sleep", fake.sleeps.append)
        return fake

    return install


def test_key_stays_out_of_the_url_and_rate_limits_are_retried(upstream):
    fake = upstream(429, {"embeddings": [{"values": vector(1)}]})
    assert gemini.embed_documents([("標題", "內容")]) == [vector(1)]
    assert fake.sleeps == [30]
    assert "test-key" not in fake.requests[0].full_url
    assert fake.requests[0].get_header("X-goog-api-key") == "test-key"


def test_client_errors_are_not_retried_and_hide_details(upstream):
    fake = upstream(400)
    with pytest.raises(gemini.GeminiError) as error:
        gemini.embed_documents([("標題", "內容")])
    assert str(error.value) == "http_400"
    assert fake.sleeps == []


def test_missing_vectors_are_rejected(upstream):
    upstream({"embeddings": []})
    with pytest.raises(gemini.GeminiError, match="invalid_response"):
        gemini.embed_query("問題")


def test_truncated_generation_is_rejected(upstream):
    upstream({"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": []}}]})
    with pytest.raises(gemini.GeminiError, match="incomplete_response"):
        gemini.generate_json("s", "p", {})


def test_missing_key_fails_before_a_request(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(gemini.GeminiError, match="not_configured"):
        gemini.embed_query("問題")
