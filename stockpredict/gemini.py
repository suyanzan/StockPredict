"""Small Gemini REST client. The key is read per call and never put in a URL or a log."""

import json
import os
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models/"
CHAT_MODEL = "gemini-3.5-flash-lite"
EMBEDDING_MODEL = "gemini-embedding-2"
EMBEDDING_SIZE = 768
_sleep = time.sleep


class GeminiError(Exception):
    """A failure with a stable code that is safe to print."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def chat_model():
    return os.getenv("GEMINI_CHAT_MODEL", "").strip() or CHAT_MODEL


def _post(model, method, body, *, timeout, delays):
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise GeminiError("not_configured")
    request = Request(
        f"{BASE_URL}{model}:{method}",
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json", "x-goog-api-key": key},
    )
    for delay in (*delays, None):
        try:
            with urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            retryable = exc.code == 429 or exc.code >= 500
            code = "rate_limited" if exc.code == 429 else f"http_{exc.code}"
            exc.close()
        except ValueError:
            retryable, code = False, "invalid_response"
        except OSError:
            retryable, code = True, "connection_failed"
        if delay is None or not retryable:
            raise GeminiError(code)
        _sleep(delay)


def _embed(texts, delays, timeout):
    body = {
        "requests": [
            {
                "model": f"models/{EMBEDDING_MODEL}",
                "content": {"parts": [{"text": text}]},
                "outputDimensionality": EMBEDDING_SIZE,
            }
            for text in texts
        ]
    }
    payload = _post(EMBEDDING_MODEL, "batchEmbedContents", body, timeout=timeout, delays=delays)
    try:
        vectors = [[float(value) for value in item["values"]] for item in payload["embeddings"]]
    except (KeyError, TypeError, ValueError) as exc:
        raise GeminiError("invalid_response") from exc
    if len(vectors) != len(texts) or any(len(vector) != EMBEDDING_SIZE for vector in vectors):
        raise GeminiError("invalid_response")
    return vectors


# This model takes the task as a text prefix instead of a parameter.
def embed_documents(documents, delays=(30, 60, 60)):
    """Embed (title, text) pairs."""
    return _embed([f"title: {title} | text: {text}" for title, text in documents], delays, 60)


def embed_query(question):
    # Without a retry, one overload makes a whole source look unavailable.
    return _embed([f"task: search result | query: {question}"], (1, 3), 10)[0]


def generate_calls(system, contents, functions, *, allowed=None, timeout=20, delays=(2, 5, 10)):
    """Make the model call at least one function. Returns its whole turn and the calls.

    The turn must be sent back unchanged, because it carries signatures the API checks.
    """
    config = {"mode": "ANY"}
    if allowed:
        config["allowedFunctionNames"] = allowed
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": contents,
        "tools": [{"functionDeclarations": functions}],
        "toolConfig": {"functionCallingConfig": config},
    }
    payload = _post(chat_model(), "generateContent", body, timeout=timeout, delays=delays)
    try:
        candidate = payload["candidates"][0]
        if candidate.get("finishReason") != "STOP":
            raise GeminiError("incomplete_response")
        turn = candidate["content"]
        calls = [part["functionCall"] for part in turn["parts"] if "functionCall" in part]
        if not calls or not all(isinstance(call["name"], str) for call in calls):
            raise GeminiError("invalid_response")
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise GeminiError("invalid_response") from exc
    return turn, calls
