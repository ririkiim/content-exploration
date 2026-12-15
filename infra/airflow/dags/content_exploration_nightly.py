# Airflow DAG (nightly): publish new book v2 topics, run the local pipeline stage by stage, rebuild topic priority,
# build the deployment and apply it. Production writes wait for: touch $OUT_DIR/approvals/{publish,deploy}


import os
import shlex
import shutil
from datetime import timedelta
from pathlib import Path

import pendulum

from airflow.sdk import DAG, Param
from airflow.providers.standard.operators.bash import BashOperator
from airflow.providers.standard.sensors.python import PythonSensor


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
PY = f"{UV} run --no-sync python -u"
PIPELINE = "pipeline"

ENV = {
    "OUT_DIR": "{{ params.out_dir }}",
    "RUN_DIR": "{{ params.out_dir }}/run",
    "EXTRACTION_DIR": "{{ params.out_dir }}/extraction",
    "PARENT_BASELINE": "{{ params.parent_baseline }}",
    "PREV_IDMAP": "{{ params.prev_idmap }}",
    "BOOK_RUNS": "{{ params.book_runs }}",
    "RELEASE_VERSION": "{{ params.book_release_version }}",
    "REMOTE_DB": "{{ params.remote_db }}",
    "MT_CSV": "{{ params.mt_priority_csv }}",
    "POLICY_VERSION": "{{ params.policy_version }}",
    "AF05_SERVING_MODE": "{{ params.serving_mode }}",
    "PYTHONPATH": str(ROOT),
}

LOG = 'mkdir -p "$OUT_DIR/logs"; exec > >(tee -a "$OUT_DIR/logs/{{ ti.task_id }}.log") 2>&1'


def bash(task_id, body, **kwargs):
    return BashOperator(
        task_id=task_id,
        cwd=str(ROOT),
        env=ENV,
        append_env=True,
        do_xcom_push=False,
        bash_command=f"set -euo pipefail\n{LOG}\n{body}",
        **kwargs,
    )


def approved(out_dir, gate):
    return (Path(out_dir) / "approvals" / gate).exists()


def gate(name):
    return PythonSensor(
        task_id=f"approve_{name}",
        python_callable=approved,
        op_kwargs={"out_dir": "{{ params.out_dir }}", "gate": name},
        mode="reschedule",
        poke_interval=60,
        timeout=timedelta(hours=12).total_seconds(),
    )


