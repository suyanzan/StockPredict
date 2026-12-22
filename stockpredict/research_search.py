"""Hybrid passage search: vectors for meaning, keywords for exact names and codes."""

import re

from stockpredict import gemini

BATCH_SIZE = 20
CANDIDATES = 20
RRF_K = 60


def initialize(connection):
    connection.execute("SELECT pg_advisory_xact_lock(78346022)")
    connection.execute(f"""
        CREATE EXTENSION IF NOT EXISTS vector;
        ALTER TABLE sp_research_passages
            ADD COLUMN IF NOT EXISTS tokens TEXT[],
            ADD COLUMN IF NOT EXISTS embedding vector({gemini.EMBEDDING_SIZE}),
            ADD COLUMN IF NOT EXISTS embedding_model TEXT;
        CREATE INDEX IF NOT EXISTS sp_research_passages_tokens
            ON sp_research_passages USING GIN (tokens);
    """)


def tokenize(text):
    """Latin words and numbers whole; Chinese as overlapping pairs, needing no dictionary."""
    tokens = set()
    for run in re.findall(r"[a-z0-9]+(?:\.[0-9]+)?|[\u4e00-\u9fff]+", text.lower()):
        if "\u4e00" <= run[0] <= "\u9fff" and len(run) > 1:
            tokens.update(run[i : i + 2] for i in range(len(run) - 1))
        else:
            tokens.add(run)
    return sorted(tokens)


def _vector(values):
    return "[" + ",".join(map(repr, values)) + "]"


def index_passages(connect):
    """Index passages that are new, changed or from another model; commit per batch."""
    indexed = 0
    while True:
        with connect() as connection:
            rows = connection.execute(
                """SELECT p.document_id, p.position, p.content, d.title
                FROM sp_research_passages p JOIN sp_research_documents d ON d.id = p.document_id
                WHERE p.tokens IS NULL OR p.embedding IS NULL
                    OR p.embedding_model IS DISTINCT FROM %s
                ORDER BY p.document_id, p.position LIMIT %s""",
                (gemini.EMBEDDING_MODEL, BATCH_SIZE),
            ).fetchall()
        if not rows:
            return indexed
        vectors = gemini.embed_documents([(row["title"], row["content"]) for row in rows])
        with connect() as connection:
            for row, vector in zip(rows, vectors, strict=True):
                connection.execute(
                    """UPDATE sp_research_passages
                    SET tokens=%s, embedding=%s::vector, embedding_model=%s
                    WHERE document_id=%s AND position=%s AND content=%s""",
                    (
                        tokenize(row["title"] + "\n" + row["content"]),
                        _vector(vector),
                        gemini.EMBEDDING_MODEL,
                        row["document_id"],
                        row["position"],
                        row["content"],
                    ),
                )
        indexed += len(rows)


def search(connection, question, query_vector, *, symbol=None, limit=6):
    """Merge both rankings by reciprocal rank, so their unlike scores never need scaling.

    A passage's keyword score sums the rarity of each query token it contains.
    Without a query vector, only the keyword ranking is used.
    """
    return connection.execute(
        """
        WITH scope AS (
            SELECT p.document_id, p.position, p.tokens, p.embedding
            FROM sp_research_passages p JOIN sp_research_documents d ON d.id = p.document_id
            WHERE p.embedding_model = %(model)s
                AND (%(symbol)s::text IS NULL OR %(symbol)s = ANY(d.symbols))
        ), semantic AS (
            SELECT document_id, position, row_number() OVER (ORDER BY distance) AS rank
            FROM (
                SELECT document_id, position, embedding <=> %(vector)s::vector AS distance
                FROM scope WHERE %(vector)s::vector IS NOT NULL
                ORDER BY distance, document_id, position LIMIT %(candidates)s
            ) nearest
        ), matches AS (
            SELECT s.document_id, s.position, q.token
            FROM scope s JOIN unnest(%(tokens)s::text[]) AS q(token) ON q.token = ANY(s.tokens)
        ), rarity AS (
            SELECT token, ln(1 + (SELECT count(*) FROM scope)::float / count(*)) AS weight
            FROM matches GROUP BY token
        ), keyword AS (
            SELECT document_id, position,
                row_number() OVER (ORDER BY sum(weight) DESC, document_id, position) AS rank
            FROM matches JOIN rarity USING (token)
            GROUP BY document_id, position ORDER BY rank LIMIT %(candidates)s
        ), merged AS (
            SELECT document_id, position, sum(1.0 / (%(k)s + rank)) AS score
            FROM (SELECT * FROM semantic UNION ALL SELECT * FROM keyword) ranked
            GROUP BY document_id, position
        )
        SELECT d.title, d.source_type, d.symbols, d.published_on, d.url, p.content
        FROM merged m
        JOIN sp_research_passages p USING (document_id, position)
        JOIN sp_research_documents d ON d.id = m.document_id
        ORDER BY m.score DESC, d.published_on DESC, m.document_id, m.position
        LIMIT %(limit)s
        """,
        {
            "model": gemini.EMBEDDING_MODEL,
            "symbol": symbol,
            "vector": None if query_vector is None else _vector(query_vector),
            "tokens": tokenize(question),
            "candidates": CANDIDATES,
            "k": RRF_K,
            "limit": limit,
        },
    ).fetchall()
