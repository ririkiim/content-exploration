"""
Backend integration regression test.

Run:
    python -X utf8 -m service.backend.test_integration

Requirements:
    - Running local FastAPI server
    - Integrated PostgreSQL database
    - Existing personalization test user

No database writes.
"""

import argparse
import math
import sys

from time import perf_counter

import httpx


# =========================================================
# 1. Test configuration
# =========================================================

BASE_URL = "http://127.0.0.1:8000"

MOVIE_ID = 49640
BOOK_ID = 86292

MOVIE_KEY = f"content:{MOVIE_ID}"
BOOK_KEY = f"content:{BOOK_ID}"

AUTHOR_KEY = "entity:120"
AUTHOR_ALIAS_KEY = "entity:23966"
WORK_KEY = "entity:54793"

USER_KEY = "personalization_test_01"

MAX_POOL = 6
MAX_FINAL = 3

TIMEOUT_SECONDS = 45.0


# =========================================================
# 2. Test runner
# =========================================================

class TestRunner:

    def __init__(self, client, user_key):

        self.client = client
        self.user_key = user_key

        self.results = []
        self.state = {}

        self.http_requests = 0
        self.reported_llm_calls = 0

    def request(
        self,
        method,
        path,
        expected_status=200,
        **kwargs,
    ):

        self.http_requests += 1

        response = self.client.request(
            method,
            path,
            **kwargs,
        )

        assert response.status_code == expected_status, (
            f"{method} {path}: "
            f"expected={expected_status}, "
            f"actual={response.status_code}, "
            f"body={response.text[:500]}"
        )

        return response.json()

    def run(self, name, test):

        started = perf_counter()

        try:

            test()

            status = "PASS"
            error = None

        except Exception as exc:

            status = "FAIL"
            error = f"{type(exc).__name__}: {exc}"

        elapsed = perf_counter() - started

        self.results.append({
            "name": name,
            "status": status,
            "elapsed": elapsed,
            "error": error,
        })

        print(f"[{status}] {name} ({elapsed:.4f}s)")

        if error:
            print(f"       {error}")

    def explore(
        self,
        path,
        user_key=None,
        expected_status=200,
        visited_node_keys=None,
    ):

        payload = {"path": path}
        if visited_node_keys is not None:
            payload["visited_node_keys"] = visited_node_keys

        if user_key is not None:
            payload["external_user_key"] = user_key

        return self.request(
            "POST",
            "/api/explore",
            expected_status=expected_status,
            json=payload,
        )

    def explain(
        self,
        path,
        candidate_keys,
        mode="auto",
        expected_status=200,
    ):

        result = self.request(
            "POST",
            "/api/explain",
            expected_status=expected_status,
            json={
                "path": path,
                "candidate_keys": candidate_keys,
                "mode": mode,
            },
        )

        if expected_status == 200:

            calls = result["metrics"]["api_calls"]

            self.reported_llm_calls += calls

            assert calls == 0, (
                f"Unexpected LLM calls: {calls}"
            )

        return result

    def summary(self, elapsed):

        passed = sum(
            r["status"] == "PASS"
            for r in self.results
        )

        total = len(self.results)
        failed = total - passed

        print("\n========== SUMMARY ==========")
        print(f"Passed             : {passed}/{total}")
        print(f"Failed             : {failed}")
        print(f"HTTP requests      : {self.http_requests}")
        print(f"Reported LLM calls : {self.reported_llm_calls}")
        print(f"Total elapsed      : {elapsed:.4f}s")

        if failed:

            print("\n========== FAILURES ==========")

            for result in self.results:

                if result["status"] == "FAIL":

                    print(f"- {result['name']}")
                    print(f"  {result['error']}")

        else:

            print("\n[PASS] Integration regression completed")

        return failed == 0


# =========================================================
# 3. Shared response validation
# =========================================================

def candidate_keys(result):

    return [
        candidate["node"]["key"]
        for candidate in result["candidates"]
    ]


