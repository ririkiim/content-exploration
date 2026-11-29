
"""
RAG 02: Compact explanation context construction.

- No database access
- No LLM calls
- Preserve verified relation facts
- Remove unnecessary internal metadata
- Maintain evidence references
- Enforce serialized context size limit
"""

import json
import html

from copy import deepcopy
from hashlib import sha256
from time import perf_counter


CONTEXT_VERSION = "structured-context-v2"

MAX_CONTEXT_CHARS = 6000
MAX_OVERVIEW_CHARS = 200
MAX_EVIDENCE_CHARS = 120
MAX_EVIDENCE_PER_ROLE = 2


ROLE_LABELS = {
    "cast": "출연 배우",
    "director": "감독",
    "screenwriter": "각본가",
    "author": "저자",
    "original_author": "원작자",
    "original_story": "원작 작품",
    "represents_work": "동일 작품",
    "genre": "장르",
}


# =========================================================
# 1. Text utilities
# =========================================================

def clean_text(value, max_chars=None):

    if value is None:
        return None

    text = " ".join(
        html.unescape(str(value)).split()
    )

    if not text:
        return None

    if max_chars is not None:

        if max_chars <= 0:
            return None

        if len(text) > max_chars:
            text = (
                text[:max_chars - 1].rstrip()
                + "…"
            )

    return text


