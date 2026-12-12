
from importlib import import_module
from threading import Lock
from time import monotonic, perf_counter
import sys
from typing import Any, Annotated
import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from psycopg import Error, connect
from psycopg.rows import dict_row
from service.personalization.db import database_url
from psycopg_pool import PoolTimeout

from service.backend.onboarding import resolve_profile_key
from service.backend.content import FIELDS, clean_image
from service.rag.short_description import attach_short_descriptions
from service.common.work_identity import normalize_work_keys, virtual_pairs
from service.common.exploration_policy import (MAX_HOPS, MAX_PATH_NODES, MAX_SESSION_NODES, MAX_NODE_KEY_LENGTH)

from service.personalization.profiles.unified_preference_profile import (
    build_unified_preference_profile,
)
from service.personalization.ranking.personalized_ranking import (
    load_candidate_features,
    rerank_candidates,
)
from service.personalization.ranking.strength_selection import (
    prepare_pool, select_with_strength, selection_metrics,
)
from service.personalization.config import (
    STRUCTURED_POOL_LIMIT,
    PROVIDER_FINAL_LIMIT,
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

NodeKey = Annotated[str, Field(min_length=1, max_length=MAX_NODE_KEY_LENGTH)]


class ExploreRequest(BaseModel):
    personalization_level: int = Field(default=1, ge=0, le=3, strict=True)
    path: list[NodeKey] = Field(min_length=1, max_length=MAX_PATH_NODES)
    visited_node_keys: list[NodeKey] = Field(default_factory=list, max_length=MAX_SESSION_NODES)

    external_user_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
    )


class ExploreResponse(BaseModel):
    path: list[str]
    current_key: str
    current_depth: int
    max_hops: int = MAX_HOPS
    visited_node_keys: list[str]

    provider_scope: str
    personalized: bool
    personalization_level: int
    effective_personalization_level: int
    selection_metrics: dict[str, Any]

    pool_count: int
    candidate_count: int
    eligible_candidate_count: int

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
    normalized_keys = normalize_work_keys(conn, structured, path)
    normalized = [structured.parse(k) for k in normalized_keys]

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

            FROM service_api_v1.content_search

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

    work_roots = set()
    if root_ids:
        work_roots = {r['entity_id'] for r in conn.execute(
            "SELECT entity_id FROM service_api_v1.structured_entity WHERE entity_id=ANY(%s::bigint[]) AND entity_type='WORK'", (sorted(root_ids),)).fetchall()}
    if any(k == 'entity' and i in work_roots for k,i in normalized[:-1]):
        raise ValueError("WORK is a terminal node")
    pairs = []
    virtual = []
    for left, right in zip(normalized, normalized[1:]):
        if left[0] == right[0] == 'content':
            if {content_types[left[1]], content_types[right[1]]} != {'movie','book'}:
                raise ValueError("Invalid original-work media pair")
            virtual.append((left[1],right[1]))
        elif left[0] == right[0]:
            raise ValueError("Invalid structured exploration path")
        else:
            pairs.append((left[1], right[1]) if left[0] == "content" else (right[1], left[1]))
    found_virtual = virtual_pairs(conn, structured, virtual)
    if any(frozenset(p) not in found_virtual for p in virtual):
        raise ValueError("Path contains an invalid original-work relation")

    # Validate exact pairs in one SQL round trip, including canonical members.
    if pairs:
        raw_ids = sorted({ident for ids in members.values() for ident in ids})
        rows = conn.execute(
            structured.EDGE + """
                AND ce.entity_id = ANY(%s::bigint[])
                AND (ce.content_id, r.entity_id) IN (
                    SELECT * FROM unnest(%s::bigint[], %s::bigint[])
                )
            """,
            (raw_ids, [c for c, _ in pairs], [e for _, e in pairs]),
        ).fetchall()
        found = {(row["content_id"], row["root_id"]) for row in rows}
        if not set(pairs).issubset(found):
            raise ValueError("Path contains an invalid relation")

    source_content_type = None

    for kind, ident in reversed(normalized):
        if kind == "content":
            source_content_type = content_types[ident]
            break

    return normalized_keys, source_content_type


# =========================================================
# 5. Candidate retrieval
# =========================================================

