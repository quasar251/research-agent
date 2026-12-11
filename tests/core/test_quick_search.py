"""``Researcher.quick_search``: single-retriever path, all-retriever merge,
de-duplication by URL, per-retriever failure tolerance and the aggregated
summary prompt.

Offline: the HTTP search call and the LLM are both mocked.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.agent import Researcher


class TestQuickSearch(unittest.TestCase):
    @staticmethod
    def _researcher(retrievers):
        researcher = Researcher(query="test query")
        researcher.retrievers = retrievers
        return researcher

    @patch('backend.agent.get_search_results', new_callable=AsyncMock)
    @patch('backend.agent.create_chat_completion', new_callable=AsyncMock)
    @patch('langchain_openai.OpenAIEmbeddings')
    def test_quick_search_no_summary(self, mock_embeddings, mock_create_chat, mock_search):
        # Setup mocks
        mock_search.return_value = [{'title': 'Test Result', 'content': 'Content', 'url': 'http://test.com'}]

        # Initialize researcher with dummy config to avoid API key issues
        researcher = Researcher(query="test query")

        # Run quick_search without summary
        results = asyncio.run(researcher.quick_search("test query", aggregated_summary=False))

        # Verify
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['title'], 'Test Result')
        mock_create_chat.assert_not_called()

    @patch('backend.agent.get_search_results', new_callable=AsyncMock)
    @patch('backend.agent.create_chat_completion', new_callable=AsyncMock)
    @patch('langchain_openai.OpenAIEmbeddings')
    def test_quick_search_with_summary(self, mock_embeddings, mock_create_chat, mock_search):
        # Setup mocks
        mock_search.return_value = [{'title': 'Test Result', 'content': 'Content', 'url': 'http://test.com'}]
        mock_create_chat.return_value = "This is a summary."

        # Initialize researcher
        researcher = Researcher(query="test query")

        # Run quick_search with summary
        summary = asyncio.run(researcher.quick_search("test query", aggregated_summary=True))

        # Verify
        self.assertEqual(summary, "This is a summary.")
        mock_create_chat.assert_called_once()

    @patch('backend.agent.get_search_results', new_callable=AsyncMock)
    @patch('langchain_openai.OpenAIEmbeddings')
    def test_quick_search_all_retrievers_merges_and_dedups(self, mock_embeddings, mock_search):
        # Two retrievers return overlapping results; the shared URL should appear once.
        mock_search.side_effect = [
            [
                {'title': 'A', 'body': 'a', 'href': 'http://dup.com'},
                {'title': 'B', 'body': 'b', 'href': 'http://b.com'},
            ],
            [
                {'title': 'A dup', 'body': 'a2', 'href': 'http://dup.com'},
                {'title': 'C', 'body': 'c', 'href': 'http://c.com'},
            ],
        ]

        # Force two retrievers regardless of env configuration.
        researcher = self._researcher([MagicMock(__name__='R1'), MagicMock(__name__='R2')])

        results = asyncio.run(
            researcher.quick_search("test query", all_retrievers=True)
        )

        self.assertEqual(mock_search.await_count, 2)
        hrefs = [r.get('href') for r in results]
        self.assertEqual(hrefs.count('http://dup.com'), 1)
        self.assertEqual(len(results), 3)

    @patch('backend.agent.get_search_results', new_callable=AsyncMock)
    @patch('langchain_openai.OpenAIEmbeddings')
    def test_quick_search_all_retrievers_skips_failing_retriever(self, mock_embeddings, mock_search):
        # One retriever raises; results from the healthy one are still returned.
        mock_search.side_effect = [
            RuntimeError("provider down"),
            [{'title': 'B', 'body': 'b', 'href': 'http://b.com'}],
        ]

        researcher = self._researcher([MagicMock(__name__='R1'), MagicMock(__name__='R2')])

        results = asyncio.run(
            researcher.quick_search("test query", all_retrievers=True)
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['href'], 'http://b.com')

    @patch('backend.agent.get_search_results', new_callable=AsyncMock)
    @patch('langchain_openai.OpenAIEmbeddings')
    def test_quick_search_single_retriever_ignores_all_flag(self, mock_embeddings, mock_search):
        # With only one retriever, all_retrievers=True falls back to the primary path.
        mock_search.return_value = [{'title': 'Test', 'body': 'x', 'href': 'http://test.com'}]

        researcher = self._researcher([MagicMock(__name__='R1')])

        results = asyncio.run(
            researcher.quick_search("test query", all_retrievers=True)
        )

        self.assertEqual(mock_search.await_count, 1)
        self.assertEqual(len(results), 1)

    @patch('backend.agent.get_search_results', new_callable=AsyncMock)
    @patch('backend.agent.create_chat_completion', new_callable=AsyncMock)
    @patch('langchain_openai.OpenAIEmbeddings')
    def test_summary_prompt_carries_real_retriever_fields(
        self, _mock_embeddings, mock_create_chat, mock_search
    ):
        # Regression: the summary context used result.get('content')/('url'),
        # while every retriever emits href/body -- so the LLM was handed
        # "[1] :  ()" and summarized nothing.
        mock_search.return_value = [
            {"href": "https://example.com/a", "body": "Alpha finding about rust."},
            {"href": "https://example.com/b", "body": "Beta finding about async."},
        ]
        mock_create_chat.return_value = "summary"

        researcher = Researcher(query="rust async")
        captured = {}

        def fake_quick_prompt(query, context):
            captured["context"] = context
            return f"PROMPT for {query}\n{context}"

        researcher.prompt_family.generate_quick_summary_prompt = fake_quick_prompt

        result = asyncio.run(
            researcher.quick_search("rust async", aggregated_summary=True)
        )

        self.assertEqual(result, "summary")
        ctx = captured["context"]
        self.assertIn("Alpha finding about rust.", ctx)
        self.assertIn("Beta finding about async.", ctx)
        self.assertIn("https://example.com/a", ctx)
        self.assertIn("https://example.com/b", ctx)


if __name__ == '__main__':
    unittest.main()
