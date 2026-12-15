# Tests for the AI recommendation API.

import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.backend import ai_recommendation as api
from service.backend.exploration import ExploreRequest


class RecommendationAPITests(unittest.TestCase):

    def setUp(self):
        app = FastAPI()
        app.include_router(api.router)

        self.client = TestClient(app)
        self.payload = {"path": ["content:1"]}

        api.cache.clear()
        api.request_times.clear()

    @patch.object(api, "enabled", return_value=False)
    def test_disabled(self, enabled):
        response = self.client.post(
            "/api/ai-recommendation",
            json=self.payload,
        )

        self.assertEqual(response.status_code, 503)

    @patch.object(api, "enabled", return_value=True)
    @patch.object(api, "recommend")
    def test_endpoint(self, recommend, enabled):
        recommend.return_value = {
            "status": "ok",
            "recommendation": {
                "source": "ai",
            },
        }

        response = self.client.post(
            "/api/ai-recommendation",
            json=self.payload,
        )

        self.assertEqual(response.status_code, 200)
        recommend.assert_called_once()

    @patch.object(api, "enabled", return_value=True)
    def test_invalid_path(self, enabled):
        response = self.client.post(
            "/api/ai-recommendation",
            json={"path": []},
        )

        self.assertEqual(response.status_code, 422)

    @patch.object(api, "enabled", return_value=True)
    @patch.object(api, "recommend")
    def test_rate_limit(self, recommend, enabled):
        recommend.return_value = {"status": "ok"}

        for _ in range(api.MAX_REQUESTS_PER_MINUTE):
            response = self.client.post(
                "/api/ai-recommendation",
                json=self.payload,
            )

            self.assertEqual(response.status_code, 200)

        response = self.client.post(
            "/api/ai-recommendation",
            json=self.payload,
        )

        self.assertEqual(response.status_code, 429)

    @patch.object(api.rec, "generate_suggestions")
    @patch.object(api, "explore")
    def test_not_offered(self, explore, generate):
        explore.return_value = Mock(
            terminal_reason=None,
            eligible_candidate_count=6,
            candidates=[
                {"node": {"key": f"content:{i}"}}
                for i in range(2, 8)
            ],
        )

        result = api.recommend(
            ExploreRequest(**self.payload),
            Mock(),
        )

        self.assertEqual(result["status"], "not_offered")
        generate.assert_not_called()

    @patch.object(api, "resolve_from_db")
    @patch.object(api.rec, "generate_suggestions")
    @patch.object(api, "load_context")
    @patch.object(api, "explore")
    def test_cache_and_revalidation(
        self, explore, context, generate, resolve
    ):
        explore.return_value = Mock(
            path=["content:1"],
            visited_node_keys=["content:1", "content:2"],
            candidates=[
                {"node": {"key": "content:3"}}
            ],
            personalized=False,
            eligible_candidate_count=1,
            terminal_reason=None,
        )

        context.return_value = {"current": "Test Work"}

        generate.return_value = {
            "suggestions": [],
            "model": "test",
        }

        resolve.return_value = {
            "source": "ai",
            "content": {"content_key": "content:4"},
        }

        payload = ExploreRequest(**self.payload)

        first = api.recommend(payload, Mock())
        second = api.recommend(payload, Mock())

        self.assertEqual(first["status"], "ok")
        self.assertFalse(first["cache_hit"])
        self.assertTrue(second["cache_hit"])

        generate.assert_called_once()
        self.assertEqual(resolve.call_count, 2)

        excluded = resolve.call_args.args[2]

        self.assertEqual(
            excluded,
            {"content:1", "content:2", "content:3"},
        )


if __name__ == "__main__":
    unittest.main()
