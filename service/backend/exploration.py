
from importlib import import_module
from threading import Lock
from time import monotonic
from typing import Any
import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from psycopg import Error
from psycopg_pool import PoolTimeout

from service.backend.content import FIELDS, clean_image

from service.personalization.profiles.unified_preference_profile import (
    build_unified_preference_profile,
)
from service.personalization.ranking.personalized_ranking import (
    load_candidate_features,
    rerank_candidates,
)
from service.personalization.ranking.candidate_selection import (
    select_candidates,
)
from service.personalization.config import (
    MAX_HOPS,
    MAX_INTEGRATED_CANDIDATES,
    MAX_FINAL_CANDIDATES,
)


# =========================================================
# 1. Configuration
# =========================================================

router = APIRouter(
    prefix="/api",
    tags=["exploration"],
)

log = logging.getLogger(__name__)

structured = import_module(
    "structured_relations.migration.07_1_structured_candidates"
)

GENRE_CACHE_TTL = 3600

_genre_cache = None
_genre_cache_at = 0.0
_genre_cache_lock = Lock()


# =========================================================
# 2. Request / response models
# =========================================================

class ExploreRequest(BaseModel):
    path: list[str] = Field(
        min_length=1,
        max_length=MAX_HOPS + 1,
    )

    external_user_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
    )


class ExploreResponse(BaseModel):
    path: list[str]
    current_key: str
    current_depth: int
    max_hops: int

    provider_scope: str
    personalized: bool

    pool_count: int
    candidate_count: int

    candidates: list[dict[str, Any]]

    terminal_reason: str | None = None


# =========================================================
# 3. Genre statistics cache
# =========================================================

def get_genre_stats(conn):
    global _genre_cache
    global _genre_cache_at

    with _genre_cache_lock:

        now = monotonic()

        if (
            _genre_cache is None
            or now - _genre_cache_at >= GENRE_CACHE_TTL
        ):
            _genre_cache = structured.genre_stats(conn)
            _genre_cache_at = monotonic()

        return _genre_cache


# =========================================================
# 4. Path validation
# =========================================================

def validate_path(conn, path):
    parsed = [
        structured.parse(key)
        for key in path
    ]

    entity_ids = {
        ident
        for kind, ident in parsed
        if kind == "entity"
    }

    roots = structured.canonical(
        conn,
        entity_ids,
    )

    normalized = [
        (
            kind,
            roots[ident] if kind == "entity" else ident,
        )
        for kind, ident in parsed
    ]

    normalized_keys = [
        f"{kind}:{ident}"
        for kind, ident in normalized
    ]

    if len(set(normalized_keys)) != len(normalized_keys):
        raise ValueError("Repeated node in exploration path")

    content_ids = {
        ident
        for kind, ident in normalized
        if kind == "content"
    }

    content_types = {}

    if content_ids:

        rows = conn.execute(
            """
            SELECT
                content_id,
                content_type

            FROM public.content

            WHERE content_id = ANY(%s::bigint[])
              AND merge_status = 'ACTIVE'
            """,
            (list(content_ids),),
        ).fetchall()

        content_types = {
            row["content_id"]: row["content_type"]
            for row in rows
        }

        if set(content_types) != content_ids:
            raise ValueError("Unknown or inactive content")

    # Validate every consecutive edge.
    # The current provider supports content <-> entity only.
    root_ids = {
        ident
        for kind, ident in normalized
        if kind == "entity"
    }

    members = structured.members(
        conn,
        list(root_ids),
    )

    for left, right in zip(
        normalized,
        normalized[1:],
    ):
        if left[0] == right[0]:
            raise ValueError(
                "Invalid structured exploration path"
            )

        if left[0] == "content":
            content_id = left[1]
            root_id = right[1]

        else:
            content_id = right[1]
            root_id = left[1]

        edge = conn.execute(
            structured.EDGE + """
                AND ce.content_id = %s
                AND ce.entity_id = ANY(%s::bigint[])
                LIMIT 1
            """,
            (
                content_id,
                members[root_id],
            ),
        ).fetchone()

        if edge is None:
            raise ValueError(
                "Path contains an invalid relation"
            )

    source_content_type = None

    for kind, ident in reversed(normalized):
        if kind == "content":
            source_content_type = content_types[ident]
            break

    return normalized_keys, source_content_type


# =========================================================
# 5. Candidate retrieval
# =========================================================

def retrieve_candidates(
    conn,
    path,
    source_content_type,
):
    if len(path) >= MAX_HOPS + 1:
        return []

    stats = None

    # Genre IDF is required only for forward
    # movie / TV exploration.
    if (
        path[-1].startswith("content:")
        and source_content_type in ("movie", "tv")
    ):
        stats = get_genre_stats(conn)

    candidates = structured.get_structured_candidates(
        conn,
        path,
        limit=30,
        stats=stats,
    )

    for candidate in candidates:

        # Temporary single-provider base score.
        # Replace this when the integrated engine is ready.
        candidate["score"]["base"] = (
            candidate["score"]["raw"]
        )

        candidate["source_content_type"] = (
            source_content_type
        )

        primary_role = candidate["score"][
            "features"
        ]["primary_role"]

        candidate["diversity_group"] = primary_role

    # If all candidates share one relation type,
    # preserve media diversity when possible.
    groups = {
        candidate["diversity_group"]
        for candidate in candidates
    }

    if len(groups) == 1:

        media_types = {
            candidate["node"].get("content_type")
            for candidate in candidates
            if candidate["node"]["kind"] == "content"
        }

        if len(media_types) > 1:

            for candidate in candidates:

                media = candidate["node"].get(
                    "content_type"
                )

                if media:
                    candidate["diversity_group"] = (
                        f"{candidate['diversity_group']}:{media}"
                    )

    # Integrated pool limit.
    return select_candidates(
        candidates,
        limit=MAX_INTEGRATED_CANDIDATES,
        score_field="base",
        max_share=1.0,
    )


