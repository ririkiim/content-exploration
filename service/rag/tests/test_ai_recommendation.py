# Tests for AI recommendation parsing and resolution.

import json
import unittest

from service.rag import ai_recommendation as rec


def item(**changes):
    value = {
        "title": "Test Work",
        "content_type": "movie",
        "release_year": 2000,
        "reason": "관련 주제를 확장할 수 있는 작품입니다.",
    }
    value.update(changes)
    return value


def parse(*items):
    return rec.parse_suggestions(
        json.dumps({"recommendations": list(items)})
    )


def row(key="content:1", **changes):
    value = {
        "content_key": key,
        "title": "Test Work",
        "original_title": None,
        "content_type": "movie",
        "release_year": 2000,
    }
    value.update(changes)
    return value


class SurpriseTests(unittest.TestCase):

    def test_threshold(self):
        self.assertTrue(rec.should_offer(range(5)))
        self.assertFalse(rec.should_offer(range(6)))

    def test_zero_candidates(self):
        self.assertTrue(rec.should_offer([]))

    def test_duplicate_candidates(self):
        self.assertTrue(rec.should_offer(["a"] * 8))

    def test_valid_response(self):
        self.assertEqual(len(parse(item())), 1)

    def test_invalid_media(self):
        self.assertEqual(
            parse(item(content_type="invalid")), []
        )

    def test_invalid_year(self):
        self.assertEqual(
            parse(item(release_year=True)), []
        )

    def test_duplicate_suggestion(self):
        self.assertEqual(len(parse(item(), item())), 1)

    def test_duplicate_json_key(self):
        with self.assertRaises(ValueError):
            rec.parse_suggestions(
                '{"recommendations":[],"recommendations":[]}'
            )

    def test_too_many_suggestions(self):
        with self.assertRaises(ValueError):
            parse(item(), item(), item(), item())

    def test_valid_catalogue_match(self):
        result = rec.resolve_recommendation(
            parse(item()), lambda _: [row()]
        )
        self.assertEqual(result["source"], "ai")
        self.assertEqual(
            result["content"]["content_key"], "content:1"
        )
        self.assertTrue(result["start_new_exploration"])

    def test_missing_content(self):
        self.assertIsNone(
            rec.resolve_recommendation(
                parse(item()), lambda _: []
            )
        )

    def test_ambiguous_identity(self):
        self.assertIsNone(
            rec.resolve_recommendation(
                parse(item()),
                lambda _: [row(), row("content:2")],
            )
        )

    def test_excluded_content(self):
        self.assertIsNone(
            rec.resolve_recommendation(
                parse(item()),
                lambda _: [row()],
                excluded_keys=["content:1"],
            )
        )

    def test_wrong_year(self):
        self.assertIsNone(
            rec.resolve_recommendation(
                parse(item()),
                lambda _: [row(release_year=1999)],
            )
        )

    def test_fuzzy_match_rejected(self):
        self.assertIsNone(
            rec.resolve_recommendation(
                parse(item()),
                lambda _: [row(title="Test Work 2")],
            )
        )

    def test_original_title(self):
        self.assertIsNotNone(
            rec.resolve_recommendation(
                parse(item()),
                lambda _: [
                    row(
                        title="번역 제목",
                        original_title="Test Work",
                    )
                ],
            )
        )

    def test_alternative_suggestion(self):
        suggestions = parse(
            item(title="Missing"),
            item(),
        )

        result = rec.resolve_recommendation(
            suggestions,
            lambda s: [row()] if s.title == "Test Work" else [],
        )

        self.assertIsNotNone(result)

    def test_prompt(self):
        prompt = rec.build_prompt(
            {"current": "test"},
            ["history"],
        )
        self.assertIn("test", prompt)
        self.assertIn("history", prompt)


if __name__ == "__main__":
    unittest.main()
