"""``OpenAlexSearch`` result normalization.

OpenAlex nests the PDF link two levels deep (``best_oa_location`` /
``primary_location``) and either level may come back as ``None``, a list or a
bare string. The retriever must fall back to the work's ``id`` instead of
raising ``AttributeError``, skip non-dict rows without aborting the batch, and
return ``[]`` on a non-dict payload or malformed JSON.
"""

from unittest.mock import MagicMock

import pytest

from backend.retrievers.openalex.openalex import OpenAlexSearch


# --------------------------------------------------------------------------- #
# _pick_href
# --------------------------------------------------------------------------- #

def test_pick_href_non_dict_locations_fall_back_to_id():
    href = OpenAlexSearch._pick_href(
        {
            "best_oa_location": "unexpected",
            "primary_location": [],
            "id": "https://openalex.org/W1",
        }
    )
    assert href == "https://openalex.org/W1"


def test_pick_href_prefers_pdf_when_dict():
    href = OpenAlexSearch._pick_href(
        {
            "best_oa_location": {"pdf_url": "https://example.com/a.pdf"},
            "id": "https://openalex.org/W1",
        }
    )
    assert href == "https://example.com/a.pdf"


# --------------------------------------------------------------------------- #
# search()
# --------------------------------------------------------------------------- #

@pytest.fixture
def http(monkeypatch):
    """Patch ``requests.get`` and hand back the mocked response object."""
    response = MagicMock()
    response.raise_for_status.return_value = None
    monkeypatch.setattr(
        "backend.retrievers.openalex.openalex.requests.get", lambda *a, **k: response
    )
    return response


def test_skips_non_dict_and_guards_abstract(http):
    http.json.return_value = {
        "results": [
            {
                "title": "Paper",
                "id": "https://openalex.org/W1",
                "abstract_inverted_index": {"hello": [0], "world": [1]},
                "best_oa_location": {},
                "primary_location": {},
            },
            "bad",
            {
                "title": "Broken abstract",
                "id": "https://openalex.org/W2",
                "abstract_inverted_index": "not-a-dict",
                "best_oa_location": {},
                "primary_location": {},
            },
        ]
    }
    out = OpenAlexSearch("q").search()
    assert out[0]["href"] == "https://openalex.org/W1"
    assert out[0]["body"] == "hello world"
    assert out[1]["href"] == "https://openalex.org/W2"
    assert out[1]["body"] == "Abstract not available"


def test_list_best_oa_location_falls_back_to_id(http):
    """A non-dict location envelope must not AttributeError."""
    http.json.return_value = {
        "results": [
            {
                "title": "Odd OA",
                "id": "https://openalex.org/W3",
                "abstract_inverted_index": None,
                "best_oa_location": [{"pdf_url": "https://example.com/x.pdf"}],
                "primary_location": "not-a-dict",
            }
        ]
    }
    out = OpenAlexSearch("q").search()
    assert len(out) == 1
    assert out[0]["href"] == "https://openalex.org/W3"


def test_non_dict_payload_returns_empty(http):
    http.json.return_value = ["nope"]
    assert OpenAlexSearch("q").search() == []


def test_malformed_json_returns_empty(http):
    http.json.side_effect = ValueError("invalid json")
    assert OpenAlexSearch("q").search() == []