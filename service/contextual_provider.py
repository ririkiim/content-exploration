# Contextual provider: concept, topic, similar-topic and era candidates, ordered by topic priority and relevance.

from time import perf_counter
import logging

log = logging.getLogger(__name__)


# Topic priority for content roots: "primary" keeps the topic weight (1.5),
# "secondary" is ordered later with a smaller boost (1.25; 1.0 let
# personalization drop the only topic slightly more often). Nothing is
# removed. Priorities come from service_api_v1.topic_priority when that view
# is deployed (topic feature table / importance evaluation); until then a
# provisional heuristic fills in. The heuristic does not claim that explicit
# means "event" or inferred means "core theme": it is a stopgap only.
TOPIC_WEIGHT = {"primary": 1.50, "secondary": 1.25}
PROVISIONAL_TOPIC_POLICY = "provisional-evidence-v0"
# p75 of topics per work in the serving graph (local DB, 2026-12-12).
PROVISIONAL_MIN_TOPICS = 5


def provisional_topic_priority(topic_edges, signals):
    """Stopgap: in a work with many topics, rank explicit single-scene
    topics after inferred ones. Works with few topics keep the old order."""
    detailed = len({e["neighbor_key"] for e in topic_edges}) >= PROVISIONAL_MIN_TOPICS
    return {
        e["neighbor_key"]: (
            "secondary" if detailed and signals.get(e["edge_key"], {}).get(
                "evidence_level") == "explicit" else "primary"
        )
        for e in topic_edges
    }


def load_topic_priority(conn, topic_edges, signals):
    """Table priorities win where present; the heuristic covers the rest.

    Expected view (optional, not required for this code to run):
    service_api_v1.topic_priority(topic_key text, priority text
    CHECK (priority IN ('primary','secondary')), policy_version text).
    """
    priorities = provisional_topic_priority(topic_edges, signals)
    keys = sorted(priorities)
    if not keys:
        return priorities
    if _timed_execute(conn, "topic_priority_view", """
        SELECT to_regclass('service_api_v1.topic_priority') IS NOT NULL AS ok
    """, ()).fetchone()["ok"]:
        priorities.update({
            r["topic_key"]: r["priority"]
            for r in _timed_execute(conn, "topic_priority", """
                SELECT topic_key, priority FROM service_api_v1.topic_priority
                WHERE topic_key = ANY(%s::text[])
                  AND priority IN ('primary', 'secondary')
            """, (keys,))
        })
    return priorities


def interleave_by_relevance(items, relevance):
    """Alternate the existing order with positively scored works.

    Works without a score stay neutral: the existing order keeps every other
    slot, so they hold at least half of any prefix.
    """
    scored = sorted((e for e in items if e["neighbor_key"] in relevance),
                    key=lambda e: (-relevance[e["neighbor_key"]], e["neighbor_key"]))
    merged, seen = [], set()
    for pair in zip(items, scored + [None] * (len(items) - len(scored))):
        for e in pair:
            if e is not None and e["neighbor_key"] not in seen:
                seen.add(e["neighbor_key"])
                merged.append(e)
    return merged


def _timed_execute(conn, label, sql, params):
    started = perf_counter()
    cursor = conn.execute(sql, params)
    log.debug(f"[CTX SQL] {label}: {perf_counter()-started:.4f}s")
    return cursor


def load_semantic_neighbors(conn, key, visited=()):
    excluded = sorted(set(visited) | {key})

    return _timed_execute(conn, "load_semantic_neighbors", """
        SELECT e.*, target_key AS neighbor_key,
               'forward' AS traversal_direction
        FROM service_api_v1.semantic_edge e
        WHERE source_key COLLATE "C" = %s
          AND NOT (target_key=ANY(%s::text[]))

        UNION ALL

        SELECT e.*, source_key AS neighbor_key,
               'reverse' AS traversal_direction
        FROM service_api_v1.semantic_edge e
        WHERE target_key COLLATE "C" = %s
          AND NOT (source_key=ANY(%s::text[]))
    """, (key, excluded, key, excluded)).fetchall()


