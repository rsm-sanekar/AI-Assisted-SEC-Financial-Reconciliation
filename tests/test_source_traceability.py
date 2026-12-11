from pathlib import Path

from src.extraction.filing_parser import chunk_text, html_to_text, quote_in_text

HTML = (Path(__file__).parent / "fixtures" / "sample_10k.htm").read_text()


def test_tables_flattened_with_pipes():
    text = html_to_text(HTML)
    assert "Total revenues | 97,690 | 96,773" in text
    assert "(in millions)" in text


def test_quote_must_exist_in_filing():
    text = html_to_text(HTML)
    assert quote_in_text("Net income | 7,130 | 14,997", text)
    assert quote_in_text("  net   income | 7,130 | 14,997 ", text)  # whitespace/case tolerant
    assert not quote_in_text("Net income | 9,999", text)
    assert not quote_in_text("", text)


def test_chunks_overlap_and_cover_text():
    text = "x" * 13000
    chunks = chunk_text(text, size=6000, overlap=500)
    assert chunks[0]["char_end"] - chunks[1]["char_start"] == 500
    assert chunks[-1]["char_end"] == len(text)


def test_closing_parenthesis_in_its_own_cell_is_kept():
    from src.extraction.filing_parser import clean_cells, html_to_text
    # Microsoft-style table: the ')' of a negative number sits in a separate cell
    assert clean_cells(["Additions to property and equipment", "$", "( 115,948", ")", "( 64,551", ")"]) == \
        ["Additions to property and equipment", "( 115,948 )", "( 64,551 )"]
    assert clean_cells(["Margin", "12.5", "%"]) == ["Margin", "12.5 %"]
    html = "<table><tr><td>Net change</td><td>$</td><td>(9,307</td><td>)</td></tr></table>"
    assert "Net change | (9,307 )" in html_to_text(html)