# =========================================================
# 6. User validation
# =========================================================

def validate_user(conn, external_user_key):

    if external_user_key is None:
        return None

    key = external_user_key.strip()

    if not key:
        raise ValueError("Empty external user key")

    row = conn.execute(
        """
        SELECT user_id

        FROM public.user_profile

        WHERE external_user_key = %s
        """,
        (key,),
    ).fetchone()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="User not found",
        )

    return key


# =========================================================
# 7. Personalized ranking
# =========================================================

def rank_candidates(
    candidates,
    external_user_key,
):
    if not candidates:
        return []

    if external_user_key is None:

        # Neutral ranking for anonymous exploration.
        profile = {}
        features = {}

    else:

        profile = build_unified_preference_profile(
            external_user_key
        )

        features = load_candidate_features(
            candidates
        )

    ranked = rerank_candidates(
        candidates,
        profile,
        features,
    )

    return select_candidates(
        ranked,
        limit=MAX_FINAL_CANDIDATES,
    )


# =========================================================
# 8. Candidate display metadata
# =========================================================

def enrich_candidates(conn, candidates):

    content_ids = [
        candidate["node"]["id"]
        for candidate in candidates
        if candidate["node"]["kind"] == "content"
    ]

    content_map = {}

    if content_ids:

        rows = conn.execute(
            f"""
            SELECT
                {FIELDS}

            FROM serving_v1.content s

            WHERE s.content_id = ANY(%s::bigint[])
            """,
            (content_ids,),
        ).fetchall()

        for row in rows:

            ident = row["content_id"]

            if ident in content_map:
                raise RuntimeError(
                    "Duplicate serving content rows"
                )

            content_map[ident] = clean_image(row)

        if set(content_map) != set(content_ids):
            raise RuntimeError(
                "Missing candidate content metadata"
            )

    for candidate in candidates:

        node = candidate["node"]

        if node["kind"] == "content":

            metadata = content_map[node["id"]]

            node["title"] = metadata["title"]
            node["display_title"] = metadata["display_title"]
            node["label"] = metadata["display_title"]

            node["release_year"] = metadata[
                "release_year"
            ]

            node["image_url"] = metadata[
                "image_url"
            ]

            node["image_source"] = metadata[
                "image_source"
            ]

            node["has_image"] = metadata[
                "has_image"
            ]

        else:

            node["image_url"] = None
            node["image_source"] = None
            node["has_image"] = False

    return candidates


# =========================================================
# 9. Exploration API
# =========================================================

@router.post(
    "/explore",
    response_model=ExploreResponse,
)
def explore(
    payload: ExploreRequest,
    request: Request,
):

    pool = request.app.state.pool

    try:

        # Release the pooled connection before
        # personalization opens its own connections.
        with pool.connection() as conn:

            with conn.transaction():

                conn.execute(
                    """
                    SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ,
                    READ ONLY
                    """
                )

                path, source_content_type = validate_path(
                    conn,
                    payload.path,
                )

                external_user_key = validate_user(
                    conn,
                    payload.external_user_key,
                )

                candidates = retrieve_candidates(
                    conn,
                    path,
                    source_content_type,
                )

    except ValueError as exc:

        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from None

    except (Error, PoolTimeout):

        log.exception(
            "Exploration candidate retrieval failed"
        )

        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from None

    pool_count = len(candidates)

    try:

        final_candidates = rank_candidates(
            candidates,
            external_user_key,
        )

        if final_candidates:

            with pool.connection() as conn:

                final_candidates = enrich_candidates(
                    conn,
                    final_candidates,
                )

    except (Error, PoolTimeout):

        log.exception(
            "Exploration ranking or enrichment failed"
        )

        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from None

    except (ValueError, RuntimeError, KeyError):

        log.exception(
            "Invalid internal candidate data"
        )

        raise HTTPException(
            status_code=500,
            detail="Exploration processing failed",
        ) from None

    terminal_reason = None

    if len(path) >= MAX_HOPS + 1:
        terminal_reason = "hop_limit"

    elif not final_candidates:
        terminal_reason = "no_structured_candidates"

    return ExploreResponse(
        path=path,
        current_key=path[-1],
        current_depth=len(path) - 1,
        max_hops=MAX_HOPS,
        provider_scope="structured_only",
        personalized=external_user_key is not None,
        pool_count=pool_count,
        candidate_count=len(final_candidates),
        candidates=final_candidates,
        terminal_reason=terminal_reason,
    )