def load_topic_candidates(conn, key, visited=()):
    """Separate candidate lane; not general traversable edges."""
    excluded = sorted(set(visited) | {key})

    return _timed_execute(conn, "load_topic_candidates", """
        SELECT e.*, target_key AS neighbor_key
        FROM service_api_v1.topic_candidate_edge e
        WHERE source_key COLLATE "C" = %s
          AND NOT (target_key=ANY(%s::text[]))
        ORDER BY CASE candidate_tier
                   WHEN 'PRIMARY' THEN 0 ELSE 1
                 END,
                 score DESC NULLS LAST, target_key, edge_key
    """, (key, excluded)).fetchall()


def load_temporal_neighbors(conn, key, visited=()):
    # The deployed temporal view contains CONTENT_ERA and ERA_RELATION only.
    if not key.startswith(("content:", "era:")):
        return []
    excluded = sorted(set(visited) | {key})
    forward = """
        SELECT e.*, target_key AS neighbor_key,
               'forward' AS traversal_direction
        FROM service_api_v1.temporal_exploration_edge e
        WHERE source_key = %s
          AND source_key COLLATE "C" = %s
          AND NOT (target_key=ANY(%s::text[]))
    """
    reverse = """
        SELECT e.*, source_key AS neighbor_key,
               'reverse' AS traversal_direction
        FROM service_api_v1.temporal_exploration_edge e
        WHERE target_key = %s
          AND target_key COLLATE "C" = %s
          AND NOT (source_key=ANY(%s::text[]))
    """
    params = (key, key, excluded)
    if key.startswith("content:"):
        return _timed_execute(conn, "load_temporal_neighbors", forward, params).fetchall()
    return _timed_execute(conn, "load_temporal_neighbors", forward + " UNION ALL " + reverse,
                          params + params).fetchall()


def load_contextual_nodes(conn, keys):
    if not keys:
        return {}

    rows = _timed_execute(conn, "load_contextual_nodes", """
        SELECT node_key, node_type, node_subtype,
               native_id, display_label
        FROM service_api_v1.node
        WHERE node_key COLLATE "C" = ANY(%s::text[])
    """, (sorted(set(keys)),)).fetchall()

    return {r["node_key"]: r for r in rows}


def load_topic_concept_fallback(conn, key, visited=()):
    """Forward-only approved concept bridge, with an unvisited work beyond it."""
    if not key.startswith("topic:"):
        return []
    excluded = sorted(set(visited) | {key})
    rows = _timed_execute(conn, "fallback_edges", """
        SELECT e.*, e.target_key AS neighbor_key,
               'forward' AS traversal_direction
        FROM service_api_v1.topic_concept_fallback e
        WHERE e.source_key COLLATE "C" = %s
          AND NOT (e.target_key=ANY(%s::text[]))
        ORDER BY e.score DESC NULLS LAST, e.target_key, e.edge_key
    """, (key, excluded)).fetchall()
    selected = []
    checked = {}
    for edge in rows:
        target = edge["target_key"]
        if target not in checked:
            checked[target] = _timed_execute(conn, "fallback_reachability", """
                SELECT 1 FROM service_api_v1.semantic_edge c
                WHERE c.target_key COLLATE "C" = %s
                  AND c.edge_group='CONTENT_CONCEPT'
                  AND NOT (c.source_key=ANY(%s::text[]))
                LIMIT 1
            """, (target, excluded)).fetchone() is not None
        if checked[target]:
            selected.append(edge)
            if len(selected) == 3:
                break
    return selected


def load_contextual_neighbors(conn, key, visited=()):
    semantic = load_semantic_neighbors(conn, key, visited)
    temporal = load_temporal_neighbors(conn, key, visited)
    topic = (
        load_topic_candidates(conn, key, visited)
        if key.startswith("topic:") else []
    )

    return {
        "semantic": semantic,
        "temporal": temporal,
        "topic_candidate": topic,
    }