def validate_exploration(result, expected_path):

    assert result["path"] == expected_path

    assert result["current_key"] == expected_path[-1]

    assert result["current_depth"] == len(expected_path) - 1

    assert result["max_hops"] == 10

    candidates = result["candidates"]

    assert result["candidate_count"] == len(candidates)

    assert 0 <= len(candidates) <= MAX_FINAL

    assert len(candidates) <= result["pool_count"] <= MAX_POOL

    keys = candidate_keys(result)

    assert len(keys) == len(set(keys)), (
        "Duplicate candidate keys"
    )

    assert not set(keys).intersection(expected_path), (
        "Previously visited node returned"
    )

    for candidate in candidates:

        node = candidate["node"]
        score = candidate["score"]

        assert candidate["depth"] == len(expected_path)
        assert candidate["terminal_reason"] != "hop_limit"
        assert candidate["relations"]
        for relation in candidate["relations"]:
            assert relation["role_label"]
            assert relation["edge_refs"]
        assert node["key"]
        assert node["label"]

        assert node["kind"] in {"content", "entity"}

        assert math.isfinite(float(score["base"]))
        assert math.isfinite(float(score["ranking"]))
        assert math.isfinite(float(score["final"]))

        assert 0 <= score["base"] <= 1
        assert 0 <= score["final"] <= 1

        if node["kind"] == "content":

            assert node["content_type"] in {
                "movie", "tv", "book"
            }

            assert node["display_title"]

            assert node["label"] == node["display_title"]

    return keys


def validate_explanations(result, path, expected_keys):

    assert result["path"] == path

    assert result["current_key"] == path[-1]

    assert result["generation_source"] == "rule_based"

    assert result["metrics"]["api_calls"] == 0

    items = result["explanations"]

    assert len(items) == len(expected_keys)

    actual_keys = [
        item["candidate_key"]
        for item in items
    ]

    assert actual_keys == expected_keys

    for item in items:

        text = item["explanation"]

        assert isinstance(text, str)
        assert text.strip()
        assert len(text) <= 200

        assert item["generation_source"] == "rule_based"

        assert item["facts"], (
            "Missing relation facts"
        )

        assert isinstance(item["evidence"], list)

        for forbidden in ("판본", "ISBN", "isbn"):

            assert forbidden not in text, (
                f"Internal bibliographic term: {text}"
            )

    return items


# =========================================================
# 4. Health and content tests
# =========================================================

def test_health(runner):

    for path in ("/api/health", "/api/health/db"):

        result = runner.request("GET", path)

        assert result["status"] == "ok"


def test_search(runner):

    result = runner.request(
        "GET",
        "/api/contents/search",
        params={
            "q": "채식주의자",
            "content_type": "book",
            "limit": 20,
        },
    )

    items = result["items"]

    assert items, "No search results"

    assert all(
        item["content_type"] == "book"
        for item in items
    )

    matched = next(
        (
            item for item in items
            if item["content_id"] == BOOK_ID
        ),
        None,
    )

    assert matched is not None, (
        "Expected book missing from search results"
    )

    assert matched["title"] == "채식주의자 :한강 장편소설"

    assert matched["display_title"] == "채식주의자"

    runner.state["search_book"] = matched


def test_content_detail(runner):

    book = runner.request(
        "GET",
        f"/api/contents/{BOOK_ID}",
    )

    movie = runner.request(
        "GET",
        f"/api/contents/{MOVIE_ID}",
    )

    assert book["content_id"] == BOOK_ID
    assert book["content_type"] == "book"

    assert book["title"] == "채식주의자 :한강 장편소설"
    assert book["display_title"] == "채식주의자"

    assert movie["content_id"] == MOVIE_ID
    assert movie["content_type"] == "movie"

    assert movie["display_title"] == movie["title"]

    for item in (book, movie):

        assert "overview" in item
        assert "image_url" in item
        assert "has_overview" in item

    runner.state["book"] = book
    runner.state["movie"] = movie


# =========================================================
# 5. Exploration tests
# =========================================================

def test_forward(runner):

    path = [MOVIE_KEY]

    result = runner.explore(path)

    keys = validate_exploration(result, path)

    assert keys, "No forward candidates"

    assert AUTHOR_KEY in keys
    assert BOOK_KEY in keys

    assert result["personalized"] is False

    runner.state["forward"] = result


def test_reverse(runner):

    path = [MOVIE_KEY, AUTHOR_KEY]

    result = runner.explore(path)

    keys = validate_exploration(result, path)

    assert keys, "No reverse candidates"

    assert MOVIE_KEY not in keys

    assert all(
        c["node"]["kind"] == "content"
        for c in result["candidates"]
    )

    runner.state["reverse"] = result


def test_canonical(runner):

    root = runner.explore([AUTHOR_KEY])

    alias = runner.explore([AUTHOR_ALIAS_KEY])

    root_keys = validate_exploration(
        root,
        [AUTHOR_KEY],
    )

    alias_keys = validate_exploration(
        alias,
        [AUTHOR_KEY],
    )

    assert root_keys == alias_keys

    for a, b in zip(
        root["candidates"],
        alias["candidates"],
    ):

        assert math.isclose(
            a["score"]["base"],
            b["score"]["base"],
            abs_tol=1e-9,
        )

    runner.state["anonymous_author"] = root


