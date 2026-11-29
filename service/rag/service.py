
"""
RAG 04: Explanation orchestration and caching.

- Selective LLM generation
- Candidate-level cache
- Batch generation for cache misses
- TTL and LRU eviction
- Stable database evidence references
- No database writes
"""

import os

from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
from threading import RLock
from time import monotonic, perf_counter

from service.rag.config import (
    API_URL,
    MODEL_NAME,
    PROMPT_VERSION,
    GENERATOR_VERSION,
)

from service.rag.context_builder import (
    build_explanation_context,
    serialize_context,
)

from service.rag.generator import (
    generate_explanations,
    validate_answer,
)


# =========================================================
# 1. Configuration
# =========================================================

SERVICE_VERSION = "rag-service-v2"

POLICY_VERSION = "structured-rule-explanation-v2"

CACHE_MAX_SIZE = 512

CACHE_TTL_SECONDS = 24 * 60 * 60


def llm_enabled():

    return os.getenv(
        "RAG_LLM_ENABLED",
        "false",
    ).strip().lower() in {
        "true",
        "1",
        "yes",
        "on",
    }


# =========================================================
# 2. TTL + LRU cache
# =========================================================

class ExplanationCache:

    def __init__(
        self,
        max_size=CACHE_MAX_SIZE,
        ttl_seconds=CACHE_TTL_SECONDS,
        clock=monotonic,
    ):

        if max_size <= 0 or ttl_seconds <= 0:
            raise ValueError(
                "Invalid cache configuration"
            )

        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self.clock = clock

        self._items = OrderedDict()
        self._lock = RLock()

    def get(self, key):

        with self._lock:

            item = self._items.get(key)

            if item is None:
                return None

            expires_at, value = item

            if self.clock() >= expires_at:

                del self._items[key]

                return None

            self._items.move_to_end(key)

            return deepcopy(value)

    def put(self, key, value):

        with self._lock:

            self._items[key] = (
                self.clock() + self.ttl_seconds,
                deepcopy(value),
            )

            self._items.move_to_end(key)

            while len(self._items) > self.max_size:

                self._items.popitem(
                    last=False
                )

    def clear(self):

        with self._lock:
            self._items.clear()

    def __len__(self):

        with self._lock:

            now = self.clock()

            expired = [
                key
                for key, (expires_at, _)
                in self._items.items()
                if expires_at <= now
            ]

            for key in expired:
                del self._items[key]

            return len(self._items)


EXPLANATION_CACHE = ExplanationCache()


# =========================================================
# 3. Generation policy
# =========================================================

def choose_generation_policy(
    retrieval_result,
    candidate,
):

    return "rule_based", "structured_relation"


# =========================================================
# 4. Candidate-specific retrieval subset
# =========================================================

def subset_retrieval(
    retrieval_result,
    candidate_keys,
):

    requested = set(candidate_keys)

    if len(requested) != len(candidate_keys):

        raise ValueError(
            "Duplicate candidate keys"
        )

    candidate_map = {
        candidate["candidate_key"]: candidate
        for candidate in retrieval_result["candidates"]
    }

    if not requested.issubset(candidate_map):

        raise ValueError(
            "Unknown candidate key"
        )

    candidates = [
        candidate_map[key]
        for key in candidate_keys
    ]

    node_keys = list(
        retrieval_result["path"]
    ) + list(candidate_keys)

    return {
        "retrieval_version": (
            retrieval_result["retrieval_version"]
        ),
        "provider_scope": (
            retrieval_result["provider_scope"]
        ),
        "path": list(
            retrieval_result["path"]
        ),
        "current_key": (
            retrieval_result["current_key"]
        ),
        "nodes": {
            key: retrieval_result["nodes"][key]
            for key in node_keys
        },
        "path_relations": (
            retrieval_result["path_relations"]
        ),
        "candidates": candidates,
    }


# =========================================================
# 5. Stable cache key
# =========================================================

