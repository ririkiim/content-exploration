
"""
Structured relation exploration CLI.

- Read-only database connection
- Repeatable-read transaction
- Database safety validation
- Per-stage execution time measurement
- JSON candidate output
"""

import argparse
import json
import os
import sys
import time

from pathlib import Path
from importlib import import_module


provider = import_module("07_1_structured_candidates")
get_structured_candidates = provider.get_structured_candidates


# =========================================================
# 1. Performance logging
# =========================================================

def log_timing(label, started):
    elapsed = time.perf_counter() - started

    print(
        f"[CLI] {label}: {elapsed:.4f}s",
        file=sys.stderr,
        flush=True,
    )

    return elapsed


# =========================================================
# 2. Main
# =========================================================

def main():

    main_started = time.perf_counter()

    timings = {}

    # -----------------------------------------------------
    # 2-1. Dependency imports
    # -----------------------------------------------------

    started = time.perf_counter()

    import psycopg

    from psycopg.rows import dict_row
    from psycopg.conninfo import make_conninfo
    from dotenv import load_dotenv

    timings["dependency_imports"] = log_timing(
        "dependency_imports",
        started,
    )

    # -----------------------------------------------------
    # 2-2. Command-line arguments
    # -----------------------------------------------------

    started = time.perf_counter()

    parser = argparse.ArgumentParser(
        description="Structured relation exploration"
    )

    parser.add_argument(
        "path",
        nargs="+",
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=provider.DEFAULT_POOL_LIMIT,
    )

    args = parser.parse_args()

    timings["argument_parsing"] = log_timing(
        "argument_parsing",
        started,
    )

    # -----------------------------------------------------
    # 2-3. Environment configuration
    # -----------------------------------------------------

    started = time.perf_counter()

    project_root = Path(
        __file__
    ).resolve().parents[2]

    env_path = project_root / ".env"

    load_dotenv(env_path)

    database_url = os.environ.get(
        "DATABASE_URL"
    )

    db = os.environ.get(
        "INTEGRATED_DATABASE_NAME"
    )

    if not database_url:
        raise RuntimeError(
            "DATABASE_URL is missing"
        )

    if db != "content_exploration_shared_20261128":
        raise RuntimeError(
            f"Unexpected database: {db}"
        )

    timings["environment_setup"] = log_timing(
        "environment_setup",
        started,
    )

    # -----------------------------------------------------
    # 2-4. Build connection parameters
    # -----------------------------------------------------

    # Preserve the original elapsed_seconds measurement
    # boundary for comparison with previous executions.

    start = time.perf_counter()

    started = time.perf_counter()

    conninfo = make_conninfo(
        database_url,
        dbname=db,
        host="127.0.0.1",
    )

    timings["connection_parameters"] = log_timing(
        "connection_parameters",
        started,
    )

    # -----------------------------------------------------
    # 2-5. Database connection
    # -----------------------------------------------------

    started = time.perf_counter()

    conn = psycopg.connect(
        conninfo,
        row_factory=dict_row,
        connect_timeout=8,
    )

    try:

        timings["database_connect"] = log_timing(
            "database_connect",
            started,
        )

        # -------------------------------------------------
        # 2-6. Transaction configuration
        # -------------------------------------------------

        started = time.perf_counter()

        conn.execute(
            """
            SET TRANSACTION
            ISOLATION LEVEL REPEATABLE READ
            READ ONLY
            """
        )

        conn.execute(
            "SET LOCAL statement_timeout = '30s'"
        )

        timings["transaction_setup"] = log_timing(
            "transaction_setup",
            started,
        )

        # -------------------------------------------------
        # 2-7. Database safety validation
        # -------------------------------------------------

        started = time.perf_counter()

        state = conn.execute(
            """
            SELECT
                current_database() AS db,
                current_setting(
                    'transaction_read_only'
                ) AS ro
            """
        ).fetchone()

        if state != {
            "db": db,
            "ro": "on",
        }:
            raise RuntimeError(
                "Unsafe connection"
            )

        timings["database_validation"] = log_timing(
            "database_validation",
            started,
        )

        # -------------------------------------------------
        # 2-8. Structured candidate retrieval
        # -------------------------------------------------

        started = time.perf_counter()

        candidates = get_structured_candidates(
            conn,
            args.path,
            args.limit,
        )

        timings["candidate_retrieval"] = log_timing(
            "candidate_retrieval",
            started,
        )

        # -------------------------------------------------
        # 2-9. Complete read-only transaction
        # -------------------------------------------------

        started = time.perf_counter()

        conn.commit()

        timings["transaction_commit"] = log_timing(
            "transaction_commit",
            started,
        )

    except BaseException:

        conn.rollback()

        raise

    finally:

        # -------------------------------------------------
        # 2-10. Close database connection
        # -------------------------------------------------

        started = time.perf_counter()

        conn.close()

        timings["database_close"] = log_timing(
            "database_close",
            started,
        )

    # -----------------------------------------------------
    # 2-11. Total execution time
    # -----------------------------------------------------

    elapsed_seconds = (
        time.perf_counter() - start
    )

    main_elapsed_seconds = (
        time.perf_counter() - main_started
    )

    print(
        f"[CLI] total_original_scope: "
        f"{elapsed_seconds:.4f}s",
        file=sys.stderr,
        flush=True,
    )

    print(
        f"[CLI] total_main_scope: "
        f"{main_elapsed_seconds:.4f}s",
        file=sys.stderr,
        flush=True,
    )

    # -----------------------------------------------------
    # 2-12. JSON output
    # -----------------------------------------------------

    output = {
        "elapsed_seconds": round(
            elapsed_seconds,
            3,
        ),

        "main_elapsed_seconds": round(
            main_elapsed_seconds,
            3,
        ),

        "timings": {
            key: round(value, 6)
            for key, value in timings.items()
        },

        "count": len(candidates),

        "candidates": candidates,
    }

    print(
        json.dumps(
            output,
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
