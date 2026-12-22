from datetime import date

import pytest

from stockpredict import research_filings as filings

LINK = "https://filecenter.deltaww.com/IR/download/calendar/{}_Transcript.pdf"


class Page:
    def __init__(self, text):
        self.text = text

    def extract_text(self):
        return self.text


@pytest.fixture
def pdf(monkeypatch):
    def install(*pages):
        reader = type("Reader", (), {"pages": [Page(text) for text in pages]})
        monkeypatch.setattr(filings, "PdfReader", lambda stream: reader)

    return install


def source(*quarters):
    page = "".join(f'<a href="{LINK.format(q)}">x</a>' * 2 for q in quarters).encode()
    return lambda url: page if url == filings.DELTA_PAGE else url.encode()


def test_joined_letters_are_restored_without_touching_numbers(pdf):
    pdf(
        "OperaƟng proﬁt  aƩributable\n\n\uf0b7 34.1%",
        "ques\ufffdon a\ufffder pla\ufffdorm shi\ufffd 9\ufffd4",
    )
    assert filings.pdf_text(b"") == (
        "Operating profit attributable\n- 34.1%\nquestion after platform shift 9\ufffd4"
    )


def test_unreadable_pdf_is_a_value_error():
    with pytest.raises(ValueError):
        filings.pdf_text(b"<html>not a pdf</html>")


def test_newest_quarters_are_returned_once_each(pdf):
    pdf("Delta Electronics 3Q26 Earnings Conference\nOct 29, 2026, 3:00pm")
    found = filings.delta_transcripts(source("4Q25", "3Q26", "1Q26", "2Q26", "3Q25"))
    assert [item["external_id"][5:11] for item in found] == ["2026Q3", "2026Q2", "2026Q1", "2025Q4"]
    assert found[0]["url"] == LINK.format("3Q26")
    assert found[0]["published_on"] == date(2026, 10, 29)
    assert found[0]["symbols"] == ["2308.TW"]


def test_full_month_names_are_read(pdf):
    pdf("July 30, 2026, 3:00pm Taiwan Time")
    assert filings.delta_transcripts(source("2Q26"))[0]["published_on"] == date(2026, 7, 30)


def test_missing_links_or_date_are_errors(pdf):
    pdf("no date here")
    for download in (source(), source("3Q26")):
        with pytest.raises(ValueError):
            filings.delta_transcripts(download)