def build_cache_key(
    retrieval_result,
    candidate_key,
):

    subset = subset_retrieval(
        retrieval_result,
        [candidate_key],
    )

    bundle = build_explanation_context(
        subset
    )

    material = {
        "service_version": SERVICE_VERSION,
        "policy_version": POLICY_VERSION,
        "prompt_version": PROMPT_VERSION,
        "generator_version": GENERATOR_VERSION,
        "api_url": API_URL,
        "configured_model": MODEL_NAME,
        "context_hash": bundle["context_hash"],

        # Include actual database identifiers.
        # This prevents identical labels from
        # sharing an incorrect explanation.
        "path": subset["path"],
        "candidate_key": candidate_key,

        # Include original evidence and edge IDs.
        "retrieval": subset,
    }

    serialized = serialize_context(
        material
    )

    return sha256(
        serialized.encode("utf-8")
    ).hexdigest()


# =========================================================
# 6. Resolve temporary references
# =========================================================

def resolve_explanation(
    item,
    context_bundle,
):

    registry = context_bundle[
        "evidence_registry"
    ]

    visible_refs = set(
        context_bundle["visible_evidence_refs"]
    )

    requested_evidence = set(
        item["evidence_refs"]
    )

    if not requested_evidence.issubset(
        visible_refs
    ):

        raise ValueError(
            "Invisible evidence reference"
        )

    facts = []

    evidence = {}

    for fact_ref in item["fact_refs"]:

        relation = registry[fact_ref]

        facts.append({
            "from_key": relation["from_key"],
            "to_key": relation["to_key"],
            "role": relation["role"],
            "original_type": relation.get("original_type"),
            "original_type_sources": relation.get("original_type_sources", []),
            "content_entity_ids": list(
                relation["content_entity_ids"]
            ),
        })

        for source in relation[
            "selected_evidence"
        ]:

            if source["ref"] not in requested_evidence:
                continue

            evidence_id = source["evidence_id"]

            evidence[evidence_id] = {
                "evidence_id": evidence_id,
                "evidence_type": source["evidence_type"],
                "source_name": source["source_name"],
                "source_ref": source["source_ref"],
                "source_group": source["source_group"],
                "evidence_text": source["evidence_text"],
                "quote_valid": source["quote_valid"],
            }

    return {
        "candidate_key": item["candidate_key"],
        "explanation": item["explanation"],
        "generation_source": item["generation_source"],
        "facts": facts,
        "evidence": [
            evidence[key]
            for key in sorted(evidence)
        ],
    }


# =========================================================
# 7. Generate a candidate group
# =========================================================

def generate_group(
    retrieval_result,
    candidate_keys,
    *,
    use_llm,
    client=None,
    api_key=None,
):

    if not candidate_keys:
        return [], None

    subset = subset_retrieval(
        retrieval_result,
        candidate_keys,
    )

    bundle = build_explanation_context(
        subset
    )

    generated = generate_explanations(
        bundle,
        use_llm=use_llm,
        client=client,
        api_key=api_key,
    )

    # The generator already validates its output.
    # Validate again at the service boundary.
    validated = validate_answer(
        {
            "explanations": [
                {
                    "candidate_ref": item["candidate_ref"],
                    "explanation": item["explanation"],
                    "fact_refs": item["fact_refs"],
                    "evidence_refs": item["evidence_refs"],
                }
                for item in generated["explanations"]
            ]
        },
        bundle,
    )

    resolved = []

    for item in validated:

        item["candidate_key"] = (
            bundle["candidate_registry"][
                item["candidate_ref"]
            ]
        )

        item["generation_source"] = (
            generated["generation_source"]
        )

        resolved.append(
            resolve_explanation(
                item,
                bundle,
            )
        )

    return resolved, generated


# =========================================================
# 8. Main explanation service
# =========================================================

