# Adapter tests for AI recommendation with a fake LLM.

import json
import unittest
from unittest.mock import Mock, patch

from service.rag import ai_recommendation as rec


class AdapterTests(unittest.TestCase):

    @patch("service.rag.config.get_api_key",
           return_value="test-key")
    @patch("service.rag.llm_client.request_model")
    def test_existing_llm_transport(self, request, key):
        request.return_value = (
            json.dumps({
                "recommendations": [{
                    "title": "Test Work",
                    "content_type": "movie",
                    "release_year": 2000,
                    "reason": "관련 주제를 탐색할 수 있습니다.",
                }]
            }),
            "test-model",
            {"total_tokens": 100},
        )

        client = Mock()

        result = rec.generate_suggestions(
            {"current": "test"},
            client=client,
        )

        request.assert_called_once()
        self.assertEqual(len(result["suggestions"]), 1)
        self.assertEqual(result["model"], "test-model")
        self.assertEqual(result["usage"]["total_tokens"], 100)

    @patch("service.rag.config.get_api_key",
           return_value="test-key")
    @patch("service.rag.llm_client.request_model")
    def test_invalid_model_response(self, request, key):
        request.return_value = ("invalid", "test-model", {})

        with self.assertRaises(ValueError):
            rec.generate_suggestions(
                {"current": "test"},
                client=Mock(),
            )

    @patch("service.backend.content.search_contents")
    def test_catalogue_adapter(self, search):
        item = Mock()
        item.model_dump.return_value = {
            "content_key": "content:1",
            "title": "Test Work",
            "original_title": None,
            "content_type": "movie",
            "release_year": 2000,
        }

        search.return_value = Mock(
            items=[item], has_more=False
        )

        suggestion = rec.Suggestion(
            "Test Work", "movie", 2000, "추천 이유"
        )

        conn = Mock()

        result = rec.resolve_recommendation(
            [suggestion],
            lambda s: rec.lookup_catalogue(conn, s),
        )

        search.assert_called_once_with(
            conn,
            q="Test Work",
            content_type="movie",
            limit=50,
            offset=0,
        )

        self.assertEqual(
            result["content"]["content_key"],
            "content:1",
        )

    @patch("service.backend.content.search_contents")
    def test_incomplete_search_rejected(self, search):
        search.return_value = Mock(
            items=[Mock()], has_more=True
        )

        suggestion = rec.Suggestion(
            "Test Work", "movie", 2000, "추천 이유"
        )

        self.assertEqual(
            rec.lookup_catalogue(Mock(), suggestion),
            [],
        )


if __name__ == "__main__":
    unittest.main()
