# Airflow DAG: run the local incremental pipeline and build a deployment package (no production writes).

import os
import shlex
import shutil

from pathlib import Path

from datetime import timedelta

import pendulum

from airflow.sdk import DAG, Param
from airflow.providers.standard.operators.bash import BashOperator


ROOT = Path(
    os.environ.get(
        "CONTENT_EXPLORATION_ROOT",
        str(Path.home() / "Desktop/workspace/content-exploration"),
    )
).resolve()

UV = shutil.which("uv")

if not UV:
    raise RuntimeError("uv executable not found")

UV = shlex.quote(UV)

PIPELINE = "pipeline"

ENV = {
    "RUN_DIR": "{{ params.run_dir }}",
    "PARENT_BASELINE": "{{ params.parent_baseline or '' }}",
    "MODE": "{{ params.mode }}",
    # graph: current behaviour. flat: deploy serving_lite_v1 flat tables
    # and keep graph_store_v1 node/edge frozen remotely. The first flat
    # run is the cutover; a graph run after flat restores the source views.
    "AF05_SERVING_MODE": "{{ params.serving_mode }}",
}


with DAG(
    dag_id="content_exploration_prepare",
    description="Local incremental processing and deployment preparation",
    start_date=pendulum.datetime(2026, 1, 1, tz="Asia/Seoul"),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    max_active_tasks=1,
    default_args={"retries": 0},
    tags=["content-exploration", "incremental", "local"],
    params={
        "run_dir": Param(
            "",
            type="string",
            description="Existing pipeline run directory",
        ),
        "parent_baseline": Param(
            None,
            type=["null", "string"],
            description="Previous validated deployment baseline",
        ),
        "mode": Param(
            "check",
            type="string",
            enum=["check", "build"],
            description="Check only or execute local processing",
        ),
        "serving_mode": Param(
            # Production switched to flat on 2026-12-14. Running "graph"
            # now means a restore (catch-up of graph tables + view rollback).
            "flat",
            type="string",
            enum=["graph", "flat"],
            description="Remote serving tables: graph (original) or flat",
        ),
    },
) as dag:

    verify = BashOperator(
        task_id="verify_extraction",
        retries=1,
        retry_delay=timedelta(seconds=15),
        cwd=str(ROOT),
        env=ENV,
        append_env=True,
        do_xcom_push=False,
        skip_on_exit_code=None,
        bash_command=f"""
set -euo pipefail

test -n "$RUN_DIR"
test -f "$RUN_DIR/context.json"

if [ "$MODE" = "build" ]; then
    test -n "$PARENT_BASELINE"
    test -f "$PARENT_BASELINE/deploy.sql.gz"
    test -f "$PARENT_BASELINE/apply.log"

    for F in delta_v1 schema_v1.json dml_v1.sql.gz \
             snapshot_ddl_v1.sql view_switch_v1.sql \
             ddl_manifest_v1.json deploy_v2.sql.gz \
             apply_state.json apply.log; do
        if [ -e "$RUN_DIR/deployment/$F" ]; then
            echo "STOP: Existing deployment artifact: $F"
            exit 1
        fi
    done

    if compgen -G "$RUN_DIR/deployment/apply_v*.*" > /dev/null; then
        echo "STOP: Previous deployment log exists"
        exit 1
    fi

elif [ "$MODE" != "check" ]; then
    echo "Invalid execution mode"
    exit 1
fi

{UV} run --no-sync python -u -m {PIPELINE}.runner \
    --run-dir "$RUN_DIR" \
    --step check

if [ "$MODE" = "build" ]; then
    {UV} run --no-sync python -m {PIPELINE}.run_reservation \
        claim --run-dir "$RUN_DIR"
fi

echo "EXTRACTION VALIDATION PASS"
""",
    )

    local = BashOperator(
        task_id="run_local_pipeline",
        cwd=str(ROOT),
        env=ENV,
        append_env=True,
        do_xcom_push=False,
        skip_on_exit_code=99,
        bash_command=f"""
set -euo pipefail

if [ "$MODE" = "check" ]; then
    echo "CHECK ONLY: Local database changes skipped"
    exit 99
fi

test "$MODE" = "build"

{UV} run --no-sync python -m {PIPELINE}.run_reservation \
    check --run-dir "$RUN_DIR"

{UV} run --no-sync python -u -m {PIPELINE}.runner \
    --run-dir "$RUN_DIR" \
    --step run \
    --through validate \
    --commit || exit 1

echo "LOCAL PIPELINE PASS"
""",
    )

    build = BashOperator(
        task_id="build_deployment_package",
        cwd=str(ROOT),
        env=ENV,
        append_env=True,
        do_xcom_push=False,
        skip_on_exit_code=None,
        bash_command=f"""
set -euo pipefail

test "$MODE" = "build"

{UV} run --no-sync python -m {PIPELINE}.run_reservation \
    check --run-dir "$RUN_DIR"

{UV} run --no-sync python -u -m \
    {PIPELINE}.deployment.runner \
    --run-dir "$RUN_DIR" \
    --parent-baseline "$PARENT_BASELINE" \
    --step build

echo "DEPLOYMENT PACKAGE READY FOR REVIEW"
echo "REMOTE_APPLY_PERFORMED: FALSE"
""",
    )

    verify >> local >> build