def select_contextual_pool_edges(groups):
    regular = groups["semantic"] + groups["temporal"]
    primary, expansion = {}, {}

    for e in sorted(groups["topic_candidate"], key=lambda e: (
        e["candidate_tier"] != "PRIMARY",
        -float(e["score"]), e["neighbor_key"]
    )):
        item = {
            **e,
            "edge_group": "TOPIC_RELATION",
            "relation_type": "RELATED_TOPIC",
            "traversal_direction": "forward",
        }
        if e["candidate_tier"] == "PRIMARY":
            primary.setdefault(e["neighbor_key"], item)
        elif e["candidate_tier"] == "EXPANSION":
            expansion.setdefault(e["neighbor_key"], item)

    regular_keys = {e["neighbor_key"] for e in regular}
    eligible_keys = regular_keys | set(primary)
    shortage = max(0, 3 - len(eligible_keys))

    fallback = [
        e for k, e in expansion.items()
        if k not in eligible_keys
    ][:shortage]

    return regular + list(primary.values())[:6] + fallback


def korean_concept(node):
    return node.get("node_type") == "CONCEPT" and any(
        "가" <= ch <= "힣" for ch in (node.get("display_label") or "")
    )


def load_concept_frequency(conn, keys):
    """Use published distinct-work frequency; live count for uncached keys."""
    keys = sorted(set(keys))
    if not keys:
        return {}
    degree = {r["key"]: r["df"] for r in _timed_execute(conn, "frequency_cached", """
        SELECT concept_key AS key, SUM(df)::bigint AS df
        FROM service_api_v1.contextual_frequency
        WHERE concept_key = ANY(%s::text[])
        GROUP BY concept_key
    """, (keys,))}
    missing = [k for k in keys if k not in degree]
    if missing:
        degree.update({r["key"]: r["df"] for r in _timed_execute(conn, "frequency_live", """
            SELECT u.key, d.df
            FROM unnest(%s::text[]) AS u(key)
            CROSS JOIN LATERAL (
                SELECT count(*) AS df
                FROM service_api_v1.semantic_edge e
                WHERE e.target_key=u.key
                  AND e.target_key COLLATE "C"=u.key
                  AND e.edge_group='CONTENT_CONCEPT'
            ) d
        """, (missing,))})
    return degree