def serialize_context(context):

    return json.dumps(
        context,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def context_length(context):

    return len(
        serialize_context(context)
    )


# =========================================================
# 2. Compact node representation
# =========================================================

def compact_node(node, node_ref):

    result = {
        "ref": node_ref,
        "label": node["label"],
        "kind": node["kind"],
    }

    if node["kind"] == "content":

        result["content_type"] = (
            node["content_type"]
        )

        if node.get("release_year") is not None:

            result["release_year"] = (
                node["release_year"]
            )

        overview = clean_text(
            node.get("overview"),
            MAX_OVERVIEW_CHARS,
        )

        if overview:

            result["overview"] = overview

    elif node["kind"] == "entity":

        result["entity_type"] = (
            node["entity_type"]
        )

    else:

        raise ValueError(
            "Unsupported node kind"
        )

    return result


# =========================================================
# 3. Compact relation representation
# =========================================================

def compact_relation(
    relation,
    node_refs,
    evidence_registry,
    evidence_lookup,
):

    from_key = relation["from_key"]
    to_key = relation["to_key"]

    direction = relation["direction"]

    if direction == "content_to_entity":

        content_ref = node_refs[from_key]
        entity_ref = node_refs[to_key]

    elif direction == "entity_to_content":

        content_ref = node_refs[to_key]
        entity_ref = node_refs[from_key]

    else:

        raise ValueError(
            "Unsupported relation direction"
        )

    facts = []

    for group in relation["relations"]:

        role = group["role"]

        if role not in ROLE_LABELS:

            raise ValueError(
                f"Unsupported relation role: {role}"
            )

        physical_edges = group["edges"]

        if not physical_edges:

            raise ValueError(
                "Relation has no physical edges"
            )

        edge_ids = sorted({
            edge["content_entity_id"]
            for edge in physical_edges
        })

        # Preserve all physical edge references
        # outside the LLM context.
        available_evidence = []

        seen = set()

        for edge in physical_edges:

            for evidence in edge["evidence"]:

                evidence_id = evidence["evidence_id"]

                if evidence_id in seen:
                    continue

                if evidence.get("quote_valid") is False:
                    continue

                seen.add(evidence_id)

                available_evidence.append(
                    evidence
                )

        # Prefer evidence with meaningful text.
        available_evidence.sort(
            key=lambda item: (
                not bool(
                    clean_text(
                        item.get("evidence_text")
                    )
                ),
                item.get("source_name") or "",
                item["evidence_id"],
            )
        )

        selected = []

        seen_sources = set()

        # First pass: source diversity.
        for evidence in available_evidence:

            source = evidence.get("source_name")

            if source in seen_sources:
                continue

            selected.append(evidence)
            seen_sources.add(source)

            if len(selected) >= MAX_EVIDENCE_PER_ROLE:
                break

        # Second pass: fill remaining slots.
        selected_ids = {
            item["evidence_id"]
            for item in selected
        }

        for evidence in available_evidence:

            if len(selected) >= MAX_EVIDENCE_PER_ROLE:
                break

            if evidence["evidence_id"] in selected_ids:
                continue

            selected.append(evidence)
            selected_ids.add(
                evidence["evidence_id"]
            )

        fact_ref = (
            f"R{len(evidence_registry) + 1}"
        )

        fact = {
            "ref": fact_ref,
            "content": content_ref,
            "entity": entity_ref,
            "role": role,
            "role_label": ROLE_LABELS[role],
        }

        if role == "original_story":
            types = {edge.get("original_type") for edge in physical_edges}
            if len(types) == 1 and None not in types:
                fact["original_type"] = next(iter(types))

        compact_evidence = []

        for evidence in selected:

            evidence_id = evidence["evidence_id"]

            if evidence_id not in evidence_lookup:

                evidence_ref = (
                    f"E{len(evidence_lookup) + 1}"
                )

                evidence_lookup[evidence_id] = (
                    evidence_ref
                )

            evidence_ref = evidence_lookup[
                evidence_id
            ]

            item = {
                "ref": evidence_ref,
                "source": (
                    evidence.get("source_name")
                    or "unknown"
                ),
            }

            text = clean_text(
                evidence.get("evidence_text"),
                MAX_EVIDENCE_CHARS,
            )

            if text and role != "represents_work":
                item["text"] = text

            compact_evidence.append(item)

        if compact_evidence:

            fact["evidence"] = compact_evidence

        # Internal registry is not sent to the LLM.
        evidence_registry[fact_ref] = {
            "from_key": from_key,
            "to_key": to_key,
            "role": role,
            "content_entity_ids": edge_ids,
            "original_type": fact.get("original_type"),
            "original_type_sources": [source for edge in physical_edges for source in edge.get("original_type_sources", [])] if fact.get("original_type") else [],
            "available_evidence": deepcopy(
                available_evidence
            ),
            "selected_evidence": [
                {
                    "ref": evidence_lookup[
                        item["evidence_id"]
                    ],
                    **deepcopy(item),
                }
                for item in selected
            ],
        }

        facts.append(fact)

    if not facts:

        raise ValueError(
            "Relation has no verified facts"
        )

    return {
        "from": node_refs[from_key],
        "to": node_refs[to_key],
        "facts": facts,
    }


# =========================================================
# 4. Context budget enforcement
# =========================================================

def iter_facts(context):

    for relation in context["path_relations"]:

        yield from relation["facts"]

    for candidate in context["candidates"]:

        yield from candidate["relation"]["facts"]


def enforce_budget(context, max_chars):

    actions = []

    if context_length(context) <= max_chars:
        return actions

    # Step 1: shorten optional overviews.
    for node in context["nodes"]:

        if "overview" in node:

            node["overview"] = clean_text(
                node["overview"],
                80,
            )

    actions.append(
        "shortened_overviews"
    )

    if context_length(context) <= max_chars:
        return actions

    # Step 2: remove optional overviews.
    for node in context["nodes"]:

        node.pop("overview", None)

    actions.append(
        "removed_overviews"
    )

    if context_length(context) <= max_chars:
        return actions

    # Step 3: shorten evidence text.
    for fact in iter_facts(context):

        for evidence in fact.get("evidence", []):

            if "text" in evidence:

                evidence["text"] = clean_text(
                    evidence["text"],
                    40,
                )

    actions.append(
        "shortened_evidence_text"
    )

    if context_length(context) <= max_chars:
        return actions

    # Step 4: preserve evidence source/reference,
    # remove optional evidence text.
    for fact in iter_facts(context):

        for evidence in fact.get("evidence", []):

            evidence.pop("text", None)

    actions.append(
        "removed_evidence_text"
    )

    if context_length(context) <= max_chars:
        return actions

    # Step 5: retain one supporting evidence
    # reference per fact.
    for fact in iter_facts(context):

        if "evidence" in fact:

            fact["evidence"] = (
                fact["evidence"][:1]
            )

    actions.append(
        "limited_evidence_references"
    )

    if context_length(context) <= max_chars:
        return actions

    # Never silently discard path or candidate facts.
    raise ValueError(
        "Required relation facts exceed context budget"
    )


# =========================================================
# 5. Main context builder
# =========================================================

def build_explanation_context(
    retrieval_result,
    *,
    max_chars=MAX_CONTEXT_CHARS,
):

    started = perf_counter()

    if (
        isinstance(max_chars, bool)
        or not isinstance(max_chars, int)
        or max_chars <= 0
    ):

        raise ValueError(
            "Invalid context size limit"
        )

    if retrieval_result["provider_scope"] != "structured_only":

        raise ValueError(
            "Unsupported retrieval provider"
        )

    path = retrieval_result["path"]

    candidates = retrieval_result["candidates"]

    if not 1 <= len(path) <= 3:

        raise ValueError(
            "Invalid explanation path"
        )

    if not 1 <= len(candidates) <= 5:

        raise ValueError(
            "Invalid candidate count"
        )

    candidate_keys = [
        candidate["candidate_key"]
        for candidate in candidates
    ]

    ordered_keys = path + candidate_keys

    if len(set(ordered_keys)) != len(ordered_keys):

        raise ValueError(
            "Duplicate explanation nodes"
        )

    if len(retrieval_result["path_relations"]) != len(path) - 1:

        raise ValueError(
            "Invalid path relation count"
        )

    # Validate path relation endpoints.
    for relation, left, right in zip(
        retrieval_result["path_relations"],
        path,
        path[1:],
    ):

        if (
            relation["from_key"] != left
            or relation["to_key"] != right
        ):

            raise ValueError(
                "Path relation endpoint mismatch"
            )

    # Validate candidate relation endpoints.
    for candidate in candidates:

        relation = candidate["relation"]

        if (
            relation["from_key"] != path[-1]
            or relation["to_key"]
                != candidate["candidate_key"]
        ):

            raise ValueError(
                "Candidate relation endpoint mismatch"
            )

    node_refs = {
        key: f"N{index + 1}"
        for index, key in enumerate(
            ordered_keys
        )
    }

    evidence_registry = {}
    evidence_lookup = {}

    nodes = [
        compact_node(
            retrieval_result["nodes"][key],
            node_refs[key],
        )
        for key in ordered_keys
    ]

    path_relations = [
        compact_relation(
            relation,
            node_refs,
            evidence_registry,
            evidence_lookup,
        )
        for relation in retrieval_result[
            "path_relations"
        ]
    ]

    compact_candidates = []

    for index, candidate in enumerate(
        candidates,
        start=1,
    ):

        compact_candidates.append({
            "candidate_ref": f"C{index}",
            "node": node_refs[
                candidate["candidate_key"]
            ],
            "relation": compact_relation(
                candidate["relation"],
                node_refs,
                evidence_registry,
                evidence_lookup,
            ),
        })

    context = {
        "version": CONTEXT_VERSION,
        "nodes": nodes,
        "path": [
            node_refs[key]
            for key in path
        ],
        "current": node_refs[path[-1]],
        "path_relations": path_relations,
        "candidates": compact_candidates,
    }

    before_budget = context_length(
        context
    )

    budget_actions = enforce_budget(
        context,
        max_chars,
    )

    context_json = serialize_context(
        context
    )

    retrieval_chars = len(
        serialize_context(
            retrieval_result
        )
    )

    context_chars = len(context_json)

    # Stable for identical serialized contexts.
    # Model/prompt version will be added later
    # to the generation cache key.
    context_hash = sha256(
        context_json.encode("utf-8")
    ).hexdigest()

    visible_evidence_refs = sorted({
        evidence["ref"]
        for fact in iter_facts(context)
        for evidence in fact.get(
            "evidence",
            [],
        )
    })

    return {
        "context_version": CONTEXT_VERSION,

        # Only this context is sent to the LLM.
        "context": context,
        "context_json": context_json,
        "context_hash": context_hash,

        # Server-side reference mappings.
        "node_registry": {
            ref: key
            for key, ref in node_refs.items()
        },

        "candidate_registry": {
            f"C{index}": key
            for index, key in enumerate(
                candidate_keys,
                start=1,
            )
        },

        "evidence_registry": evidence_registry,

        "visible_evidence_refs": (
            visible_evidence_refs
        ),

        "metrics": {
            "retrieval_chars": retrieval_chars,
            "before_budget_chars": before_budget,
            "context_chars": context_chars,
            "max_context_chars": max_chars,
            "reduction_pct": round(
                100 * (
                    1 - context_chars
                    / max(retrieval_chars, 1)
                ),
                2,
            ),
            "candidate_count": len(
                compact_candidates
            ),
            "fact_count": len(
                evidence_registry
            ),
            "budget_actions": budget_actions,
            "elapsed_seconds": round(
                perf_counter() - started,
                6,
            ),
        },
    }
