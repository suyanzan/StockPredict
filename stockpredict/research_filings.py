"""Collect earnings call documents that companies publish as PDF files."""

import io
import re
import unicodedata
from datetime import datetime

from pypdf import PdfReader
from pypdf.errors import PyPdfError

DELTA_PAGE = "https://www.deltaww.com/zh-TW/investors/analyst-meeting"
DELTA_TRANSCRIPT = re.compile(
    r"https://filecenter\.deltaww\.com/IR/download/calendar/([1-4])Q([0-9]{2})_Transcript\.pdf",
    re.IGNORECASE,
)
QUARTERS = 4
# English needs more characters than Chinese to carry one complete point.
PASSAGE_CHARS = 1200
# These fonts map joined letters to unrelated characters, for example "operaƟng".
LIGATURES = str.maketrans({"Ɵ": "ti", "Ʃ": "tt", "ƞ": "tf", "\uf0b7": "-"})
# Other files lose the letters completely, so the few words without "ti" are listed.
LOST = "\ufffd"
LOST_LETTERS = (
    (re.compile(f"(?<=[Aa]){LOST}(?=er)|(?<=[Ss]hi){LOST}"), "ft"),
    (re.compile(f"{LOST}(?=orm|olio|ul)"), "tf"),
    (re.compile(f"{LOST}(?=[a-z])|(?<=[a-z]){LOST}"), "ti"),
)


def pdf_text(raw):
    try:
        pages = [page.extract_text() for page in PdfReader(io.BytesIO(raw)).pages]
    except PyPdfError as exc:
        raise ValueError("Unreadable PDF") from exc
    text = unicodedata.normalize("NFKC", "\n".join(pages).translate(LIGATURES))
    for pattern, letters in LOST_LETTERS:
        text = pattern.sub(letters, text)
    return "\n".join(line for part in text.splitlines() if (line := " ".join(part.split())))


def delta_transcripts(download):
    """Return the English call summaries linked from Delta's investor page."""
    page = download(DELTA_PAGE).decode("utf-8")
    links = {(match[2], match[1]): match[0] for match in DELTA_TRANSCRIPT.finditer(page)}
    if not links:
        raise ValueError("No transcript links")
    documents = []
    for (year, quarter), url in sorted(links.items(), reverse=True)[:QUARTERS]:
        text = pdf_text(download(url))
        held = re.search(r"\b([A-Z][a-z]{2})[a-z]* ([0-9]{1,2}), (20[0-9]{2})\b", text)
        if held is None:
            raise ValueError("Transcript without a date")
        documents.append(
            {
                "source_type": "filing",
                "external_id": f"2308-20{year}Q{quarter}-transcript",
                "symbols": ["2308.TW"],
                "title": f"台達電 20{year} 年第 {quarter} 季法人說明會英文紀要",
                "published_on": datetime.strptime(" ".join(held.groups()), "%b %d %Y").date(),
                "url": url,
                "text": text,
                "passage_chars": PASSAGE_CHARS,
            }
        )
    return documents
