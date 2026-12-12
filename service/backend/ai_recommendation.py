"""Experimental AI discovery endpoint, independent of graph edges."""

import json
import os
from collections import deque
from hashlib import sha256
from threading import Lock
from time import monotonic

import httpx

from fastapi import APIRouter, HTTPException, Request
from psycopg import Error
from psycopg_pool import PoolTimeout

from service.backend.exploration import (
    ExploreRequest,
    explore,
    structured,
    validate_integrated_path,
)
from service.backend.onboarding import resolve_profile_key
from service.contextual_provider import load_contextual_nodes
from service.personalization.profiles.unified_preference_profile import (
    build_unified_preference_profile,
)
from service.rag.retrieval import load_nodes
from service.rag.personalization_context import (
    build_personalization_context,
)
from service.rag.cache import ExplanationCache
from service.rag import ai_recommendation as rec
from service.rag.llm_client import CallBudgetError


router = APIRouter(
    prefix="/api",
    tags=["ai-recommendation"],
)

cache = ExplanationCache(
    max_size=128,
    ttl_seconds=600,
)

gate = Lock()
request_times = deque()

MAX_REQUESTS_PER_MINUTE = 12


def enabled():
    return os.getenv(
        "AI_RECOMMENDATION_ENABLED", ""
    ).strip().lower() in {"1", "true", "yes"}


def load_context(pool, result):
    path = result.path

    regular = [
        key for key in path
        if key.startswith(("content:", "entity:"))
    ]

    contextual = [
        key for key in path
        if key not in regular
    ]

    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "SET TRANSACTION READ ONLY"
            )

            nodes = {}

            if regular:
                nodes.update(load_nodes(conn, regular))

            if contextual:
                nodes.update(
                    load_contextual_nodes(conn, contextual)
                )

    # Include previously visited works outside the active path.
    visited_ids = sorted({
        int(key.split(":", 1)[1])
        for key in result.visited_node_keys
        if key.startswith("content:") and key not in path
    })

    visited_contents = []
    budget = 4000

    if visited_ids:
        with pool.connection() as conn:
            with conn.transaction():
                conn.execute("SET TRANSACTION READ ONLY")

                rows = conn.execute(
                    """
                    SELECT title, content_type
                    FROM service_api_v1.content_search
                    WHERE content_id = ANY(%s::bigint[])
                      AND merge_status = 'ACTIVE'
                    ORDER BY content_id
                    """,
                    (visited_ids,),
                ).fetchall()

        for row in rows:
            item = {
                "title": str(row["title"] or "")[:150],
                "content_type": row["content_type"],
            }

            size = len(json.dumps(
                item, ensure_ascii=False
            )) + 4

            if size > budget:
                continue

            visited_contents.append(item)
            budget -= size

    ordered = []

    for key in path:
        node = nodes.get(key)

        if not node:
            raise ValueError("Missing path metadata")

        label = (
            node.get("label")
            or node.get("display_label")
            or node.get("node_label")
            or node.get("title")
        )

        if not isinstance(label, str) or not label.strip():
            raise ValueError("Missing path label")

        ordered.append({
            "kind": key.split(":", 1)[0],
            "entity_type": node.get("entity_type"),
            "node_subtype": node.get("node_subtype"),
            "label": label[:200],
            "content_type": node.get("content_type"),
            "release_year": node.get("release_year"),
            "overview": (
                str(node.get("overview") or "")[:300]
            ),
        })

    existing = []

    for candidate in result.candidates:
        node = candidate["node"]

        existing.append({
            "kind": node.get("kind"),
            "label": str(node.get("label") or "")[:200],
            "content_type": node.get("content_type"),
        })

    return {
        "path": ordered,
        "current": ordered[-1],
        "existing_candidates": existing,
        "visited_contents": visited_contents,
    }


def resolve_from_db(pool, suggestions, excluded):
    with pool.connection() as conn:
        with conn.transaction():
            conn.execute(
                "SET TRANSACTION READ ONLY"
            )

            with structured.identity_snapshot(conn):

                def lookup(suggestion):
                    rows = rec.lookup_catalogue(
                        conn, suggestion
                    )

                    eligible = []

                    for row in rows:
                        key = row["content_key"]

                        try:
                            path, _ = validate_integrated_path(
                                conn, [key]
                            )
                        except ValueError:
                            continue

                        if path == [key]:
                            eligible.append(row)

                    return eligible

                return rec.resolve_ai_recommendation(
                    suggestions,
                    lookup,
                    excluded_keys=excluded,
                )


def recommend(payload, request):
    # Reuse the existing exploration validation and ranking.
    result = explore(payload, request)

    candidate_keys = {
        c["node"]["key"]
        for c in result.candidates
    }

    if (
        result.terminal_reason == "hop_limit"
        or result.eligible_candidate_count >= 6
        or not rec.should_offer(candidate_keys)
    ):
        return {
            "status": "not_offered",
            "recommendation": None,
        }

    pool = request.app.state.pool

    context = load_context(pool, result)

    excluded = (
        set(result.path)
        | set(result.visited_node_keys)
        | candidate_keys
    )

    profile = None

    if result.personalized:
        key = resolve_profile_key(
            request, payload.external_user_key
        )

        if key is not None:
            profile = build_unified_preference_profile(key)

    personal = build_personalization_context(profile)

    cache_key = sha256(
        json.dumps(
            {
                "version": rec.PROMPT_VERSION,
                "context": context,
                "excluded": sorted(excluded),
                "personal": personal,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()

    generated = cache.get(cache_key)
    hit = generated is not None

    if generated is None:
        generated = rec.generate_suggestions(
            context,
            profile=profile,
        )

        cache.put(cache_key, generated)

    # Revalidate cached suggestions against the current DB.
    recommendation = resolve_from_db(
        pool,
        generated["suggestions"],
        excluded,
    )

    return {
        "status": (
            "ok" if recommendation else "unavailable"
        ),
        "recommendation": recommendation,
        "cache_hit": hit,
    }


@router.get("/ai-recommendation/status")
def recommendation_status():
    return {"enabled": enabled()}


@router.post("/ai-recommendation")
def ai_recommendation(
    payload: ExploreRequest,
    request: Request,
):
    if not enabled():
        raise HTTPException(
            status_code=503,
            detail="AI recommendation is disabled",
        )

    if not gate.acquire(blocking=False):
        raise HTTPException(
            status_code=429,
            detail="AI recommendation is busy",
        )

    try:
        now = monotonic()

        while request_times and now - request_times[0] >= 60:
            request_times.popleft()

        if len(request_times) >= MAX_REQUESTS_PER_MINUTE:
            raise HTTPException(
                status_code=429,
                detail="AI recommendation rate limit",
            )

        request_times.append(now)

        return recommend(payload, request)

    except CallBudgetError as exc:
        raise HTTPException(429 if exc.code == "generation_budget_exhausted" else 503, detail=exc.code) from None

    except (Error, PoolTimeout):
        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from None

    except httpx.TimeoutException:
        raise HTTPException(
            status_code=504,
            detail="AI recommendation timeout",
        ) from None

    except httpx.HTTPError:
        raise HTTPException(
            status_code=502,
            detail="AI recommendation upstream error",
        ) from None

    except (ValueError, RuntimeError):
        raise HTTPException(
            status_code=503,
            detail="AI recommendation unavailable",
        ) from None

    finally:
        gate.release()
