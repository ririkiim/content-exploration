"""Execute and finalize explicitly approved deployments."""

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

MODULE = (
    "build_relations.enrichment_v2"
    ".pipeline.deployment"
)

ENV = {
    "RUN_DIR": "{{ params.run_dir }}",
    "PARENT_BASELINE": "{{ params.parent_baseline or '' }}",
    "DEPLOY_SHA256": "{{ params.deploy_sha256 }}",
    "EXISTING_LOG": "{{ params.existing_log or '' }}",
    "MODE": "{{ params.mode }}",
    "MAINTENANCE": (
        "{{ 'yes' if params.maintenance_confirmed else 'no' }}"
    ),
}


with DAG(
    dag_id="content_exploration_deploy",
    description="Guarded GCP deployment and GCS backup",
    start_date=pendulum.datetime(2026, 1, 1, tz="Asia/Seoul"),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    max_active_tasks=1,
    default_args={"retries": 0},
    tags=["content-exploration", "deployment", "gcp"],
    params={
        "run_dir": Param(
            "",
            type="string",
            description="Validated pipeline run directory",
        ),
        "parent_baseline": Param(
            None,
            type=["null", "string"],
            description="Previous deployment baseline",
        ),
        "deploy_sha256": Param(
            "",
            type="string",
            description="Approved deployment SQL SHA256",
        ),
        "existing_log": Param(
            None,
            type=["null", "string"],
            description="Existing COMMIT log for verification",
        ),
        "mode": Param(
            "verify-existing",
            type="string",
            enum=["verify-existing", "apply", "finalize"],
        ),
        "maintenance_confirmed": Param(
            False,
            type="boolean",
            description="Confirm concurrent writers are paused",
        ),
    },
) as dag:

    verify = BashOperator(
        task_id="verify_deployment_package",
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
test -f "$RUN_DIR/deployment/deploy_v2.sql.gz"

case "$MODE" in
    verify-existing)
        test -f "$EXISTING_LOG"
        ;;

    apply|finalize)
        if [ "${{CONTENT_EXPLORATION_ALLOW_DEPLOY:-no}}" != "yes" ]; then
            echo "STOP: Live deployment is not enabled"
            exit 1
        fi
        ;;

    *)
        echo "Invalid execution mode"
        exit 1
        ;;
esac

if [ "$MODE" = "apply" ]; then
    test "$MAINTENANCE" = "yes"
    test -f "$PARENT_BASELINE/deploy.sql.gz"
    test -f "$PARENT_BASELINE/apply.log"
fi

{UV} run --no-sync python -u - \
    "$RUN_DIR" "$DEPLOY_SHA256" <<'PYTHON'
import sys
from pathlib import Path
from {MODULE}.apply_remote import validate_package

validate_package(
    Path(sys.argv[1]).resolve(),
    sys.argv[2]
)

print("DEPLOYMENT PACKAGE VALIDATION PASS")
PYTHON
""",
    )

    apply = BashOperator(
        task_id="apply_remote_deployment",
        cwd=str(ROOT),
        env=ENV,
        append_env=True,
        do_xcom_push=False,
        skip_on_exit_code=99,
        bash_command=f"""
set -euo pipefail

if [ "$MODE" != "apply" ]; then
    echo "REMOTE APPLY SKIPPED"
    exit 99
fi

test "$MAINTENANCE" = "yes"
test "${{CONTENT_EXPLORATION_ALLOW_DEPLOY:-no}}" = "yes"

{UV} run --no-sync python -m build_relations.enrichment_v2.pipeline.run_reservation \
    check --run-dir "$RUN_DIR"

{UV} run --no-sync python -u -m {MODULE}.runner \
    --run-dir "$RUN_DIR" \
    --step apply \
    --deploy-sha256 "$DEPLOY_SHA256" \
    --maintenance-confirmed || exit 1

echo "REMOTE COMMIT CONFIRMED"
""",
    )

    finalize = BashOperator(
        task_id="finalize_baseline_and_backup",
        cwd=str(ROOT),
        env=ENV,
        append_env=True,
        do_xcom_push=False,
        skip_on_exit_code=None,
        trigger_rule="none_failed_min_one_success",
        bash_command=f"""
set -euo pipefail

if [ "$MODE" = "verify-existing" ]; then

    {UV} run --no-sync python -u -m {MODULE}.runner \
        --run-dir "$RUN_DIR" \
        --step verify-existing \
        --deploy-sha256 "$DEPLOY_SHA256" \
        --existing-log "$EXISTING_LOG"

else

    test "${{CONTENT_EXPLORATION_ALLOW_DEPLOY:-no}}" = "yes"

    {UV} run --no-sync python -m build_relations.enrichment_v2.pipeline.run_reservation \
        check --run-dir "$RUN_DIR"

    ARGS=()

    if [ -n "$PARENT_BASELINE" ]; then
        ARGS+=(--parent-baseline "$PARENT_BASELINE")
    fi

    {UV} run --no-sync python -u -m {MODULE}.runner \
        --run-dir "$RUN_DIR" \
        --step finalize \
        --deploy-sha256 "$DEPLOY_SHA256" \
        "${{ARGS[@]}}"

fi

if [ "$MODE" != "verify-existing" ]; then
    {UV} run --no-sync python -m build_relations.enrichment_v2.pipeline.run_reservation \
        release --run-dir "$RUN_DIR"
fi

echo "DEPLOYMENT LIFECYCLE PASS"
""",
    )

    verify >> apply >> finalize
    verify >> finalize
