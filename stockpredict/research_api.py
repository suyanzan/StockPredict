"""Public question endpoint with daily limits that keep usage inside the free tier."""

import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from stockpredict import gemini, research_answer, scoreboard
from stockpredict.community import _origin_check, _visitor

router = APIRouter(prefix="/api/research", tags=["Research"])
VISITOR_LIMIT = 5
SITE_LIMIT = 50


class QuestionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=1, max_length=research_answer.MAX_QUESTION)


def claim(connection, visitor, now):
    """Record one question if both limits allow it. The question text is never stored."""
    connection.execute("SELECT pg_advisory_xact_lock(78346023)")
    connection.execute("""
        CREATE TABLE IF NOT EXISTS sp_research_questions (
            id BIGSERIAL PRIMARY KEY,
            visitor_hash TEXT NOT NULL, asked_at TIMESTAMPTZ NOT NULL
        )
    """)
    midnight = now.astimezone(ZoneInfo("Asia/Taipei")).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    connection.execute(
        "DELETE FROM sp_research_questions WHERE asked_at < %s", (midnight - timedelta(days=1),)
    )
    used = connection.execute(
        """SELECT count(*) AS site, count(*) FILTER (WHERE visitor_hash = %s) AS visitor
        FROM sp_research_questions WHERE asked_at >= %s""",
        (visitor, midnight),
    ).fetchone()
    if used["visitor"] >= VISITOR_LIMIT:
        return "visitor_limit", 0
    if used["site"] >= SITE_LIMIT:
        return "site_limit", 0
    connection.execute(
        "INSERT INTO sp_research_questions(visitor_hash, asked_at) VALUES (%s, %s)",
        (visitor, now),
    )
    return None, VISITOR_LIMIT - used["visitor"] - 1


def _failure(status, reason, response):
    failure = JSONResponse(status_code=status, content={"reason": reason})
    # A returned response replaces the injected one, along with its visitor cookie.
    if cookie := response.headers.get("set-cookie"):
        failure.headers["set-cookie"] = cookie
    return failure


@router.get("/status")
def status():
    """Lets the page hide the assistant until the service has a key."""
    return {
        "enabled": bool(os.getenv("GEMINI_API_KEY", "").strip()),
        "daily_limit": VISITOR_LIMIT,
        "max_question": research_answer.MAX_QUESTION,
    }


@router.post("/questions")
def ask(body: QuestionInput, request: Request, response: Response):
    _origin_check(request)
    if not status()["enabled"]:
        return _failure(503, "not_configured", response)
    visitor = _visitor(request, response)
    try:
        with scoreboard.connect() as connection:
            refused, remaining = claim(connection, visitor, datetime.now(timezone.utc))
    except (RuntimeError, psycopg.Error):
        return _failure(503, "storage_unavailable", response)
    if refused:
        return _failure(429, refused, response)
    try:
        result = research_answer.answer(body.question)
    except gemini.GeminiError as exc:
        busy = exc.code in ("rate_limited", "http_503")
        return _failure(503, "busy" if busy else "model_unavailable", response)
    return {**result, "remaining": remaining}