def rank_contextual_neighbors(conn, key, visited=(), source_type=None, *, expandability_cache=None):
    from collections import defaultdict

    groups = load_contextual_neighbors(conn, key, visited)
    edges = select_contextual_pool_edges(groups)
    if key.startswith("topic:"):
        # Keep at least one concept bridge beside related topics, so a topic
        # root does not offer only topics. Topic candidates are not removed.
        present = {e["neighbor_key"] for e in edges}
        extra = [e for e in load_topic_concept_fallback(conn, key, visited)
                 if e["neighbor_key"] not in present]
        if len(present) >= 3 and extra:
            # A reserved bridge must not displace topics as a duplicate.
            overlapping = {
                r["left_key"] for r in _timed_execute(conn, "reserve_overlap", """
                    SELECT left_key FROM service_api_v1.contextual_overlap
                    WHERE left_key=ANY(%s::text[]) AND right_key=ANY(%s::text[])
                """, ([e["neighbor_key"] for e in extra], sorted(present)))
            }
            extra = [e for e in extra if e["neighbor_key"] not in overlapping]
        edges += extra[:max(3 - len(present), 1)]

    nodes = load_contextual_nodes(
        conn, [e["neighbor_key"] for e in edges]
    )

    # Only rank candidates with a visible service node.
    edges = [e for e in edges if e["neighbor_key"] in nodes]

    if not edges:
        return []

    concepts = [k for k in nodes if k.startswith("concept:")]
    ranking_concepts = sorted({e["neighbor_key"] for e in edges
                               if e.get("edge_group") == "CONTENT_CONCEPT"
                               and e["neighbor_key"].startswith("concept:")})

    display_tiers = {
        r["node_key"]: r["tier"] for r in _timed_execute(conn, "display_quality", """
            SELECT node_key,max(tier) AS tier
            FROM (
                SELECT node_key,tier
                FROM service_api_v1.contextual_display_quality
                WHERE tier=2 AND node_key=ANY(%s::text[])
                UNION ALL
                SELECT node_key,1 AS tier
                FROM service_api_v1.book_broad_concept
                WHERE %s AND node_key=ANY(%s::text[])
            ) q GROUP BY node_key
        """,(ranking_concepts,key.startswith("content:") and
              source_type=="book",ranking_concepts))
    } if ranking_concepts else {}

    # Frequency is used only for CONTENT_CONCEPT ranking from a content root.
    frequency_keys = sorted({e["neighbor_key"] for e in edges
                             if e.get("edge_group") == "CONTENT_CONCEPT"}) if key.startswith("content:") else []
    degree = load_concept_frequency(conn, frequency_keys)

    lanes = defaultdict(list)
    for e in edges:
        group = e.get("edge_group", "CONTENT_ERA")
        lanes[group].append(e)

    family_map = {
        "CONTENT_CONCEPT": "concept",
        "CONCEPT_RELATION": "concept",
        "TOPIC_CONCEPT": "concept",
        "CONTENT_TOPIC": "topic",
        "TOPIC_RELATION": "topic",
        "CONTENT_ERA": "era",
    }

    signal_keys = sorted({e["edge_key"] for e in edges
                          if e.get("edge_group", "CONTENT_ERA") not in
                          ("TOPIC_RELATION", "TOPIC_CONCEPT", "CONCEPT_RELATION", "CONTENT_ERA")})
    signals = {
        r["edge_key"]: r for r in _timed_execute(conn, "signals", """
            SELECT * FROM service_api_v1.contextual_signal
            WHERE edge_key=ANY(%s::text[])
        """, (signal_keys,))
    } if signal_keys else {}

    priorities = load_topic_priority(
        conn, [e for e in edges if e.get("edge_group") == "CONTENT_TOPIC"], signals
    ) if key.startswith("content:") else {}

    era_labels = {
        n["display_label"].strip().casefold()
        for n in nodes.values() if n["node_type"] == "ERA"
    }

    def priority(e, group):
        n = nodes[e["neighbor_key"]]
        cross = (
            source_type is not None
            and n["node_type"] == "CONTENT"
            and n["node_subtype"] != source_type
        )
        if group == "TOPIC_RELATION":
            return (e["candidate_tier"] != "PRIMARY", -float(e["score"]))
        if group == "TOPIC_CONCEPT":
            return (-float(e["score"] or 0), -int(korean_concept(n)), degree.get(e["neighbor_key"], 0))
        if group == "CONCEPT_RELATION":
            return (-float(e["score"]), -int(korean_concept(n)), degree.get(e["neighbor_key"], 0))
        if group == "CONTENT_CONCEPT":
            signal = signals.get(e["edge_key"], {})
            corroborated = signal.get("origin") == "BASE_AND_B03"
            rank = signal.get("source_rank") or ""
            rank = int(rank) if rank.isdecimal() else 999
            tier = max(display_tiers.get(n["node_key"],0),
                       1 if n["node_subtype"]=="GENERIC" else 0)
            return (tier, -int(corroborated),
                    -int(cross), rank, -int(korean_concept(n)),
                    degree.get(e["neighbor_key"], 0))
        if group == "CONTENT_ERA":
            return (
                e["relation_type"] in ("PARENT_ERA", "TEMPORAL_WITHIN"),
                e.get("era_tier") != "PRIMARY",
                e["era_kind"] != "EVENT",
                -int(cross)
            )
        signal = signals.get(e["edge_key"], {})
        if group == "CONTENT_TOPIC":
            return (signal.get("confidence") != "high",
                    priorities.get(e["neighbor_key"]) == "secondary",
                    signal.get("evidence_level") != "explicit",
                    -int(cross))
        return (signal.get("confidence") != "high",
                signal.get("evidence_level") != "explicit",
                -int(cross))

    relevance = {}
    if key.startswith("content:") and ranking_concepts:
        relevance = {
            r["concept_key"]: r["relevance"] for r in _timed_execute(conn, "relevance", """
                SELECT concept_key,relevance
                FROM service_api_v1.contextual_relevance
                WHERE content_key=%s AND concept_key=ANY(%s::text[])
            """,(key,ranking_concepts))
        }

    content_root = key.startswith("content:")
    reachable = contextual_expandable_keys(
        conn,
        {k for k, n in nodes.items()
         if n["node_type"] in ("CONCEPT", "TOPIC", "ERA")},
        set(visited) | {key}, cache=expandability_cache
    ) if content_root else set()

    def exploration_priority(e, group):
        target = e["neighbor_key"]
        n = nodes[target]
        original = priority(e, group)

        if not content_root:
            return original

        if group == "CONTENT_CONCEPT":
            df = degree.get(target, 0)
            rel = relevance.get(target)
            return (
                target not in reachable,
                original[0],
                original[1],
                rel is None,
                -float(rel or 0),
                df < 3,
                original[3],
                -int(korean_concept(n)),
                df,
            )

        if group == "CONTENT_TOPIC":
            return (target not in reachable, *original)

        return original

    work_relevance = {
        r["content_key"]: r["relevance"] for r in _timed_execute(conn, "concept_relevance", """
            SELECT content_key, relevance
            FROM service_api_v1.contextual_relevance
            WHERE concept_key=%s AND relevance > 0
        """, (key,))
    } if key.startswith("concept:") and lanes.get("CONTENT_CONCEPT") else {}

    families = defaultdict(list)
    for group, items in lanes.items():
        items.sort(key=lambda e: (
            exploration_priority(e, group), e["neighbor_key"]
        ))
        if group == "CONTENT_CONCEPT" and work_relevance:
            items[:] = interleave_by_relevance(items, work_relevance)

        for rank, e in enumerate(items, 1):
            families[family_map[group]].append((rank, e["neighbor_key"], e))

    references = defaultdict(list)
    for e in edges:
        references[e["neighbor_key"]].append(e)

    ranked = []
    for family, items in families.items():
        seen = set()
        for _, target, e in sorted(items, key=lambda x: (
            key.startswith("concept:") and not x[1].startswith("content:"),
            *x[:2]
        )):
            n = nodes[target]
            if (n["node_type"] == "CONCEPT"
                    and n["display_label"].strip().casefold() in era_labels):
                continue
            if target in seen:
                continue
            seen.add(target)
            rank = len(seen)
            ranked.append({
                "node": nodes[target],
                "family": family,
                "rank": rank,
                "edges": references[target],
                "base": 1.0 / rank,
            })
            if rank == 6:
                break

    ranked.sort(key=lambda c: (c["rank"], c["node"]["node_key"]))
    unique = {}
    for candidate in ranked:
        unique.setdefault(candidate["node"]["node_key"], candidate)
    ordered = list(unique.values())

    if content_root:
        ordered.sort(key=lambda c: (
            c["node"]["node_type"] in ("CONCEPT", "TOPIC")
            and c["node"]["node_key"] not in reachable
        ))


    # Keep B03-only overlaps in the pool until quality and reachability
    # have been compared. Evidence edges are not traversal edges.
    topics = [c["node"]["node_key"] for c in ordered
              if c["node"]["node_type"] == "TOPIC"]
    overlap_pairs = set()
    if key.startswith("content:") and topics and concepts:
        overlap_pairs = {
            frozenset((r["topic_key"], r["concept_key"]))
            for r in _timed_execute(conn, "topic_concept_overlap", """
                SELECT topic_key, concept_key
                FROM service_api_v1.topic_concept_overlap
                WHERE topic_key COLLATE "C"=ANY(%s::text[])
                  AND concept_key=ANY(%s::text[])
            """, (topics, concepts))
        }

    ids = [c["node"]["node_key"] for c in ordered]
    conflicts = {
        frozenset((r["left_key"],r["right_key"]))
        for r in _timed_execute(conn, "contextual_overlap", """
            SELECT left_key,right_key FROM service_api_v1.contextual_overlap
            WHERE left_key=ANY(%s::text[]) AND right_key=ANY(%s::text[])
        """,(ids,ids))
    } if len(ids) > 1 and any(not k.startswith("concept:") for k in ids) else set()
    # The serving graph owns concept identity. Relatedness and identical
    # display labels do not establish identity between distinct graph keys.
    conflicts = {pair for pair in conflicts if not (
        len(pair) == 2 and all(k.startswith("concept:") for k in pair)
    )}

    conflicts.update(overlap_pairs)
    # Only compare cross-type duplicates; preserve unrelated candidate order.
    by_key = {c["node"]["node_key"]: c for c in ordered}
    mixed = {pair for pair in conflicts if len(pair) == 2
             and all(k in by_key for k in pair)
             and {by_key[k]["node"]["node_type"] for k in pair}
                 == {"CONCEPT", "TOPIC"}}
    expandable = contextual_expandable_keys(
        conn, {k for pair in mixed for k in pair}, set(visited) | {key},
        cache=expandability_cache
    ) if mixed else set()
    return select_ranked_contextual(
        ordered, conflicts, expandable, key,
        reachable=reachable if content_root else None,
        topic_priorities=priorities,
    )


