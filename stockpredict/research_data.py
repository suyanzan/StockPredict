"""Collect public documents and income statements for the research assistant.

Documents are split into citable passages. Income statement figures stay in a
typed table, because exact numbers must never come from similarity search.
Writes are restricted to this CLI job; web routes only read what it stored.
"""

import csv
import hashlib
import io
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
from psycopg.types.json import Jsonb

from stockpredict import gemini, research_filings, research_search, scoreboard
from stockpredict.daily_news import validate_brief

COMPANIES = {"2303": "聯電", "2330": "台積電", "2308": "台達電"}
ANNOUNCEMENTS_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap04_L"
FINANCIALS_URL = "https://mopsfin.twse.com.tw/opendata/t187ap06_L_ci.csv"
# The feed has no per-announcement link, so readers are sent to the official site.
ANNOUNCEMENTS_PAGE = "https://mops.twse.com.tw/"
MAX_BYTES = 10_000_000
PASSAGE_CHARS = 500
RETRY_DELAYS = (5, 15, 30)
_sleep = time.sleep
# Calls are quarterly, so a short outage of the company's site loses nothing.
OUTAGE_LIMIT = timedelta(days=7)
# TWSE reports year-to-date totals in thousands of TWD; EPS is in TWD.
METRICS = {
    "revenue": "營業收入",
    "gross_profit": "營業毛利（毛損）淨額",
    "operating_income": "營業利益（損失）",
    "net_income_parent": "淨利（淨損）歸屬於母公司業主",
    "eps": "基本每股盈餘（元）",
}


