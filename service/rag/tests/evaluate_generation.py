
"""
RAG 05: Controlled explanation evaluation.

Default:
    python -m service.rag.tests.evaluate_generation

Live evaluation:
    python -m service.rag.tests.evaluate_generation --live

Maximum real HTTP requests: 4

No database writes.
No output files.
No automatic retries.
"""

import argparse
import json

from time import perf_counter

import httpx
import psycopg

from psycopg.rows import dict_row

from service.personalization.db import database_url

from service.rag.config import (
    API_URL,
    get_api_key,
)

from service.rag.retrieval import (
    retrieve_explanation_context,
)

from service.rag.service import (
    ExplanationCache,
    explain_candidates,
    subset_retrieval,
)


# =========================================================
# 1. Evaluation configuration
# =========================================================

MAX_REAL_CALLS = 4


SCENARIOS = [
    {
        "name": "01. Simple relation",
        "path": ["entity:120"],
        "candidate_keys": [
            "content:86292",
        ],
        "expected_auto_calls": 0,
    },
    {
        "name": "02. Hybrid relations",
        "path": ["content:49640"],
        "candidate_keys": [
            "entity:54793",
            "entity:120",
            "entity:6174",
            "entity:17600",
            "entity:54739",
        ],
        "expected_auto_calls": 0,
    },
    {
        "name": "03. Two-hop exploration",
        "path": [
            "content:49640",
            "entity:120",
        ],
        "candidate_keys": [
            "content:86292",
            "content:51055",
            "content:127465",
            "content:86042",
            "content:86043",
        ],
        "expected_auto_calls": 0,
    },
    {
        "name": "04. Three-hop exploration",
        "path": [
            "content:49640",
            "entity:120",
            "content:86292",
        ],
        "candidate_keys": [
            "entity:54793",
        ],
        "expected_auto_calls": 0,
    },
]


# =========================================================
# 2. HTTP request budget
# =========================================================

class BudgetTransport(httpx.BaseTransport):

    def __init__(
        self,
        *,
        enabled,
        max_calls=MAX_REAL_CALLS,
    ):

        self.enabled = enabled

        self.max_calls = max_calls

        self.calls = 0

        self.inner = (
            httpx.HTTPTransport(
                retries=0
            )
            if enabled
            else None
        )

    def handle_request(self, request):

        if not self.enabled:

            raise httpx.RequestError(
                "Live requests are disabled",
                request=request,
            )

        if str(request.url) != API_URL:

            raise httpx.RequestError(
                "Unexpected API endpoint",
                request=request,
            )

        if self.calls >= self.max_calls:

            raise httpx.RequestError(
                "Evaluation request budget exhausted",
                request=request,
            )

        self.calls += 1

        print(
            f"\n[LIVE REQUEST] "
            f"{self.calls}/{self.max_calls}",
            flush=True,
        )

        return self.inner.handle_request(
            request
        )

    def close(self):

        if self.inner is not None:

            self.inner.close()


# =========================================================
# 3. Read-only context retrieval
# =========================================================

def load_scenarios():

    loaded = []

    with psycopg.connect(
        database_url(),
        row_factory=dict_row,
        autocommit=True,
    ) as conn:

        with conn.transaction():

            conn.execute(
                """
                SET TRANSACTION
                ISOLATION LEVEL REPEATABLE READ,
                READ ONLY
                """
            )

            for scenario in SCENARIOS:

                started = perf_counter()

                retrieval = (
                    retrieve_explanation_context(
                        conn,
                        scenario["path"],
                        scenario["candidate_keys"],
                    )
                )

                loaded.append({
                    **scenario,
                    "retrieval": retrieval,
                    "retrieval_seconds": (
                        perf_counter() - started
                    ),
                })

    return loaded


# =========================================================
# 4. Output utilities
# =========================================================

def print_result(label, result):

    metrics = result["metrics"]

    print(f"\n[{label}]")

    print(
        "SOURCE:",
        result["generation_source"],
    )

    print(
        "CANDIDATES:",
        metrics["candidate_count"],
    )

    print(
        "LLM COUNT:",
        metrics["llm_count"],
    )

    print(
        "RULE COUNT:",
        metrics["rule_based_count"],
    )

    print(
        "API CALLS:",
        metrics["api_calls"],
    )

    print(
        "CACHE HITS:",
        metrics["cache_hits"],
    )

    print(
        "PROMPT CHARS:",
        metrics["prompt_chars"],
    )

    print(
        "API SECONDS:",
        metrics["api_elapsed_seconds"],
    )

    print(
        "SERVICE SECONDS:",
        metrics["elapsed_seconds"],
    )

    print(
        "USAGE:",
        json.dumps(
            metrics["usage"],
            ensure_ascii=False,
        ),
    )