def select_ranked_contextual(
    ordered, conflicts, expandable, key, reachable=None, topic_priorities=None
):
    """Resolve mixed duplicates before the final six-candidate cap.

    Reachability is a binary graph-level signal, not a degree bonus.
    Existing family rank is an ordinal quality proxy, not a calibrated
    cross-family relevance score. Exact ties retain the earlier candidate.
    """
    def preference(c):
        return (c["node"]["node_key"] in expandable, -c["rank"])

    selected = []
    for c in ordered:
        target = c["node"]["node_key"]
        kind = c["node"]["node_type"]
        if key.startswith("concept:") and kind == "CONCEPT":
            if frozenset((key, target)) in conflicts:
                continue
            if any(x["node"]["node_type"] == "CONCEPT" for x in selected):
                continue
        overlaps = [x for x in selected if frozenset(
            (target, x["node"]["node_key"])) in conflicts]
        if overlaps:
            if not all({kind, x["node"]["node_type"]} == {"CONCEPT", "TOPIC"}
                       and preference(c) > preference(x) for x in overlaps):
                continue
            index = min(selected.index(x) for x in overlaps)
            selected = [x for x in selected if x not in overlaps]
            selected.insert(index, c)
        else:
            selected.append(c)
    if key.startswith("content:") and reachable is not None:
        weights = {
            "TOPIC": 1.50,
            "ERA": 1.25,
            "CONCEPT": 1.00,
        }

        def weighted_priority(c):
            n = c["node"]
            kind = n["node_type"]

            dead = (
                kind in ("CONCEPT", "TOPIC", "ERA")
                and n["node_key"] not in reachable
            )

            weight = weights.get(kind, 1.0)
            if kind == "TOPIC" and topic_priorities:
                weight = TOPIC_WEIGHT[topic_priorities.get(n["node_key"], "primary")]

            if kind == "ERA" and not any(
                e.get("era_tier") == "PRIMARY"
                for e in c["edges"]
            ):
                weight = 1.10

            score = weight / c["rank"]

            return (dead, -score)

        selected.sort(key=weighted_priority)

    return selected[:6]