def initialize(connection):
    connection.execute("SELECT pg_advisory_xact_lock(78346022)")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS sp_research_documents (
            id BIGSERIAL PRIMARY KEY,
            source_type TEXT NOT NULL CHECK (source_type IN ('announcement','news','filing')),
            external_id TEXT NOT NULL, symbols TEXT[] NOT NULL,
            title TEXT NOT NULL, published_on DATE NOT NULL,
            url TEXT NOT NULL CHECK (url LIKE 'https://%'),
            content_hash TEXT NOT NULL, collected_at TIMESTAMPTZ NOT NULL,
            UNIQUE(source_type, external_id)
        );
        CREATE TABLE IF NOT EXISTS sp_research_passages (
            document_id BIGINT NOT NULL REFERENCES sp_research_documents(id) ON DELETE CASCADE,
            position INTEGER NOT NULL CHECK (position >= 0),
            content TEXT NOT NULL,
            PRIMARY KEY(document_id, position)
        );
        CREATE TABLE IF NOT EXISTS sp_income_statements (
            symbol TEXT NOT NULL, fiscal_year INTEGER NOT NULL,
            quarter INTEGER NOT NULL CHECK (quarter BETWEEN 1 AND 4),
            year_to_date JSONB NOT NULL, reported_on DATE NOT NULL,
            url TEXT NOT NULL, collected_at TIMESTAMPTZ NOT NULL,
            PRIMARY KEY(symbol, fiscal_year, quarter)
        );
        CREATE TABLE IF NOT EXISTS sp_research_outages (
            source TEXT PRIMARY KEY, started_at TIMESTAMPTZ NOT NULL
        );
    """)


def roc_date(value):
    """Convert 1151221 to 2026-12-21."""
    if not re.fullmatch(r"[0-9]{7}", value):
        raise ValueError("Unexpected ROC date")
    return date(int(value[:3]) + 1911, int(value[3:5]), int(value[5:]))


def split_passages(text, limit=PASSAGE_CHARS):
    """Join whole lines up to the limit; break only a longer line, at a sentence end."""
    pieces = []
    for line in re.split(r"[\r\n]+", text):
        line = line.strip()
        while len(line) > limit:
            cut = max(line.rfind(mark, 0, limit) for mark in "。；！？") + 1 or limit
            pieces.append(line[:cut])
            line = line[cut:].strip()
        if line:
            pieces.append(line)
    passages = []
    for piece in pieces:
        if passages and len(passages[-1]) + 1 + len(piece) <= limit:
            passages[-1] += "\n" + piece
        else:
            passages.append(piece)
    return passages


def parse_announcements(raw):
    """Return announcements by the covered companies; an empty feed is an error."""
    rows = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(rows, list) or not rows:
        raise ValueError("Empty announcement feed")
    documents = []
    for row in rows:
        row = {key.strip(): str(value).strip() for key, value in row.items()}
        code = row["公司代號"]
        if code not in COMPANIES:
            continue
        subject = re.sub(r"\s+", " ", row["主旨"])
        spoken = row["發言日期"]
        key = hashlib.sha256(subject.encode()).hexdigest()[:12]
        documents.append(
            {
                "source_type": "announcement",
                "external_id": f"{code}-{spoken}-{row['發言時間']}-{key}",
                "symbols": [code + ".TW"],
                "title": f"{COMPANIES[code]}：{subject}",
                "published_on": roc_date(spoken),
                "url": ANNOUNCEMENTS_PAGE,
                "text": row["說明"],
            }
        )
    return documents


def parse_briefs(raws, now=None):
    """Return one document per source article, keeping its newest edited version."""
    briefs = []
    for raw in raws:
        try:
            briefs.append(validate_brief(json.loads(raw), now))
        except (KeyError, TypeError, ValueError):
            print("WARNING: skipped a daily brief that fails validation", flush=True)
    if not briefs:
        raise ValueError("No valid daily brief")
    documents = {}
    for brief in sorted(briefs, key=lambda item: datetime.fromisoformat(item["generated_at"])):
        for article in brief["articles"]:
            title, summary, impact = (
                article[field]["zh-TW"] for field in ("title", "summary", "impact")
            )
            linked = {
                stock["symbol"]
                for stock in brief["watchlist"]
                if article["id"] in stock["article_ids"]
            }
            symbols = [
                code + ".TW"
                for code, name in COMPANIES.items()
                if code + ".TW" in linked or name in title + summary
            ]
            url = article["sources"][0]["url"]
            documents[url] = {
                "source_type": "news",
                "external_id": url,
                "symbols": symbols,
                "title": title,
                "published_on": date.fromisoformat(article["published_date"]),
                "url": url,
                "text": f"{summary}\n市場觀察（編輯推論）：{impact}",
            }
    return list(documents.values())


def parse_financials(raw):
    """Return year-to-date figures; every covered company must be present and complete."""
    statements = []
    for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
        code = row["公司代號"]
        if code not in COMPANIES:
            continue
        try:
            values = {name: str(Decimal(row[column])) for name, column in METRICS.items()}
        except InvalidOperation as exc:
            raise ValueError(f"Invalid income statement figure for {code}") from exc
        statements.append(
            {
                "symbol": code + ".TW",
                "fiscal_year": int(row["年度"]) + 1911,
                "quarter": int(row["季別"]),
                "year_to_date": values,
                "reported_on": roc_date(row["出表日期"]),
                "url": FINANCIALS_URL,
            }
        )
    if {item["symbol"] for item in statements} != {code + ".TW" for code in COMPANIES}:
        raise ValueError("Income statements are missing a covered company")
    return statements


def save_documents(connection, documents, now):
    """Insert new documents and replace changed ones; unchanged passages stay untouched."""
    changed = 0
    for item in documents:
        passages = split_passages(item["text"], item.get("passage_chars", PASSAGE_CHARS))
        if not passages:
            raise ValueError("Document without text")
        content = json.dumps([item["title"], item["symbols"], item["url"], passages])
        digest = hashlib.sha256(content.encode()).hexdigest()
        row = connection.execute(
            """INSERT INTO sp_research_documents AS d
                (source_type,external_id,symbols,title,published_on,url,content_hash,collected_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (source_type, external_id) DO UPDATE SET
                symbols=EXCLUDED.symbols, title=EXCLUDED.title,
                published_on=EXCLUDED.published_on, url=EXCLUDED.url,
                content_hash=EXCLUDED.content_hash, collected_at=EXCLUDED.collected_at
            WHERE d.content_hash <> EXCLUDED.content_hash
            RETURNING id""",
            (
                item["source_type"],
                item["external_id"],
                item["symbols"],
                item["title"],
                item["published_on"],
                item["url"],
                digest,
                now,
            ),
        ).fetchone()
        if row is None:
            continue
        changed += 1
        connection.execute("DELETE FROM sp_research_passages WHERE document_id=%s", (row["id"],))
        for position, passage in enumerate(passages):
            connection.execute(
                "INSERT INTO sp_research_passages VALUES (%s,%s,%s)",
                (row["id"], position, passage),
            )
    return changed


def save_financials(connection, statements, now):
    changed = 0
    for item in statements:
        changed += connection.execute(
            """INSERT INTO sp_income_statements AS s VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (symbol, fiscal_year, quarter) DO UPDATE SET
                year_to_date=EXCLUDED.year_to_date, reported_on=EXCLUDED.reported_on,
                url=EXCLUDED.url, collected_at=EXCLUDED.collected_at
            WHERE s.year_to_date <> EXCLUDED.year_to_date""",
            (
                item["symbol"],
                item["fiscal_year"],
                item["quarter"],
                Jsonb(item["year_to_date"]),
                item["reported_on"],
                item["url"],
                now,
            ),
        ).rowcount
    return changed


def download(url):
    """Fetch a public file, retrying rate limits, server errors and lost connections."""
    request = Request(url, headers={"User-Agent": "StockPredict/0.1"})
    for delay in (*RETRY_DELAYS, None):
        try:
            with urlopen(request, timeout=30) as response:
                raw = response.read(MAX_BYTES + 1)
            break
        except OSError as exc:
            refused = isinstance(exc, HTTPError) and exc.code != 429 and exc.code < 500
            if delay is None or refused:
                raise
        _sleep(delay)
    if len(raw) > MAX_BYTES:
        raise ValueError("Oversized upstream response")
    return raw


def outage_status(connection, source, now):
    """Tolerate an unreachable source for a week while its stored documents remain usable."""
    row = connection.execute(
        """INSERT INTO sp_research_outages AS o VALUES (%s,%s)
        ON CONFLICT (source) DO UPDATE SET started_at=o.started_at
        RETURNING started_at,
            EXISTS(SELECT 1 FROM sp_research_documents WHERE source_type='filing') AS stored""",
        (source, now),
    ).fetchone()
    tolerated = row["stored"] and now - row["started_at"] < OUTAGE_LIMIT
    return {
        "status": "warning" if tolerated else "failed",
        "unreachable_since": row["started_at"].astimezone(timezone.utc).isoformat(),
    }


def run(news_dir, now=None):
    """Collect each source on its own, so one failure never discards the others."""
    now = now or datetime.now(timezone.utc)
    sources = {
        "announcements": (
            lambda: parse_announcements(download(ANNOUNCEMENTS_URL)),
            save_documents,
        ),
        "news": (
            lambda: parse_briefs([path.read_bytes() for path in Path(news_dir).glob("*.json")]),
            save_documents,
        ),
        "delta_calls": (lambda: research_filings.delta_transcripts(download), save_documents),
        "financials": (lambda: parse_financials(download(FINANCIALS_URL)), save_financials),
    }
    with scoreboard.connect() as connection:
        initialize(connection)
        research_search.initialize(connection)
    report = {}
    for name, (collect, save) in sources.items():
        try:
            items = collect()
            with scoreboard.connect() as connection:
                changed = save(connection, items, now)
                connection.execute("DELETE FROM sp_research_outages WHERE source=%s", (name,))
            report[name] = {"status": "ok", "found": len(items), "changed": changed}
        except (OSError, KeyError, TypeError, ValueError, psycopg.Error) as exc:
            # Never print the exception text: database errors can carry connection details.
            report[name] = {"status": "failed", "error": type(exc).__name__}
            if isinstance(exc, HTTPError):
                report[name]["http_status"] = exc.code
            # Only a failed download is tolerated; a changed page or file needs a code fix.
            if name == "delta_calls" and isinstance(exc, OSError):
                try:
                    with scoreboard.connect() as connection:
                        report[name].update(outage_status(connection, name, now))
                except psycopg.Error:
                    pass  # The source stays reported as failed.
    try:
        indexed = research_search.index_passages(scoreboard.connect)
        report["index"] = {"status": "ok", "indexed": indexed}
    except gemini.GeminiError as exc:
        # Finished batches are saved; the next run continues with the rest.
        report["index"] = {"status": "failed", "error": exc.code}
    except psycopg.Error as exc:
        report["index"] = {"status": "failed", "error": type(exc).__name__}
    return report


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Collect research assistant source data")
    parser.add_argument("--news-dir", required=True, help="Directory of daily brief JSON files")
    report = run(parser.parse_args().news_dir)
    print(json.dumps(report, ensure_ascii=False))
    return 1 if any(item["status"] == "failed" for item in report.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
