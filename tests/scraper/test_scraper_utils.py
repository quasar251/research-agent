"""``backend/scraper/utils.py`` -- page-text extraction and image dimensions.

Two helpers that every scraper backend shares:

* ``get_text_from_soup`` must keep inline markup on one line, preserve ``<pre>``
  breaks, drop script/style/comment text, and stay linear on deeply nested
  markup.
* ``parse_dimension`` runs on every ``<img width|height>``: valid HTML carries
  ``"100%"``, ``"auto"``, ``"50em"`` and even ``None`` there. Non-numeric input
  must yield ``None`` quietly -- it used to ``print`` one error line per value
  and pollute application output.
"""

import importlib.util
import io
import contextlib
import logging
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

_UTILS_PATH = Path(__file__).resolve().parents[2] / "backend" / "scraper" / "utils.py"


@pytest.fixture(scope="module")
def su():
    spec = importlib.util.spec_from_file_location("scraper_utils_under_test", _UTILS_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# get_text_from_soup
# --------------------------------------------------------------------------- #

def _scraped_text(su, markup: str) -> str:
    """Run markup through the same steps as the BeautifulSoup scraper."""
    return su.get_text_from_soup(su.clean_soup(BeautifulSoup(markup, "lxml")))


def test_none_soup(su):
    assert su.get_text_from_soup(None) == ""


def test_inline_elements_stay_in_their_line(su):
    markup = (
        "<h1>Setup</h1>"
        '<p>Read the <a href="/docs">setup guide</a> before you start. It is un<b>believ</b>able.</p>'
        "<p>Do <em>not</em> delete the <code>data</code> folder.</p>"
        "<p>Wrapped\nsource line</p>"
        "<ul><li>Alpha <b>one</b></li><li>Beta</li></ul>"
        "<table><tr><td>Apple <i>red</i></td><td>3</td></tr></table>"
        "<p>Line one<br>Line two</p>"
        "<div><button>Save</button><button>Cancel</button></div>"
    )
    assert _scraped_text(su, markup).split("\n") == [
        "Setup",
        "Read the setup guide before you start. It is unbelievable.",
        "Do not delete the data folder.",
        "Wrapped source line",
        "Alpha one",
        "Beta",
        "Apple red",
        "3",
        "Line one",
        "Line two",
        "Save Cancel",
    ]


def test_preformatted_text_keeps_its_line_breaks(su):
    markup = "<p>Example:</p><pre>first line\nsecond line</pre><p>Done.</p>"
    assert _scraped_text(su, markup) == "Example:\nfirst line\nsecond line\nDone."


def test_script_style_and_comment_text_is_not_page_text(su):
    markup = "<p>Visible</p><script>var hidden = 1;</script><style>p { color: red; }</style><!-- note -->"
    assert su.get_text_from_soup(BeautifulSoup(markup, "lxml")) == "Visible"


def test_deeply_nested_markup_is_extracted(su):
    markup = "<div>" * 5000 + "deep" + "</div>" * 5000
    assert su.get_text_from_soup(BeautifulSoup(markup, "html.parser")) == "deep"


# --------------------------------------------------------------------------- #
# parse_dimension
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize(
    "value, expected",
    [("100", 100), ("10px", 10), ("409.12", 409), (80, 80)],
)
def test_parse_dimension_reads_numbers(su, value, expected):
    assert su.parse_dimension(value) == expected


@pytest.mark.parametrize("value", ["100%", "auto", "", "50em", None])
def test_parse_dimension_returns_none_for_non_numeric(su, value):
    assert su.parse_dimension(value) is None


def test_parse_dimension_does_not_write_to_stdout(su):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        for value in ("100%", "auto", "50em"):
            su.parse_dimension(value)
    assert buf.getvalue() == ""


def test_parse_dimension_logs_at_debug(su, caplog):
    # ``logging.debug`` writes to the root logger; caplog watches it.
    with caplog.at_level(logging.DEBUG):
        su.parse_dimension("100%")
    assert any("100%" in message for message in caplog.messages)