CONTEXTUAL_ROLES = {
    "TOPIC_CONCEPT_FALLBACK": ("related_concept", "관련 개념", "관련 토픽"),
    "RELATED_TOPIC": ("related_topic", "유사 토픽", "유사 토픽"),
    "HAS_CONCEPT": ("concept", "관련 개념", "관련 작품"),
    "HAS_TOPIC": ("topic", "주요 토픽", "토픽 출처 작품"),
    "RELATED_CONCEPT": ("related_concept", "관련 개념", "관련 개념"),
    "RELATED_CO_TOPIC": ("related_co_topic", "공통 소재", "공통 소재"),
    "PARENT_ERA": (
        "era", "상위 시대·사건", "하위 시대·사건"
    ),
    "TEMPORAL_WITHIN": (
        "era", "상위 시간 범위", "세부 시간 범위"
    ),
    "ERA_CONTEXT_ASSOCIATION": (
        "era", "관련 시대·사건", "역사적 맥락 관련 작품"
    ),
    "ERA_ASSOCIATION": ("era", "시대적 배경", "해당 시대 배경 작품"),
}


def get_contextual_candidates(conn, path, visited_node_keys=(),
                              source_type=None, *, expandability_cache=None):
    current = path[-1]
    visited = set(path) | set(visited_node_keys)

    ranked = rank_contextual_neighbors(
        conn, current, visited, source_type, expandability_cache=expandability_cache
    )

    result = []

    for item in ranked:
        n = item["node"]
        kind = n["node_type"].lower()
        ident = n["native_id"]

        if kind in ("content", "topic"):
            ident = int(ident)

        node = {
            "key": n["node_key"],
            "kind": kind,
            "id": ident,
            "label": n["display_label"],
        }

        if kind == "content":
            node["content_type"] = n["node_subtype"]
        else:
            node[f"{kind}_type"] = n["node_subtype"]

        relations = []

        for edge in item["edges"]:
            role, forward_label, reverse_label = (
                CONTEXTUAL_ROLES[edge["relation_type"]]
            )
            forward = edge["traversal_direction"] == "forward"

            relations.append({
                "role": role,
                "role_label": forward_label if forward else reverse_label,
                "direction": edge["traversal_direction"],
                "edge_refs": [{
                    "table": "graph_store_v1.edge",
                    "id": edge["edge_key"],
                }],
                "relation_basis": (
                    "ERA_RELATION"
                    if edge["relation_type"] in (
                        "PARENT_ERA", "TEMPORAL_WITHIN"
                    )
                    else edge.get("edge_group", "CONTENT_ERA")
                ),
                "score": item["base"],
                "candidate_tier": edge.get("candidate_tier"),
                "source_score": edge.get("score"),
            })

        result.append({
            "node": node,
            "from_key": current,
            "depth": len(path),
            "provider": "contextual",
            "source_content_type": source_type,
            "diversity_group": item["family"],
            "score": {
                "raw": item["base"],
                "base": item["base"],
                "calibrated": None,
                "version": "contextual-v1",
                "features": {
                    "primary_role": relations[0]["role"],
                    "family_rank": item["rank"],
                },
            },
            "relations": relations,
        })

    return result