with DAG(
    dag_id="content_exploration_nightly",
    description="Book v2 increment through deployment, step by step with approval gates",
    start_date=pendulum.datetime(2026, 1, 1, tz="Asia/Seoul"),
    schedule=None,
    catchup=False,
    max_active_runs=1,
    max_active_tasks=1,
    default_args={"retries": 0},
    tags=["content-exploration", "incremental", "local", "nightly"],
    params={
        "out_dir": Param("", type="string", description="New folder for this night, e.g. ~/Backups/nightly-20261214"),
        "parent_baseline": Param("", type="string", description="Last applied deployment baseline (p14 after 2026-12-14)"),
        "book_runs": Param(str(ROOT / "data/enrichment/book_v2/runs"), type="string",
                           description="Book v2 runs folder (selective_v4, expansion_v4, rerun_v41)"),
        "prev_idmap": Param("", type="string", description="topic_id_map.csv of the previous night (keeps topic ids)"),
        "book_release_version": Param("book-topic-v2-inc3", type="string",
                                      description="New release_version for books not yet on book-topic-v2*"),
        "remote_db": Param("content_exploration_r09", type="string"),
        "mt_priority_csv": Param("", type="string", description="Movie/TV salience export topic_priority.csv"),
        "policy_version": Param("", type="string", description="New topic priority policy_version"),
        "serving_mode": Param("flat", type="string", enum=["graph", "flat"]),
    },
) as dag:

    preflight = bash("preflight", """
test -n "$OUT_DIR" && test -n "$PARENT_BASELINE" && test -n "$MT_CSV" && test -n "$POLICY_VERSION"
test "$AF05_SERVING_MODE" = "flat"
test -f "$PARENT_BASELINE/deploy.sql.gz" && test -f "$PARENT_BASELINE/apply.log"
test -f "$MT_CSV"
test -d "$BOOK_RUNS"
[ -z "$PREV_IDMAP" ] || test -f "$PREV_IDMAP"
grep -q '^PROD_DATABASE_URL=' .env
nc -z -G 5 127.0.0.1 15434 || { echo "STOP: production tunnel 15434 closed"; exit 1; }
mkdir -p "$OUT_DIR/approvals"
echo "PREFLIGHT PASS"
""")

    # 1. New book input (files only): finished runs -> topics, then keep works not yet on v2.
    book_input = bash("build_book_input", """
{py} -m topic_priority.build_book_input --runs-root "$BOOK_RUNS" --out "$OUT_DIR/book_input" \
    ${{PREV_IDMAP:+--prev-idmap "$PREV_IDMAP"}}
{py} - "$OUT_DIR/book_input/topics_book_v2.json" "$OUT_DIR/topics_new.json" <<'PYTHON'
import json, sys
from pipeline.incremental.sync_extraction import connect_local
topics = json.load(open(sys.argv[1]))
with connect_local() as conn:
    on_v2 = {{r[0] for r in conn.execute(
        "SELECT DISTINCT content_id FROM enrichment.content_release "
        "WHERE is_current AND release_version LIKE 'book-topic-v2%'")}}
new = [t for t in topics if t.get("v2_source") and int(t["content_id"]) not in on_v2]
json.dump(new, open(sys.argv[2], "w"), ensure_ascii=False)
works = len({{t["content_id"] for t in new}})
print(json.dumps({{"corpus_topics": len(topics), "new_works": works, "new_topics": len(new)}}))
if not new:
    raise SystemExit("STOP: no new books")
PYTHON
""".format(py=PY))

    # 2. Keyword mapping with the local dictionary (no writes) and the config SQL.
    prepare_publish = bash("prepare_publish", f"""
export DATABASE_URL="$(grep '^DATABASE_URL=' .env | cut -d= -f2-)"
{PY} -m enrichment.book_v2.publish --topics "$OUT_DIR/topics_new.json" \\
    --runs-root "$BOOK_RUNS" --release-version "$RELEASE_VERSION" \\
    --dsn-env DATABASE_URL --expected-db content_exploration --prepare "$OUT_DIR/prepared_new.json"
{PY} -m enrichment.book_v2.publish --topics "$OUT_DIR/prepared_new.json" \\
    --runs-root "$BOOK_RUNS" --dsn-env DATABASE_URL --expected-db content_exploration \\
    --config-sql "$OUT_DIR/pipeline_config.sql"
""")

    approve_publish = gate("publish")

    # 3. Production write #1: configs (idempotent, ON CONFLICT DO NOTHING) and the new releases.
    publish = bash("publish_book_v2", f"""
test -f "$OUT_DIR/approvals/publish"
REMOTE=$(printf '%q ' sudo -n docker exec -i exploration-postgres-pg18 psql -X -q -v ON_ERROR_STOP=1 -U root -d "$REMOTE_DB")
gcloud compute ssh content-exploration --project=content-exploration --zone=us-west1-a \\
    --tunnel-through-iap --quiet --command="$REMOTE" -- -T -o BatchMode=yes -o ConnectTimeout=15 \\
    < "$OUT_DIR/pipeline_config.sql"
export PROD_DATABASE_URL="$(grep '^PROD_DATABASE_URL=' .env | cut -d= -f2-)"
{PY} -m enrichment.book_v2.publish --topics "$OUT_DIR/prepared_new.json" \\
    --runs-root "$BOOK_RUNS" --release-version "$RELEASE_VERSION" \\
    --dsn-env PROD_DATABASE_URL --expected-db "$REMOTE_DB" \\
    --backup "$OUT_DIR/publish_backup.jsonl" --report "$OUT_DIR/publish_report.json" \\
    --require-configs --commit
echo "ROLLBACK: publish --rollback --release-version $RELEASE_VERSION --dsn-env PROD_DATABASE_URL --commit"
""")

    # 4. Read-only export from production, then a fresh run directory.
    export = bash("export_extraction", f"""
export PROD_DATABASE_URL="$(grep '^PROD_DATABASE_URL=' .env | cut -d= -f2-)"
{PY} -m {PIPELINE}.incremental.export_extraction --output-dir "$EXTRACTION_DIR" \\
    --remote-dsn-env PROD_DATABASE_URL --remote-db "$REMOTE_DB"
""")

    claim = bash("init_context_and_claim", f"""
[ -f "$RUN_DIR/context.json" ] || {PY} -m {PIPELINE}.context init --run-dir "$RUN_DIR" --extraction-dir "$EXTRACTION_DIR"
{PY} -m {PIPELINE}.run_reservation claim --run-dir "$RUN_DIR" --state-dir "$OUT_DIR/state"
""")

    def stage(through):
        return bash(f"pipeline_{through}", f"""
{PY} -m {PIPELINE}.run_reservation check --run-dir "$RUN_DIR" --state-dir "$OUT_DIR/state"
{PY} -m {PIPELINE}.runner --run-dir "$RUN_DIR" --step run --through {through} --commit
""")

    sync = stage("sync")

    # 5. Topic priority for movie/TV + all v2 books, loaded locally before B04 (central protection)
    #    and shipped to production by the deployment add-on.
    priority = bash("topic_priority_package", f"""
{PY} -m {PIPELINE}.serving_addon.build_topic_priority --mt-csv "$MT_CSV" \\
    --policy-version "$POLICY_VERSION" --out "$OUT_DIR/topic_priority"
{PY} -m {PIPELINE}.serving_addon.load_topic_priority --csv "$OUT_DIR/topic_priority/topic_priority.csv" --commit
""")

    embedding = stage("embedding")
    b03 = stage("b03")
    b04 = stage("b04")
    finish = stage("validate")  # era -> graph -> ranking -> validate

    build = bash("build_deployment_package", f"""
{PY} -m {PIPELINE}.run_reservation check --run-dir "$RUN_DIR" --state-dir "$OUT_DIR/state"
{PY} -m {PIPELINE}.deployment.runner --run-dir "$RUN_DIR" --step build --parent-baseline "$PARENT_BASELINE"
grep -h 'DEPLOY_SHA256: ' "$OUT_DIR/logs/build_deployment_package.log" | tail -1 | cut -d' ' -f2 > "$OUT_DIR/deploy_sha256"
test -s "$OUT_DIR/deploy_sha256"
echo "DEPLOYMENT PACKAGE READY FOR REVIEW: $(cat "$OUT_DIR/deploy_sha256")"
""")

    approve_deploy = gate("deploy")

    # 6. Production write #2: the deployment (includes topic priority and labels add-on).
    apply = bash("apply_remote_deployment", f"""
test -f "$OUT_DIR/approvals/deploy"
SHA=$(cat "$OUT_DIR/deploy_sha256")
{PY} -m {PIPELINE}.run_reservation check --run-dir "$RUN_DIR" --state-dir "$OUT_DIR/state"
{PY} -m {PIPELINE}.deployment.runner --run-dir "$RUN_DIR" --step apply --deploy-sha256 "$SHA" --maintenance-confirmed
echo "REMOTE COMMIT CONFIRMED"
""")

    finalize = bash("finalize_baseline_and_backup", f"""
SHA=$(cat "$OUT_DIR/deploy_sha256")
{PY} -m {PIPELINE}.deployment.runner --run-dir "$RUN_DIR" --step finalize --deploy-sha256 "$SHA" \\
    --parent-baseline "$PARENT_BASELINE"
{PY} -m {PIPELINE}.run_reservation release --run-dir "$RUN_DIR" --state-dir "$OUT_DIR/state"
echo "DEPLOYMENT LIFECYCLE PASS"
""")

    (preflight >> book_input >> prepare_publish >> approve_publish >> publish >> export >> claim
     >> sync >> priority >> embedding >> b03 >> b04 >> finish >> build >> approve_deploy >> apply >> finalize)