def explain_candidates(
    retrieval_result,
    *,
    mode="auto",
    enable_llm=None,
    cache=None,
    client=None,
    api_key=None,
):

    started = perf_counter()

    if mode not in {
        "auto",
        "rule_based",
        "llm",
    }:

        raise ValueError(
            "Unsupported explanation mode"
        )

    # This service currently supports structured relations only.
    enable_llm = False

    if cache is None:

        cache = EXPLANATION_CACHE

    candidates = retrieval_result[
        "candidates"
    ]

    if not 1 <= len(candidates) <= 5:

        raise ValueError(
            "Invalid candidate count"
        )

    ordered_keys = [
        candidate["candidate_key"]
        for candidate in candidates
    ]

    if len(set(ordered_keys)) != len(ordered_keys):

        raise ValueError(
            "Duplicate candidates"
        )

    policies = {}

    cache_keys = {}

    resolved = {}

    rule_keys = []

    llm_keys = []

    cache_hits = 0

    # -----------------------------------------------------
    # 8-1. Decide generation policy
    # -----------------------------------------------------

    for candidate in candidates:

        key = candidate["candidate_key"]

        method, reason = choose_generation_policy(
            retrieval_result,
            candidate,
        )

        if mode == "rule_based":

            method = "rule_based"
            reason = "rule_based_requested"

        elif mode == "llm":

            method = "rule_based"
            reason = "structured_llm_disabled"

        policies[key] = {
            "method": method,
            "reason": reason,
        }

        if method == "rule_based":

            rule_keys.append(key)

            continue

        # -------------------------------------------------
        # 8-2. Candidate-level cache lookup
        # -------------------------------------------------

        cache_key = build_cache_key(
            retrieval_result,
            key,
        )

        cache_keys[key] = cache_key

        cached = cache.get(
            cache_key
        )

        if cached is not None:

            cached["cache_hit"] = True

            cached["policy_reason"] = reason

            resolved[key] = cached

            cache_hits += 1

            continue

        if not enable_llm:

            policies[key]["reason"] = (
                "llm_disabled"
            )

            rule_keys.append(key)

        else:

            llm_keys.append(key)

    # -----------------------------------------------------
    # 8-3. Generate rule-based explanations
    # -----------------------------------------------------

    if rule_keys:

        rule_results, _ = generate_group(
            retrieval_result,
            rule_keys,
            use_llm=False,
        )

        for item in rule_results:

            key = item["candidate_key"]

            item["cache_hit"] = False

            item["policy_reason"] = (
                policies[key]["reason"]
            )

            item["model"] = None

            item["fallback_reason"] = (
                "llm_disabled"
                if policies[key]["reason"] == "llm_disabled"
                else None
            )

            resolved[key] = item

    # -----------------------------------------------------
    # 8-4. Generate all uncached LLM candidates
    #      in one API request
    # -----------------------------------------------------

    generation = None

    if llm_keys:

        llm_results, generation = generate_group(
            retrieval_result,
            llm_keys,
            use_llm=True,
            client=client,
            api_key=api_key,
        )

        for item in llm_results:

            key = item["candidate_key"]

            item["cache_hit"] = False

            item["policy_reason"] = (
                policies[key]["reason"]
            )

            item["model"] = generation["model"]

            item["fallback_reason"] = (
                generation["fallback_reason"]
            )

            resolved[key] = item

            # Cache successful LLM outputs only.
            if item["generation_source"] == "llm":

                cache.put(
                    cache_keys[key],
                    item,
                )

    # -----------------------------------------------------
    # 8-5. Restore original candidate order
    # -----------------------------------------------------

    explanations = [
        resolved[key]
        for key in ordered_keys
    ]

    llm_count = sum(
        item["generation_source"] == "llm"
        for item in explanations
    )

    rule_count = (
        len(explanations) - llm_count
    )

    if llm_count and rule_count:

        source = "hybrid"

    elif llm_count:

        source = "llm"

    else:

        source = "rule_based"

    generation_metrics = (
        generation["metrics"]
        if generation
        else {}
    )

    return {
        "service_version": SERVICE_VERSION,
        "policy_version": POLICY_VERSION,
        "prompt_version": PROMPT_VERSION,
        "path": list(retrieval_result["path"]),
        "current_key": retrieval_result["current_key"],
        "mode": mode,
        "llm_enabled": bool(enable_llm),
        "generation_source": source,
        "explanations": explanations,
        "metrics": {
            "candidate_count": len(explanations),
            "llm_count": llm_count,
            "rule_based_count": rule_count,
            "cache_hits": cache_hits,
            "cache_size": len(cache),
            "llm_requested_count": len(llm_keys),
            "api_calls": generation_metrics.get(
                "api_calls",
                0,
            ),
            "prompt_chars": generation_metrics.get(
                "prompt_chars",
                0,
            ),
            "api_elapsed_seconds": generation_metrics.get(
                "api_elapsed_seconds",
                0.0,
            ),
            "usage": generation_metrics.get(
                "usage",
                {
                    "prompt_tokens": None,
                    "completion_tokens": None,
                    "total_tokens": None,
                },
            ),
            "elapsed_seconds": round(
                perf_counter() - started,
                6,
            ),
        },
    }
