import os
import unittest
from unittest.mock import MagicMock, patch

from backend.retrievers.brave.brave import BraveSearch


class TestBraveSearch(unittest.TestCase):
    def test_missing_api_key_raises_clear_error(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(Exception, "BRAVE_API_KEY"):
                BraveSearch("test query")

    @patch("backend.retrievers.brave.brave.requests.get")
    def test_search_normalizes_results(self, mock_get):
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "web": {
                "results": [
                    {
                        "url": "https://example.com/one",
                        "title": "One",
                        "description": "First snippet",
                    },
                    {
                        "url": "https://example.com/two",
                        "title": "Two",
                        "description": "Second snippet",
                    },
                ]
            }
        }
        mock_get.return_value = mock_response

        with patch.dict(os.environ, {"BRAVE_API_KEY": "test-key"}):
            results = BraveSearch("test query").search(max_results=2)

        mock_get.assert_called_once_with(
            "https://api.search.brave.com/res/v1/web/search",
            headers={
                "X-Subscription-Token": "test-key",
                "Accept": "application/json",
                "Accept-Encoding": "gzip",
            },
            params={"q": "test query", "count": 2},
            timeout=20,
        )
        self.assertEqual(
            results,
            [
                {
                    "href": "https://example.com/one",
                    "title": "One",
                    "body": "First snippet",
                },
                {
                    "href": "https://example.com/two",
                    "title": "Two",
                    "body": "Second snippet",
                },
            ],
        )

    @patch("backend.retrievers.brave.brave.requests.get")
    def test_malformed_payloads_return_empty_or_skip_rows(self, mock_get):
        # ``web`` may be null, a non-dict, or hold a non-list ``results``; a
        # single bad row must not abort normalization of its siblings.
        cases = [
            ({"web": None}, []),
            ({"web": {"results": {"x": 1}}}, []),
            (
                {
                    "web": {
                        "results": [
                            {"title": "G", "url": "https://ok.example", "description": "d"},
                            "bad",
                            {"title": "n", "description": "d"},
                        ]
                    }
                },
                [{"title": "G", "href": "https://ok.example", "body": "d"}],
            ),
        ]

        for payload, expected in cases:
            mock_get.return_value = MagicMock(json=MagicMock(return_value=payload))
            with patch.dict(os.environ, {"BRAVE_API_KEY": "test-key"}):
                self.assertEqual(BraveSearch("q").search(max_results=5), expected)


if __name__ == "__main__":
    unittest.main()
