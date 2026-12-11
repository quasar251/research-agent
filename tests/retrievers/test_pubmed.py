"""``PubMedCentralSearch`` empty-result contract and full-text extraction.

* ``search()`` must never return ``None``: callers do ``len(search_results)``,
  and PubMed's E-utilities answer with ``esearchresult: null`` or a comma-joined
  ``idlist`` string often enough that both used to crash.
* Article titles are XML with inline markup (``<italic>``, ``<sup>``); a
  naive ``.string`` access returned only the first text node and truncated the
  title, so the whole element is read with ``itertext()``.
"""

from unittest.mock import MagicMock, patch

import pytest

from backend.retrievers.pubmed_central.pubmed_central import PubMedCentralSearch


class _Resp:
    def __init__(self, payload=None, text=""):
        self._payload = payload
        self.text = text

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


# --------------------------------------------------------------------------- #
# search() / _search_articles()
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("article_ids", [None, []])
def test_search_returns_list_when_no_article_ids(article_ids):
    s = PubMedCentralSearch("cancer")
    with patch.object(PubMedCentralSearch, "_search_articles", return_value=article_ids):
        out = s.search()
    assert out == []
    assert len(out) == 0  # would TypeError if None


@pytest.mark.parametrize(
    "esearchresult",
    [None, {"idlist": "1,2,3"}, {}, {"idlist": None}],
)
def test_malformed_esearchresult_returns_empty_list(esearchresult):
    s = PubMedCentralSearch("cancer")
    with patch(
        "backend.retrievers.pubmed_central.pubmed_central.requests.get",
        return_value=_Resp({"esearchresult": esearchresult}),
    ):
        assert s._search_articles(max_results=5) == []


# --------------------------------------------------------------------------- #
# _fetch_full_text()
# --------------------------------------------------------------------------- #

XML = """<?xml version='1.0'?>
<article>
  <front><article-meta>
    <title-group>
      <article-title>Cancer <italic>in vivo</italic> study</article-title>
    </title-group>
  </article-meta></front>
  <abstract><p>Abs</p></abstract>
  <body><p>Body</p></body>
</article>
"""


def test_title_includes_nested_tags():
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.text = XML

    with patch(
        "backend.retrievers.pubmed_central.pubmed_central.requests.get",
        return_value=resp,
    ):
        out = PubMedCentralSearch("q")._fetch_full_text("PMC1")

    assert out is not None
    assert "in vivo" in out["title"]
    assert out["title"].startswith("Cancer")