def test_personalization(runner):

    anonymous = runner.state["anonymous_author"]

    personalized = runner.explore(
        [AUTHOR_KEY],
        user_key=runner.user_key,
    )

    validate_exploration(
        personalized,
        [AUTHOR_KEY],
    )

    assert personalized["personalized"] is True

    assert personalized["candidates"]

    assert (
        personalized["pool_count"]
        == anonymous["pool_count"]
    ), "Personalization changed retrieval pool size"

    anonymous_scores = {
        c["node"]["key"]: c["score"]["base"]
        for c in anonymous["candidates"]
    }

    changed = False

    for candidate in personalized["candidates"]:

        key = candidate["node"]["key"]
        score = candidate["score"]

        if key in anonymous_scores:

            assert math.isclose(
                score["base"],
                anonymous_scores[key],
                abs_tol=1e-9,
            ), f"Base score changed: {key}"

        if not math.isclose(
            score["ranking"],
            score["base"],
            abs_tol=1e-9,
        ):

            changed = True

    assert changed, (
        "No effective personalization signal. "
        "Check existing test-user preferences."
    )

    runner.state["personalized"] = personalized


def test_unlimited_depth(runner):

    path = [BOOK_KEY, AUTHOR_KEY, MOVIE_KEY]
    result = runner.explore(path)
    keys = validate_exploration(result, path)
    assert keys, "No fourth-hop candidates"
    assert all(c["depth"] == len(path) for c in result["candidates"])
    assert result["terminal_reason"] is None
    exhausted = [MOVIE_KEY, AUTHOR_KEY, BOOK_KEY]
    result = runner.explore(exhausted)
    validate_exploration(result, exhausted)
    assert result["candidate_count"] == 0
    assert result["terminal_reason"] == "no_structured_candidates"


# =========================================================
# 6. Explanation tests
# =========================================================

def test_session_visited(runner):
    result = runner.explore([MOVIE_KEY], visited_node_keys=[AUTHOR_ALIAS_KEY])
    keys = validate_exploration(result, [MOVIE_KEY])
    assert AUTHOR_KEY not in keys
    assert AUTHOR_KEY in result["visited_node_keys"]
    assert AUTHOR_ALIAS_KEY not in result["visited_node_keys"]
    assert keys
    result = runner.explore([BOOK_KEY], visited_node_keys=[AUTHOR_ALIAS_KEY, MOVIE_KEY])
    assert result["candidate_count"] == 0
    runner.explore([MOVIE_KEY] * 12, expected_status=422)
    runner.explore([MOVIE_KEY], visited_node_keys=[MOVIE_KEY] * 151, expected_status=422)


def test_original_explanation(runner):

    path = [MOVIE_KEY]

    result = runner.explain(
        path,
        [WORK_KEY],
    )

    items = validate_explanations(
        result,
        path,
        [WORK_KEY],
    )

    text = items[0]["explanation"]

    assert "원작" in text

    assert "소설" in text, (
        "Original type missing from explanation: "
        f"{text}"
    )

    assert "채식주의자" in text

    runner.state["original_text"] = text


def test_multihop_explanation(runner):

    path = [MOVIE_KEY, AUTHOR_KEY]

    keys = candidate_keys(
        runner.state["reverse"]
    )

    result = runner.explain(
        path,
        keys,
    )

    items = validate_explanations(
        result,
        path,
        keys,
    )

    for item in items:

        text = item["explanation"]

        assert "한강" in text

        assert "채식주의자" in text, (
            f"Previous relation missing: {text}"
        )

        assert len(item["facts"]) >= 2, (
            "Multi-hop explanation lacks path facts"
        )

    runner.state["multihop_items"] = items


def test_work_explanation(runner):

    path = [MOVIE_KEY, WORK_KEY]

    result = runner.explain(
        path,
        [BOOK_KEY],
    )

    items = validate_explanations(
        result,
        path,
        [BOOK_KEY],
    )

    text = items[0]["explanation"]

    assert "채식주의자" in text
    assert "원작" in text

    assert "한강 장편소설" not in text, (
        "Raw book title leaked into explanation"
    )

    runner.state["work_text"] = text


def test_three_hop_explanation(runner):

    path = [
        MOVIE_KEY,
        AUTHOR_KEY,
        BOOK_KEY,
    ]

    result = runner.explain(
        path,
        [WORK_KEY],
    )

    items = validate_explanations(
        result,
        path,
        [WORK_KEY],
    )

    runner.state["three_hop_text"] = (
        items[0]["explanation"]
    )