def contextual_edge_refs(conn, left, right):
    if left == right:
        return []

    refs = set()

    for view in ("semantic_edge", "temporal_exploration_edge"):
        if view == "temporal_exploration_edge" and not (
            left.startswith(("content:", "era:")) and right.startswith(("content:", "era:"))
            and (left.startswith("era:") or right.startswith("era:"))
        ):
            continue
        rows = _timed_execute(conn, "path_edge_refs", f"""
            SELECT edge_key
            FROM service_api_v1.{view}
            WHERE source_key COLLATE "C"=%s AND target_key=%s

            UNION ALL

            SELECT edge_key
            FROM service_api_v1.{view}
            WHERE target_key COLLATE "C"=%s AND source_key=%s
        """, (left, right, left, right))

        refs.update(r["edge_key"] for r in rows)

    if left.startswith("topic:") and right.startswith("topic:"):
        refs.update(r["edge_key"] for r in _timed_execute(conn, "path_topic_refs", """
            SELECT edge_key FROM service_api_v1.topic_candidate_edge
            WHERE source_key COLLATE "C"=%s AND target_key=%s
        """, (left, right)))

    if left.startswith("topic:") and right.startswith("concept:"):
        refs.update(r["edge_key"] for r in _timed_execute(conn, "path_fallback_refs", """
            SELECT edge_key FROM service_api_v1.topic_concept_fallback
            WHERE source_key COLLATE "C"=%s AND target_key=%s
        """, (left, right)))

    return [
        {"table": "graph_store_v1.edge", "id": key}
        for key in sorted(refs)
    ]


def contextual_expandable_keys(conn, keys, visited=(), *, cache=None):
    """Reuse positive and negative results within one exploration request only."""
    from time import perf_counter

    keys = set(keys)
    excluded = tuple(sorted(set(visited)))
    if cache is None:
        cache = {}
    missing = {k for k in keys if (excluded, k) not in cache}
    if missing:
        started = perf_counter()
        found = _query_contextual_expandable_keys(conn, missing, excluded)
        cache.update({(excluded, k): k in found for k in missing})
        log.debug(f"[PHASE] contextual_reachability_sql: {perf_counter()-started:.4f}s | checked={len(missing)} | reused={len(keys)-len(missing)}")
    return {k for k in keys if cache[(excluded, k)]}


