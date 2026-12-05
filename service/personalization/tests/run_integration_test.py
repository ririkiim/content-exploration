from collections import Counter
from datetime import datetime, timedelta, timezone
from importlib import import_module
from time import perf_counter

import psycopg
from psycopg.rows import dict_row

from service.personalization.db import database_url
from service.personalization.config import STRUCTURED_POOL_LIMIT, PROVIDER_FINAL_LIMIT

from service.personalization.storage.user_preference import (
    save_initial_preferences,
)

from service.personalization.storage.user_interaction import (
    create_session_id,
    record_interaction,
    get_latest_feedback,
)

from service.personalization.profiles.unified_preference_profile import (
    build_unified_preference_profile,
)

from service.personalization.ranking.personalized_ranking import (
    rerank_candidates,
    load_candidate_features,
)

from service.personalization.ranking.candidate_selection import (
    select_candidates,
)


USER_KEY = "personalization_test_01"
USER_ID = 5

SOURCE_CONTENT_ID = 49640
CANONICAL_ENTITY_ID = 120
MEMBER_ENTITY_ID = 23966

EXPECTED_DB = "content_exploration_shared_20261128"


def check(condition, message):
    if not condition:
        raise AssertionError(message)

    print(f"[PASS] {message}")


def load_profile():
    started = perf_counter()

    profile = build_unified_preference_profile(USER_KEY)

    print(
        f"[TIME] Profile: "
        f"{perf_counter() - started:.4f}s"
    )

    return profile


def reset_test_data():
    with psycopg.connect(
        database_url(),
        row_factory=dict_row,
    ) as conn:

        row = conn.execute(
            "SELECT current_database() AS db"
        ).fetchone()

        check(
            row["db"] == EXPECTED_DB,
            "Integrated database confirmed",
        )

        user = conn.execute(
            """
            SELECT user_id, external_user_key
            FROM public.user_profile
            WHERE user_id = %s
            """,
            (USER_ID,),
        ).fetchone()

        check(
            user is not None
            and user["external_user_key"] == USER_KEY,
            "Test user confirmed",
        )

        conn.execute(
            """
            DELETE FROM public.user_interaction
            WHERE user_id = %s
            """,
            (USER_ID,),
        )

        conn.execute(
            """
            DELETE FROM public.user_preference
            WHERE user_id = %s
            """,
            (USER_ID,),
        )

    print("[INFO] Test user data reset")


def load_candidates():
    provider = import_module(
        "structured_relations.migration."
        "07_1_structured_candidates"
    )

    started = perf_counter()

    with psycopg.connect(
        database_url(),
        row_factory=dict_row,
    ) as conn:

        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        candidates = provider.get_structured_candidates(
            conn,
            [f"entity:{CANONICAL_ENTITY_ID}"],
            limit=STRUCTURED_POOL_LIMIT,
        )

    for candidate in candidates:
        # Temporary base score for integration testing.
        candidate["score"]["base"] = (
            candidate["score"]["raw"]
        )

    print(f"[INFO] Candidates: {len(candidates)}")
    print(
        f"[TIME] Candidate retrieval: "
        f"{perf_counter() - started:.4f}s"
    )

    check(0 < len(candidates) <= STRUCTURED_POOL_LIMIT, "Candidates retrieved within pool limit")

    return candidates


def print_candidates(candidates):
    print(
        f"{'KEY':<20}"
        f"{'BASE':>8}"
        f"{'PREF':>8}"
        f"{'RANKING':>10}"
        f"{'FINAL':>8}  LABEL"
    )

    print("-" * 85)

    for candidate in candidates:
        node = candidate["node"]
        score = candidate["score"]

        print(
            f"{node['key']:<20}"
            f"{score['base']:>8.3f}"
            f"{score['personalization']:>8.3f}"
            f"{score['ranking']:>10.3f}"
            f"{score['final']:>8.3f}  "
            f"{node['label']}"
        )