def print_comparison(
    baseline,
    generated,
):

    baseline_map = {
        item["candidate_key"]: item
        for item in baseline["explanations"]
    }

    for item in generated["explanations"]:

        key = item["candidate_key"]

        print("\n" + "-" * 60)

        print("CANDIDATE:", key)

        print(
            "RULE:",
            baseline_map[key]["explanation"],
        )

        print(
            "GENERATED:",
            item["explanation"],
        )

        print(
            "SOURCE:",
            item["generation_source"],
        )

        print(
            "MODEL:",
            item["model"],
        )

        print(
            "POLICY:",
            item["policy_reason"],
        )

        print(
            "FALLBACK:",
            item["fallback_reason"],
        )

        print("FACTS:")

        for fact in item["facts"]:

            print(
                " ",
                fact["from_key"],
                "--",
                fact["role"],
                "-->",
                fact["to_key"],
                "| edge_ids=",
                fact["content_entity_ids"],
            )

        print("EVIDENCE:")

        for evidence in item["evidence"]:

            print(
                " ",
                "id=", evidence["evidence_id"],
                "| source=", evidence["source_name"],
                "| text=", evidence["evidence_text"],
            )


def print_available_grounding(retrieval):

    print("\n[AVAILABLE GROUNDING]")

    print("NODES:")

    for key, node in retrieval["nodes"].items():

        print(
            " ",
            key,
            node["label"],
        )

    relations = list(
        retrieval["path_relations"]
    )

    relations.extend(
        candidate["relation"]
        for candidate in retrieval["candidates"]
    )

    print("RELATIONS:")

    for relation in relations:

        for group in relation["relations"]:

            print(
                " ",
                relation["from_key"],
                "--",
                group["role"],
                "-->",
                relation["to_key"],
            )


# =========================================================
# 5. Structural validation
# =========================================================

def validate_result(
    result,
    retrieval,
):

    expected_keys = [
        candidate["candidate_key"]
        for candidate in retrieval["candidates"]
    ]

    actual_keys = [
        item["candidate_key"]
        for item in result["explanations"]
    ]

    if actual_keys != expected_keys:

        raise AssertionError(
            "Candidate order or identity changed"
        )

    for item in result["explanations"]:

        if not item["facts"]:

            raise AssertionError(
                "Missing relation facts"
            )

        if not 1 <= len(
            item["explanation"]
        ) <= 200:

            raise AssertionError(
                "Invalid explanation length"
            )

        if not any(
            fact["from_key"]
                == retrieval["current_key"]
            and fact["to_key"]
                == item["candidate_key"]
            for fact in item["facts"]
        ):

            raise AssertionError(
                "Missing direct relation"
            )


# =========================================================
# 6. Aggregate metrics
# =========================================================

def aggregate_metrics(results):

    token_fields = [
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
    ]

    totals = {
        field: 0
        for field in token_fields
    }

    reported = {
        field: 0
        for field in token_fields
    }

    api_calls = 0

    api_seconds = 0.0

    llm_count = 0

    fallback_count = 0

    for result in results:

        metrics = result["metrics"]

        api_calls += metrics["api_calls"]

        api_seconds += metrics[
            "api_elapsed_seconds"
        ]

        llm_count += metrics["llm_count"]

        fallback_count += sum(
            item["fallback_reason"] is not None
            for item in result["explanations"]
        )

        for field in token_fields:

            value = metrics["usage"].get(
                field
            )

            if value is not None:

                totals[field] += value

                reported[field] += 1

    return {
        "api_calls": api_calls,
        "api_elapsed_seconds": round(
            api_seconds,
            6,
        ),
        "llm_explanations": llm_count,
        "fallback_explanations": fallback_count,
        "reported_token_totals": {
            field: (
                totals[field]
                if reported[field]
                else None
            )
            for field in token_fields
        },
        "token_reporting_calls": reported,
    }


# =========================================================
# 7. Evaluation
# =========================================================