def normalize_visited(conn, path, visited):
    keys = sorted(set(normalize_work_keys(conn, structured, path + visited)))
    for key in keys:
        structured.parse(key)
    if len(keys) > MAX_SESSION_NODES:
        raise ValueError("Session visited node limit exceeded")
    return keys


def retrieve_candidates(
    conn,
    path,
    source_content_type,
    visited_node_keys=(),
):
    if len(path) >= MAX_PATH_NODES:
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
        limit=STRUCTURED_POOL_LIMIT,
        stats=stats,
        visited_node_keys=visited_node_keys,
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

    # Provider already selects a diverse pool. Do not truncate it again.
    if len(candidates) > STRUCTURED_POOL_LIMIT:
        raise RuntimeError("Structured provider exceeded its pool limit")
    return candidates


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

def rank_candidates(candidates, external_user_key, level):
    baseline, active_pool = prepare_pool(candidates, level)
    profile = {}
    features = {}
    if active_pool and external_user_key is not None and level > 0:
        profile = build_unified_preference_profile(external_user_key)
        features = load_candidate_features(active_pool, profile=profile)
    ranked = rerank_candidates(active_pool, profile, features)
    final = select_with_strength(baseline, ranked, level)
    return final, len(active_pool), selection_metrics(baseline, final)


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

            FROM service_api_v1.content s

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

    candidates = attach_integrated_descriptions(conn, candidates)
    return attach_concept_display_labels(conn, candidates)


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

                with structured.identity_snapshot(conn):
                    path, source_content_type = validate_integrated_path(
                        conn,
                        payload.path,
                    )

                    external_user_key = None
                    profile_key = resolve_profile_key(request, payload.external_user_key)
                    if profile_key is not None:
                        with connect(
                            database_url(role="write"),
                            row_factory=dict_row
                        ) as user_conn:
                            external_user_key = validate_user(
                                user_conn,
                                profile_key,
                            )

                    visited = normalize_mixed_visited(conn, path, payload.visited_node_keys)
                    candidates = retrieve_integrated_candidates(
                        conn,
                        path,
                        source_content_type,
                        visited,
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

    if len(path) == MAX_HOPS:
        for candidate in candidates:
            candidate["is_expandable"] = False
            candidate["terminal_reason"] = "hop_limit"

    effective_level = payload.personalization_level if external_user_key is not None else 0

    try:

        final_candidates, pool_count, metrics = rank_integrated_candidates(
            candidates, external_user_key, effective_level,
        )

        if final_candidates:

            with pool.connection() as conn:

                with conn.transaction():
                    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    final_candidates = enrich_candidates(conn, final_candidates)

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

    if len(path) >= MAX_PATH_NODES:
        terminal_reason = "hop_limit"
    elif not final_candidates:
        terminal_reason = "no_eligible_candidates"

    return ExploreResponse(
        path=path,
        current_key=path[-1],
        current_depth=len(path) - 1,
        max_hops=MAX_HOPS,
        visited_node_keys=visited,
        provider_scope="integrated",
        personalized=external_user_key is not None and effective_level > 0,
        personalization_level=payload.personalization_level,
        effective_personalization_level=effective_level,
        selection_metrics=metrics,
        pool_count=pool_count,
        candidate_count=len(final_candidates),
        eligible_candidate_count=len({c["node"]["key"] for c in candidates}),
        candidates=final_candidates,
        terminal_reason=terminal_reason,
    )


def normalize_mixed_visited(conn, path, visited):
    from service import contextual_provider as cp

    keys = set(path + visited)
    regular = sorted(k for k in keys if k.startswith(("content:", "entity:")))
    other = keys - set(regular)

    normalized = set(normalize_work_keys(conn, structured, regular)) if regular else set()

    for key in normalized:
        structured.parse(key)

    nodes = cp.load_contextual_nodes(conn, list(other))

    if set(nodes) != other or any(
        k.partition(":")[0] not in ("concept", "topic", "era")
        or nodes[k]["node_type"].lower() != k.partition(":")[0]
        for k in other
    ):
        raise ValueError("Invalid visited node")

    keys = normalized | other
    if len(keys) > MAX_SESSION_NODES:
        raise ValueError("Session visited node limit exceeded")

    return sorted(keys)


def retrieve_integrated_candidates(conn, path, source_content_type, visited):
    from service import contextual_provider as cp

    if len(path) >= MAX_PATH_NODES:
        return []

    regular = lambda k: k.startswith(("content:", "entity:"))
    structured_path = [k for k in path if regular(k)]
    structured_visited = [k for k in visited if regular(k)]

    sc = retrieve_candidates(
        conn, structured_path, source_content_type, structured_visited
    ) if regular(path[-1]) else []

    expandability_cache = {}
    phase = perf_counter()
    cc = cp.get_contextual_candidates(
        conn, path, visited, source_content_type,
        expandability_cache=expandability_cache
    )

    print(f"[PHASE] contextual_provider: {perf_counter()-phase:.4f}s | candidates={len(cc)}", file=sys.stderr, flush=True)
    candidates = sc + cc
    phase = perf_counter()
    expandable = cp.contextual_expandable_keys(
        conn, [c["node"]["key"] for c in candidates
               if not c.get("is_expandable", False)
               and c["node"].get("entity_type") != "WORK"],
        set(path) | set(visited), cache=expandability_cache
    )

    print(f"[PHASE] contextual_expandability: {perf_counter()-phase:.4f}s", file=sys.stderr, flush=True)
    for c in candidates:
        node = c["node"]
        key = node["key"]
        can_expand = c.get("is_expandable", False) or key in expandable

        if not can_expand and c["provider"] == "contextual" and node["kind"] == "content":
            can_expand = bool(retrieve_candidates(
                conn, structured_path + [key],
                node["content_type"], structured_visited
            ))

        c["depth"] = len(path)
        c["is_expandable"] = can_expand and node.get("entity_type") != "WORK"
        c["terminal_reason"] = None if c["is_expandable"] else (
            c.get("terminal_reason") or "no_eligible_neighbor"
        )

    return candidates


def validate_integrated_path(conn, path):
    from service.contextual_provider import validate_mixed_path
    return validate_mixed_path(conn, path, structured, validate_path)


def rank_integrated_candidates(candidates, external_user_key, level):
    pools = {}
    for provider in ("structured", "contextual"):
        items = [c for c in candidates if c["provider"] == provider]
        pools[provider] = prepare_pool(items, level)

    active = [c for _, pool in pools.values() for c in pool]
    profile, features = {}, {}

    if active and external_user_key is not None and level > 0:
        profile = build_unified_preference_profile(external_user_key)
        features = load_candidate_features(active, profile=profile)

    final, baseline_all, metrics = [], [], {}
    for provider, (baseline, pool) in pools.items():
        ranked = rerank_candidates(pool, profile, features)
        selected = select_with_strength(baseline, ranked, level)
        final.extend(selected)
        baseline_all.extend(baseline)
        metrics[provider] = selection_metrics(baseline, selected)

    combined = selection_metrics(baseline_all, final)
    combined["by_provider"] = metrics
    return final, len(active), combined


def attach_integrated_descriptions(conn, candidates):
    structured_items = [c for c in candidates if c["provider"] == "structured"]
    attach_short_descriptions(conn, structured_items)

    descriptions = {
        "concept": "작품과 연결된 개념 관계입니다.",
        "topic": "작품에서 추출된 토픽 관계입니다.",
        "related_concept": "의미적으로 연결된 개념입니다.",
        "related_co_topic": "공통 소재를 통해 연결된 개념입니다.",
        "related_topic": "문맥 유사성을 기반으로 선정된 토픽 후보입니다.",
        "era": "작품의 핵심 시대적 배경으로 확인된 관계입니다.",
    }

    for c in candidates:
        if c["provider"] == "contextual":
            for r in c["relations"]:
                r["short_description"] = descriptions[r["role"]]

    return candidates


def attach_concept_display_labels(conn, candidates):
    keys = sorted({
        c["node"]["key"] for c in candidates
        if c["node"]["kind"] == "concept"
    })

    if not keys:
        return candidates

    rows = conn.execute("""
        SELECT node_key, original_label, label_ko
        FROM service_api_v1.concept_display_label
        WHERE node_key COLLATE "C" = ANY(%s::text[])
    """, (keys,)).fetchall()

    labels = {r["node_key"]: r for r in rows}
    result = []

    for c in candidates:
        node = dict(c["node"])
        r = labels.get(node["key"])

        if (node["kind"] == "concept" and r
                and r["original_label"] == node["label"]):
            node["label"] = r["label_ko"]

        result.append({**c, "node": node})

    return result