def main():
    total_started = perf_counter()

    reset_test_data()

    candidates = load_candidates()

    started = perf_counter()

    features = load_candidate_features(candidates)

    print(
        f"[TIME] Candidate features: "
        f"{perf_counter() - started:.4f}s"
    )

    # =================================================
    # 01. Cold start
    # =================================================

    print("\n[TEST 01] Cold start")

    cold_profile = load_profile()

    cold_ranked = rerank_candidates(
        candidates,
        cold_profile,
        features,
    )

    check(
        all(
            abs(
                c["score"]["final"]
                - c["score"]["base"]
            ) < 1e-9
            for c in cold_ranked
        ),
        "Cold start preserves base scores",
    )

    # =================================================
    # 02. Explicit preference
    # =================================================

    print("\n[TEST 02] Explicit preference")

    save_initial_preferences(
        USER_KEY,
        [
            {
                "preference_type": "content_type",
                "preference_value": "book",
                "preference_weight": 1.0,
            }
        ],
    )

    explicit_profile = load_profile()

    explicit_ranked = rerank_candidates(
        candidates,
        explicit_profile,
        features,
    )

    books = [
        c for c in explicit_ranked
        if ("content_type", "book", None)
        in features[c["node"]["key"]]
    ]

    check(bool(books), "Book candidates exist")

    check(
        all(
            c["score"]["personalization"] > 0
            for c in books
        ),
        "Explicit book preference reflected",
    )

    print_candidates(explicit_ranked)

    # =================================================
    # 03. Behavioral preference
    # =================================================

    print("\n[TEST 03] Behavioral preference")

    session_id = create_session_id()

    selected = record_interaction(
        USER_KEY,
        session_id,
        event_type="select",
        target_type="entity",
        entity_id=MEMBER_ENTITY_ID,
        source_content_id=SOURCE_CONTENT_ID,
    )

    behavior_profile = load_profile()

    check(
        any(
            item["entity_id"] == CANONICAL_ENTITY_ID
            and item["signal_score"] > 0
            for item in behavior_profile[
                "behavioral_preferences"
            ]["entity_interests"]
        ),
        "Behavioral interest reflected",
    )

    # =================================================
    # 04. Canonical identity
    # =================================================

    print("\n[TEST 04] Canonical identity")

    check(
        selected["entity_id"] == CANONICAL_ENTITY_ID,
        "Member ID stored as canonical ID",
    )

    # =================================================
    # 05. Positive / negative feedback
    # =================================================

    print("\n[TEST 05] Feedback")

    record_interaction(
        USER_KEY,
        session_id,
        event_type="like",
        target_type="entity",
        entity_id=MEMBER_ENTITY_ID,
    )

    feedback = get_latest_feedback(
        USER_KEY,
        target_type="entity",
        entity_id=CANONICAL_ENTITY_ID,
    )

    check(
        feedback is not None
        and feedback["event_type"] == "like",
        "Positive feedback retrieved",
    )

    record_interaction(
        USER_KEY,
        session_id,
        event_type="dislike",
        target_type="entity",
        entity_id=CANONICAL_ENTITY_ID,
    )

    feedback = get_latest_feedback(
        USER_KEY,
        target_type="entity",
        entity_id=MEMBER_ENTITY_ID,
    )

    check(
        feedback is not None
        and feedback["event_type"] == "dislike",
        "Latest feedback shared across canonical IDs",
    )

    # =================================================
    # 06. Time decay
    # =================================================

    print("\n[TEST 06] Time decay")

    from service.personalization.profiles.interaction_to_preference import (
        load_interaction_events,
        calculate_implicit_signals,
        calculate_explicit_signals,
    )

    now = datetime.now(timezone.utc)
    future = now + timedelta(days=30)

    # DB에서 실제 상호작용 이력을 한 번만 조회
    events = load_interaction_events(USER_KEY)

    current_implicit = calculate_implicit_signals(
        events,
        now=now,
        half_life_days=30.0,
    )

    future_implicit = calculate_implicit_signals(
        events,
        now=future,
        half_life_days=30.0,
    )

    def get_implicit_score(signals):
        return next(
            item["score"]
            for item in signals
            if item["target_type"] == "entity"
            and item["target_id"] == CANONICAL_ENTITY_ID
        )

    current_signal = get_implicit_score(current_implicit)
    future_signal = get_implicit_score(future_implicit)

    print(f"Current implicit signal: {current_signal:.6f}")
    print(f"After 30 days: {future_signal:.6f}")

    check(
        current_signal > 0,
        "Positive implicit interest exists",
    )

    check(
        abs(future_signal - current_signal * 0.5) <= 0.0001,
        "Implicit interest halves after 30 days",
    )

    explicit = calculate_explicit_signals(events)

    explicit_signal = next(
        item["score"]
        for item in explicit
        if item["target_type"] == "entity"
        and item["target_id"] == CANONICAL_ENTITY_ID
    )

    check(
        explicit_signal == -1.0,
        "Latest explicit dislike preserved",
    )

    current_profile = build_unified_preference_profile(
        USER_KEY,
        reference_time=now,
    )

    future_profile = build_unified_preference_profile(
        USER_KEY,
        reference_time=future,
    )

    def entity_signal(profile):
        return next(
            item["signal_score"]
            for item in profile[
                "behavioral_preferences"
            ]["entity_interests"]
            if item["entity_id"] == CANONICAL_ENTITY_ID
        )

    check(
        entity_signal(current_profile) == -1.0
        and entity_signal(future_profile) == -1.0,
        "Explicit feedback remains stable over time",
    )

    # =================================================
    # 07. Personalized ranking
    # =================================================

    print("\n[TEST 07] Personalized ranking")

    book_id = books[0]["node"]["id"]

    record_interaction(
        USER_KEY,
        session_id,
        event_type="dislike",
        target_type="content",
        content_id=book_id,
    )

    final_profile = load_profile()

    started = perf_counter()

    ranked = rerank_candidates(
        candidates,
        final_profile,
        features,
    )

    print(
        f"[TIME] Reranking: "
        f"{perf_counter() - started:.6f}s"
    )

    disliked = next(
        c for c in ranked
        if c["node"]["key"] == f"content:{book_id}"
    )

    check(
        disliked["score"]["personalization"] < 0,
        "Direct dislike overrides general preference",
    )

    check(
        disliked["score"]["final"]
        < disliked["score"]["base"],
        "Disliked candidate score decreases",
    )

    print_candidates(ranked)

    # =================================================
    # 08. Diversity selection
    # =================================================

    print("\n[TEST 08] Diversity selection")

    started = perf_counter()

    final_candidates = select_candidates(ranked)

    print(
        f"[TIME] Selection: "
        f"{perf_counter() - started:.6f}s"
    )

    check(
        len(final_candidates)
        == min(PROVIDER_FINAL_LIMIT, len(ranked)),
        "Final candidate count correct",
    )

    check(
        len({
            c["node"]["key"]
            for c in final_candidates
        }) == len(final_candidates),
        "No duplicate final candidates",
    )

    groups = Counter(
        c["diversity_group"]
        for c in final_candidates
    )

    relaxed = any(
        c["selection"]["share_relaxed"]
        for c in final_candidates
    )

    print("Relation groups:", dict(groups))
    print("Share relaxed:", relaxed)

    if not relaxed and len(final_candidates) >= 2:
        check(
            max(groups.values())
            / len(final_candidates) <= 0.5,
            "Relation share within 50%",
        )

    print("\n[FINAL CANDIDATES]")
    print_candidates(final_candidates)

    print("\n[SUMMARY]")
    print("All executed checks passed.")
    print(
        f"Total elapsed: "
        f"{perf_counter() - total_started:.4f}s"
    )


if __name__ == "__main__":
    main()