
"""
RAG 01: Read-only structured relation evidence retrieval.

- No LLM calls
- No embedding generation
- No external API calls
- Canonical entity resolution
- Batch retrieval of path nodes and relation evidence
"""

from service.common.display_title import build_display_title
from collections import defaultdict
from importlib import import_module
from time import perf_counter


structured = import_module(
    "structured_relations.migration.07_1_structured_candidates"
)

MAX_HOPS = 3
MAX_CANDIDATES = 5

MAX_EVIDENCE_PER_EDGE = 3
MAX_OVERVIEW_CHARS = 600
MAX_EVIDENCE_CHARS = 300


# =========================================================
# 1. Utility
# =========================================================

def truncate_text(value, max_chars):

    if value is None:
        return None

    value = " ".join(str(value).split())

    if not value:
        return None

    if len(value) <= max_chars:
        return value

    return value[:max_chars].rstrip() + "…"


def normalize_keys(conn, keys):

    parsed = [
        structured.parse(key)
        for key in keys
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

    return [
        f"{kind}:{roots[ident] if kind == 'entity' else ident}"
        for kind, ident in parsed
    ]


# =========================================================
# 2. Node metadata retrieval
# =========================================================

def load_nodes(conn, keys):

    parsed = [
        structured.parse(key)
        for key in sorted(set(keys))
    ]

    content_ids = [
        ident
        for kind, ident in parsed
        if kind == "content"
    ]

    entity_ids = [
        ident
        for kind, ident in parsed
        if kind == "entity"
    ]

    nodes = {}

    if content_ids:

        rows = conn.execute(
            """
            SELECT
                content_id,
                content_key,
                content_type,
                title,
                contributors,
                release_year,
                pub_year,
                overview,
                description_source

            FROM serving_v1.content

            WHERE content_id = ANY(%s::bigint[])
            """,
            (content_ids,),
        ).fetchall()

        for row in rows:

            key = row["content_key"]

            if key in nodes:
                raise RuntimeError(
                    "Duplicate content metadata"
                )

            nodes[key] = {
                "key": key,
                "kind": "content",
                "id": row["content_id"],
                "title": row["title"],
                "label": build_display_title(row["title"], row["content_type"], row["contributors"]),
                "content_type": row["content_type"],
                "release_year": row["release_year"],
                "edition_publication_year": row["pub_year"] if row["content_type"] == "book" else None,
                "overview": truncate_text(
                    row["overview"],
                    MAX_OVERVIEW_CHARS,
                ),
                "description_source": (
                    row["description_source"]
                ),
            }

    if entity_ids:

        rows = conn.execute(
            """
            SELECT
                entity_id,
                entity_name,
                entity_type,
                wikidata_qid

            FROM public.entity

            WHERE entity_id = ANY(%s::bigint[])
              AND canonical_entity_id IS NULL
            """,
            (entity_ids,),
        ).fetchall()

        for row in rows:

            key = f"entity:{row['entity_id']}"

            nodes[key] = {
                "key": key,
                "kind": "entity",
                "id": row["entity_id"],
                "label": row["entity_name"],
                "entity_type": row["entity_type"],
                "wikidata_qid": row["wikidata_qid"],
            }

    if set(nodes) != set(keys):

        missing = sorted(
            set(keys) - set(nodes)
        )

        raise ValueError(
            f"Unknown or inactive nodes: {missing}"
        )

    return nodes


# =========================================================
# 3. Structured relation retrieval
# =========================================================

def pair_identity(left_key, right_key):

    left_kind, left_id = structured.parse(left_key)
    right_kind, right_id = structured.parse(right_key)

    if left_kind == right_kind:

        raise ValueError(
            "Unsupported structured relation"
        )

    if left_kind == "content":
        return left_id, right_id

    return right_id, left_id


def load_edges(conn, pairs):

    if not pairs:
        return {}

    identities = {
        pair_identity(left, right)
        for left, right in pairs
    }

    content_ids = sorted({
        content_id
        for content_id, _ in identities
    })

    root_ids = sorted({
        root_id
        for _, root_id in identities
    })

    members = structured.members(
        conn,
        root_ids,
    )

    member_ids = sorted({
        entity_id
        for root_id in root_ids
        for entity_id in members[root_id]
    })

    rows = conn.execute(
        structured.EDGE + """
            AND ce.content_id = ANY(%s::bigint[])
            AND ce.entity_id = ANY(%s::bigint[])

            ORDER BY
                ce.content_id,
                r.entity_id,
                ce.link_role,
                ce.content_entity_id
        """,
        (
            content_ids,
            member_ids,
        ),
    ).fetchall()

    edges = defaultdict(list)

    for row in rows:

        identity = (
            row["content_id"],
            row["root_id"],
        )

        if identity not in identities:
            continue

        edges[identity].append({
            "content_entity_id": (
                row["content_entity_id"]
            ),
            "content_id": row["content_id"],
            "original_entity_id": row["entity_id"],
            "canonical_entity_id": row["root_id"],
            "role": row["link_role"],
            "fact_status": "verified",
            "evidence_status": "checked",
            "relation_basis": "source_fact",
        })

    original_ids = [edge["content_entity_id"] for group in edges.values()
                    for edge in group if edge["role"] == "original_story"]
    if original_ids:
        type_rows = conn.execute("""
            SELECT ev.content_entity_id, k.original_type, ev.evidence_id, k.credit_id
            FROM public.content_entity_evidence ev
            JOIN public.kmdb_credit k
              ON k.credit_id = CASE WHEN ev.source_ref ~ '^kmdb_credit:[0-9]{1,18}$'
                  THEN split_part(ev.source_ref, ':', 2)::bigint END
            JOIN public.content_entity ce ON ce.content_entity_id = ev.content_entity_id
            JOIN public.content_source_map m ON m.content_id = ce.content_id
              AND m.source_name = 'kmdb_movie' AND m.source_id = k.kmdb_id::text
            WHERE ev.content_entity_id = ANY(%s::bigint[])
              AND ev.evidence_type = 'metadata'
              AND ev.source_name = 'kmdb'
              AND ev.quote_valid IS DISTINCT FROM FALSE
              AND k.link_role = 'original_author'
              AND k.original_parse_status = 'parsed'
              AND ev.evidence_location->>'content_id' = ce.content_id::text
              AND ev.evidence_location->>'credit_id' = k.credit_id::text
              AND ev.evidence_location->>'kmdb_id' = k.kmdb_id::text
              AND ev.evidence_location->>'original_title' = k.original_title
        """, (original_ids,)).fetchall()
        types = defaultdict(set)
        type_sources = defaultdict(list)
        for row in type_rows:
            type_sources[row["content_entity_id"]].append({"evidence_id": row["evidence_id"], "credit_id": row["credit_id"]})
            types[row["content_entity_id"]].add((row["original_type"] or "").strip())
        for group in edges.values():
            for edge in group:
                values = types[edge["content_entity_id"]]
                if len(values) == 1 and next(iter(values)) in {"소설", "웹툰", "만화", "영화", "드라마", "희곡", "동화", "수필"}:
                    edge["original_type"] = next(iter(values))
                    edge["original_type_sources"] = sorted(type_sources[edge["content_entity_id"]], key=lambda x: x["evidence_id"])

    missing = identities - set(edges)

    if missing:

        raise ValueError(
            f"No eligible relation for pairs: "
            f"{sorted(missing)}"
        )

    return dict(edges)


# =========================================================
# 4. Evidence retrieval
# =========================================================

def load_evidence(conn, edge_ids):

    if not edge_ids:
        return {}

    rows = conn.execute(
        """
        WITH ranked AS (

            SELECT
                evidence_id,
                content_entity_id,
                evidence_type,
                source_name,
                source_ref,
                source_group,
                evidence_text,
                quote_valid,

                ROW_NUMBER() OVER (
                    PARTITION BY content_entity_id

                    ORDER BY
                        CASE
                            WHEN evidence_type = 'metadata'
                                THEN 0
                            ELSE 1
                        END,

                        CASE
                            WHEN quote_valid IS TRUE
                                THEN 0
                            ELSE 1
                        END,

                        CASE
                            WHEN NULLIF(
                                BTRIM(evidence_text),
                                ''
                            ) IS NOT NULL
                                THEN 0
                            ELSE 1
                        END,

                        evidence_id
                ) AS rn

            FROM public.content_entity_evidence

            WHERE content_entity_id = ANY(%s::bigint[])

              AND quote_valid IS DISTINCT FROM FALSE
        )

        SELECT
            evidence_id,
            content_entity_id,
            evidence_type,
            source_name,
            source_ref,
            source_group,
            evidence_text,
            quote_valid

        FROM ranked

        WHERE rn <= %s

        ORDER BY
            content_entity_id,
            rn
        """,
        (
            sorted(set(edge_ids)),
            MAX_EVIDENCE_PER_EDGE,
        ),
    ).fetchall()

    evidence_map = defaultdict(list)

    for row in rows:

        evidence_map[
            row["content_entity_id"]
        ].append({
            "evidence_id": row["evidence_id"],
            "evidence_type": row["evidence_type"],
            "source_name": row["source_name"],
            "source_ref": row["source_ref"],
            "source_group": row["source_group"],
            "evidence_text": truncate_text(
                row["evidence_text"],
                MAX_EVIDENCE_CHARS,
            ),
            "quote_valid": row["quote_valid"],
        })

    return dict(evidence_map)


# =========================================================
# 5. Assemble relation evidence
# =========================================================

def build_relation(
    left_key,
    right_key,
    edges,
    evidence_map,
):

    identity = pair_identity(
        left_key,
        right_key,
    )

    physical_edges = edges[identity]

    roles = defaultdict(list)

    for edge in physical_edges:

        edge_id = edge["content_entity_id"]

        roles[edge["role"]].append({
            **edge,
            "evidence": evidence_map.get(
                edge_id,
                [],
            ),
        })

    return {
        "from_key": left_key,
        "to_key": right_key,
        "direction": (
            "content_to_entity"
            if left_key.startswith("content:")
            else "entity_to_content"
        ),
        "relations": [
            {
                "role": role,
                "edges": role_edges,
            }
            for role, role_edges
            in sorted(roles.items())
        ],
    }


# =========================================================
# 6. Main retrieval function
# =========================================================

def retrieve_explanation_context(
    conn,
    path,
    candidate_keys,
):

    started = perf_counter()

    if not 1 <= len(path) <= MAX_HOPS + 1:

        raise ValueError(
            "Invalid exploration path length"
        )

    if not 1 <= len(candidate_keys) <= MAX_CANDIDATES:

        raise ValueError(
            "Invalid candidate count"
        )

    if len(path) >= MAX_HOPS + 1:

        raise ValueError(
            "Exploration hop limit reached"
        )

    normalized = normalize_keys(
        conn,
        list(path) + list(candidate_keys),
    )

    path = normalized[:len(path)]
    candidate_keys = normalized[len(path):]

    if len(set(path)) != len(path):

        raise ValueError(
            "Repeated node in path"
        )

    if len(set(candidate_keys)) != len(candidate_keys):

        raise ValueError(
            "Duplicate candidate nodes"
        )

    if set(path).intersection(candidate_keys):

        raise ValueError(
            "Candidate already exists in path"
        )

    # Retrieve metadata in batches.
    nodes = load_nodes(
        conn,
        path + candidate_keys,
    )

    # Existing exploration path.
    path_pairs = list(
        zip(path, path[1:])
    )

    # Relations to the selected candidates.
    candidate_pairs = [
        (path[-1], key)
        for key in candidate_keys
    ]

    all_pairs = (
        path_pairs + candidate_pairs
    )

    edges = load_edges(
        conn,
        all_pairs,
    )

    edge_ids = {
        edge["content_entity_id"]
        for group in edges.values()
        for edge in group
    }

    evidence_map = load_evidence(
        conn,
        edge_ids,
    )

    path_relations = [
        build_relation(
            left,
            right,
            edges,
            evidence_map,
        )
        for left, right in path_pairs
    ]

    candidates = [
        {
            "candidate_key": key,
            "relation": build_relation(
                path[-1],
                key,
                edges,
                evidence_map,
            ),
        }
        for key in candidate_keys
    ]

    return {
        "retrieval_version": "structured-rag-v2",
        "provider_scope": "structured_only",
        "path": path,
        "current_key": path[-1],
        "nodes": nodes,
        "path_relations": path_relations,
        "candidates": candidates,
        "metrics": {
            "node_count": len(nodes),
            "physical_edge_count": len(edge_ids),
            "evidence_count": sum(
                len(items)
                for items in evidence_map.values()
            ),
            "elapsed_seconds": round(
                perf_counter() - started,
                6,
            ),
        },
    }