def _query_contextual_expandable_keys(conn, keys, visited=()):
    keys = sorted(set(keys))
    excluded = sorted(set(visited))
    result = set()

    if not keys:
        return result

    for view in ("semantic_edge", "temporal_exploration_edge"):
        remaining = [k for k in keys if k not in result]
        if view == "temporal_exploration_edge":
            remaining = [k for k in remaining if k.startswith(("content:", "era:"))]
        if not remaining:
            continue
        rows = _timed_execute(conn, "expandability_edges", f"""
            SELECT u.key
            FROM unnest(%s::text[]) AS u(key)
            CROSS JOIN LATERAL (
                (SELECT 1 FROM service_api_v1.{view} e
                 WHERE e.source_key=u.key
                   AND e.source_key COLLATE "C"=u.key
                   AND e.target_key<>u.key
                   AND NOT (e.target_key=ANY(%s::text[]))
                 LIMIT 1)
                UNION ALL
                (SELECT 1 FROM service_api_v1.{view} e
                 WHERE e.target_key=u.key
                   AND e.target_key COLLATE "C"=u.key
                   AND e.source_key<>u.key
                   AND NOT (e.source_key=ANY(%s::text[]))
                 LIMIT 1)
                LIMIT 1
            ) AS matched
        """, (remaining, excluded, excluded))
        result.update(r["key"] for r in rows)

    remaining = [k for k in keys if k not in result]
    if remaining:
        result.update(r["key"] for r in _timed_execute(conn, "expandability_topics", """
            SELECT u.key
            FROM unnest(%s::text[]) AS u(key)
            CROSS JOIN LATERAL (
                SELECT 1 FROM service_api_v1.topic_candidate_edge e
                WHERE e.source_key=u.key
                   AND e.source_key COLLATE "C"=u.key
                  AND e.target_key<>u.key
                  AND NOT (e.target_key=ANY(%s::text[]))
                LIMIT 1
            ) AS matched
        """, (remaining, excluded)))

    remaining = [k for k in keys if k.startswith("topic:") and k not in result]
    for key in remaining:
        if load_topic_concept_fallback(conn, key, excluded):
            result.add(key)
    return result


def validate_mixed_path(conn, path, structured, validate_structured):
    from service.common.work_identity import normalize_work_keys
    from service.common.exploration_policy import MAX_PATH_NODES

    if not 1 <= len(path) <= MAX_PATH_NODES:
        raise ValueError("Invalid path length")

    def is_structured(key):
        return key.startswith(("content:", "entity:"))

    if all(is_structured(k) for k in path):
        return validate_structured(conn, path)

    keys = [k for k in path if is_structured(k)]
    normalized = iter(
        normalize_work_keys(conn, structured, keys) if keys else []
    )

    path = [
        next(normalized) if is_structured(k) else k
        for k in path
    ]

    if len(set(path)) != len(path):
        raise ValueError("Repeated canonical node")

    contextual = [k for k in path if not is_structured(k)]
    nodes = load_contextual_nodes(conn, contextual)

    for key in contextual:
        kind = key.partition(":")[0]
        if (kind not in ("concept", "topic", "era")
                or key not in nodes
                or nodes[key]["node_type"].lower() != kind):
            raise ValueError("Invalid contextual node")

    source_type = None
    segment = []

    for key in path + [None]:
        if key is not None and is_structured(key):
            segment.append(key)
        elif segment:
            validated, media = validate_structured(conn, segment)
            if validated != segment:
                raise ValueError("Unexpected normalization")
            if media is not None:
                source_type = media
            segment = []

    for left, right in zip(path, path[1:]):
        if is_structured(left) and is_structured(right):
            continue
        if not contextual_edge_refs(conn, left, right):
            raise ValueError("Invalid contextual relation")

    return path, source_type