def evaluate(*, live=False):

    if live:
        raise ValueError("RAG 06 structured evaluation is read-only; omit --live")

    started = perf_counter()

    print(
        "[MODE]",
        "LIVE" if live else "DRY RUN",
    )

    print(
        "[MAX REAL CALLS]",
        MAX_REAL_CALLS if live else 0,
    )

    # Fail before any network request if the API key
    # is missing.
    api_key = (
        get_api_key()
        if live
        else "disabled"
    )

    scenarios = load_scenarios()

    cache = ExplanationCache()

    transport = BudgetTransport(
        enabled=live,
        max_calls=MAX_REAL_CALLS,
    )

    generated_results = []

    cache_results = []

    checks_passed = 0

    checks_total = 0

    def check(name, condition):

        nonlocal checks_passed
        nonlocal checks_total

        checks_total += 1

        checks_passed += int(condition)

        print(
            "[PASS]" if condition else "[FAIL]",
            name,
        )

    with httpx.Client(
        transport=transport,
        follow_redirects=False,
    ) as client:

        # -------------------------------------------------
        # Evaluate four representative scenarios.
        # -------------------------------------------------

        for scenario in scenarios:

            retrieval = scenario["retrieval"]

            print("\n" + "=" * 70)

            print(
                "[SCENARIO]",
                scenario["name"],
            )

            print(
                "PATH:",
                retrieval["path"],
            )

            print(
                "RETRIEVAL SECONDS:",
                round(
                    scenario["retrieval_seconds"],
                    6,
                ),
            )

            print_available_grounding(
                retrieval
            )

            baseline = explain_candidates(
                retrieval,
                mode="rule_based",
                enable_llm=False,
                cache=cache,
                client=client,
                api_key=api_key,
            )

            before = transport.calls

            generated = explain_candidates(
                retrieval,
                mode="auto",
                enable_llm=live,
                cache=cache,
                client=client,
                api_key=api_key,
            )

            actual_calls = (
                transport.calls - before
            )

            generated_results.append(
                generated
            )

            validate_result(
                baseline,
                retrieval,
            )

            validate_result(
                generated,
                retrieval,
            )

            print_result(
                "RULE-BASED BASELINE",
                baseline,
            )

            print_result(
                "AUTO GENERATION",
                generated,
            )

            print_comparison(
                baseline,
                generated,
            )

            expected_calls = (
                scenario["expected_auto_calls"]
                if live
                else 0
            )

            check(
                "Expected HTTP call count",
                actual_calls == expected_calls,
            )

            check(
                "Request metrics match transport",
                generated["metrics"]["api_calls"]
                    == actual_calls,
            )

            # Do not repeat failed LLM calls.
            # Only successful results are eligible
            # for the cache verification.
            if (
                live
                and generated["metrics"]["llm_count"] > 0
            ):

                before = transport.calls

                repeated = explain_candidates(
                    retrieval,
                    mode="auto",
                    enable_llm=live,
                    cache=cache,
                    client=client,
                    api_key=api_key,
                )

                cache_results.append(
                    repeated
                )

                validate_result(
                    repeated,
                    retrieval,
                )

                print_result(
                    "CACHE REUSE",
                    repeated,
                )

                check(
                    "No additional HTTP request",
                    transport.calls == before,
                )

                check(
                    "Successful LLM results reused",
                    repeated["metrics"]["cache_hits"]
                    == generated["metrics"]["llm_count"],
                )

                check(
                    "Cached explanation unchanged",
                    [
                        item["explanation"]
                        for item in repeated["explanations"]
                    ]
                    ==
                    [
                        item["explanation"]
                        for item in generated["explanations"]
                    ],
                )

        # -------------------------------------------------
        # One additional comparison:
        # force LLM for a simple relation.
        # -------------------------------------------------

        simple = subset_retrieval(
            scenarios[0]["retrieval"],
            ["content:86292"],
        )

        print("\n" + "=" * 70)

        print(
            "[SCENARIO]",
            "05. Forced LLM comparison",
        )

        baseline = explain_candidates(
            simple,
            mode="rule_based",
            enable_llm=False,
            cache=cache,
            client=client,
            api_key=api_key,
        )

        before = transport.calls

        forced = explain_candidates(
            simple,
            mode="llm",
            enable_llm=live,
            cache=cache,
            client=client,
            api_key=api_key,
        )

        generated_results.append(
            forced
        )

        validate_result(
            forced,
            simple,
        )

        print_result(
            "FORCED LLM",
            forced,
        )

        print_comparison(
            baseline,
            forced,
        )

        check(
            "Forced comparison request count",
            transport.calls - before
            == 0,
        )

    # -----------------------------------------------------
    # Summary
    # -----------------------------------------------------

    check(
        "Global HTTP request budget",
        transport.calls
        <= (MAX_REAL_CALLS if live else 0),
    )

    summary = aggregate_metrics(
        generated_results
    )

    summary.update({
        "mode": (
            "live"
            if live
            else "dry_run"
        ),
        "real_http_attempts": transport.calls,
        "max_real_calls": (
            MAX_REAL_CALLS
            if live
            else 0
        ),
        "cache_checks": len(cache_results),
        "cache_hits": sum(
            result["metrics"]["cache_hits"]
            for result in cache_results
        ),
        "elapsed_seconds": round(
            perf_counter() - started,
            6,
        ),
        "checks_passed": checks_passed,
        "checks_total": checks_total,
    })

    print("\n" + "=" * 70)

    print("[SUMMARY]")

    print(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
        )
    )

    print(
        "\n[NOTE]",
        "Structural validation does not establish "
        "semantic factual accuracy.",
    )

    if checks_passed != checks_total:

        raise SystemExit(1)


# =========================================================
# 8. CLI
# =========================================================

def main():

    parser = argparse.ArgumentParser(
        description=(
            "Controlled RAG explanation evaluation"
        )
    )

    parser.add_argument(
        "--live",
        action="store_true",
        help=(
            "Allow up to four real LLM requests"
        ),
    )

    args = parser.parse_args()

    evaluate(
        live=args.live
    )


if __name__ == "__main__":

    main()