def test_forced_llm_blocked(runner):

    path = [MOVIE_KEY]

    result = runner.explain(
        path,
        [WORK_KEY],
        mode="llm",
    )

    items = validate_explanations(
        result,
        path,
        [WORK_KEY],
    )

    assert result["metrics"]["api_calls"] == 0

    assert (
        items[0]["explanation"]
        == runner.state["original_text"]
    )


# =========================================================
# 7. Invalid request tests
# =========================================================

def test_invalid_content(runner):

    invalid_id = 9223372036854775807

    runner.request(
        "GET",
        f"/api/contents/{invalid_id}",
        expected_status=404,
    )

    runner.explore(
        [f"content:{invalid_id}"],
        expected_status=422,
    )


def test_invalid_path(runner):

    # Same canonical entity appears twice.
    runner.explore(
        [
            AUTHOR_KEY,
            MOVIE_KEY,
            AUTHOR_ALIAS_KEY,
        ],
        expected_status=422,
    )

    # Valid IDs but invalid direct relation.
    runner.explore(
        [MOVIE_KEY, WORK_KEY, BOOK_KEY],
        expected_status=422,
    )

    # Repeated content in a longer path.
    runner.explore(
        [
            MOVIE_KEY,
            AUTHOR_KEY,
            BOOK_KEY,
            WORK_KEY,
            MOVIE_KEY,
        ],
        expected_status=422,
    )


def test_invalid_explanation(runner):

    # Candidate has no direct structured relation.
    runner.explain(
        [MOVIE_KEY],
        [BOOK_KEY],
        expected_status=422,
    )

    # Duplicate candidate.
    runner.explain(
        [MOVIE_KEY],
        [WORK_KEY, WORK_KEY],
        expected_status=422,
    )


def test_unknown_user(runner):

    runner.explore(
        [MOVIE_KEY],
        user_key="__nonexistent_integration_user__",
        expected_status=404,
    )


# =========================================================
# 8. Main
# =========================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--user-key",
        default=USER_KEY,
    )

    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print generated explanations.",
    )

    args = parser.parse_args()

    started = perf_counter()

    print("========== BACKEND INTEGRATION ==========")
    print(f"Base URL : {BASE_URL}")
    print(f"User key : {args.user_key}")
    print("Mode     : Read-only")
    print()

    tests = [
        ("01 Health and database", test_health),
        ("02 Content search", test_search),
        ("03 Content detail", test_content_detail),
        ("04 Forward exploration", test_forward),
        ("05 Reverse exploration", test_reverse),
        ("06 Canonical identity", test_canonical),
        ("07 Personalization", test_personalization),
        ("08 Third-hop expansion and exhaustion", test_unlimited_depth),
        ("09 Original type explanation", test_original_explanation),
        ("10 Multi-hop explanation", test_multihop_explanation),
        ("11 Work relation explanation", test_work_explanation),
        ("12 Three-hop explanation", test_three_hop_explanation),
        ("13 Forced LLM blocked", test_forced_llm_blocked),
        ("14 Invalid content", test_invalid_content),
        ("15 Invalid exploration path", test_invalid_path),
        ("16 Invalid explanation request", test_invalid_explanation),
        ("17 Unknown user", test_unknown_user),
        ("18 Session visited and request limits", test_session_visited),
    ]

    with httpx.Client(
        base_url=BASE_URL,
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
        trust_env=False,
    ) as client:

        runner = TestRunner(
            client,
            args.user_key,
        )

        for name, test in tests:

            runner.run(
                name,
                lambda test=test: test(runner),
            )

            # Do not continue if the server or DB is unavailable.
            if name.startswith("01"):

                if runner.results[-1]["status"] == "FAIL":

                    print(
                        "\n[ABORT] Server or database unavailable"
                    )

                    break

        print("\n========== EXPLANATION SAMPLES ==========")

        for key in (
            "original_text",
            "work_text",
            "three_hop_text",
        ):

            if key in runner.state:

                print(f"[{key}]")
                print(runner.state[key])

        items = runner.state.get(
            "multihop_items",
            [],
        )

        if not args.verbose:
            items = items[:2]

        for item in items:

            print(f"[{item['candidate_key']}]")
            print(item["explanation"])

        success = runner.summary(
            perf_counter() - started
        )

    return 0 if success else 1


if __name__ == "__main__":

    sys.exit(main())