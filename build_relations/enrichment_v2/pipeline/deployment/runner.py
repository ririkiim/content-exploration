"""Orchestrate validated incremental deployment stages."""

import os
import argparse
import fcntl
import json
import subprocess
import sys
import time

from contextlib import contextmanager
from pathlib import Path

from .baseline import file_sha256, load_baseline, require
from .apply_remote import validate_package, verify_log, write_state
from .prepare import serving_mode


MODULE = "build_relations.enrichment_v2.pipeline.deployment"


def read_json(path):
    return json.loads(path.read_text())


def execute(module, *args):
    print(f"\n=== RUN {module} ===", flush=True)

    subprocess.run(
        [
            sys.executable, "-u", "-m",
            f"{MODULE}.{module}",
            *map(str, args),
        ],
        check=True,
    )

    print(f"=== PASS {module} ===", flush=True)


@contextmanager
def run_lock(directory):
    path = directory / ".deployment-runner.lock"

    with path.open("a") as f:
        try:
            fcntl.flock(
                f.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB
            )
        except BlockingIOError:
            raise RuntimeError(
                "Another deployment runner is active"
            )

        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def check_run(run):
    context = read_json(run / "context.json")
    result = read_json(run / "result.json")

    require(
        context["contract_version"] == "pipeline-context-v1",
        "Unsupported pipeline context"
    )
    require(
        context["run_id"] == result["run_id"],
        "Pipeline run ID mismatch"
    )
    require(
        result["status"] == "SUCCESS",
        "Local pipeline is incomplete"
    )

    return result


def build(args, run):
    directory = run / "deployment"

    require(args.parent_baseline, "Parent baseline required")

    artifacts = (
        "delta_v1",
        "schema_v1.json",
        "dml_v1.sql.gz",
        "snapshot_ddl_v1.sql",
        "view_switch_v1.sql",
        "ddl_manifest_v1.json",
        "addon_v1.sql",
        "addon_manifest_v1.json",
        "deploy_v2.sql.gz",
        "apply_state.json",
        "apply.log",
    )

    for name in artifacts:
        require(
            not (directory / name).exists(),
            f"Existing artifact: {name}"
        )

    require(
        not list(directory.glob("apply_v*.*")),
        "Previous deployment log exists"
    )

    if serving_mode() == "flat":
        # Rebuild the local flat tables from the local source state
        # right before the delta reads them.
        execute(
            "serving_flat",
            "--local-db", args.local_db,
        )

    execute(
        "build_delta",
        "--run-dir", run,
        "--baseline-dir", args.parent_baseline,
        "--local-db", args.local_db,
    )

    execute(
        "capture_schema",
        "--run-dir", run,
        "--local-db", args.local_db,
    )

    execute("build_dml", "--run-dir", run)
    execute("build_ddl", "--run-dir", run)
    execute(
        "build_addon",
        "--run-dir", run,
        "--local-db", args.local_db,
    )

    dml_sha = file_sha256(directory / "dml_v1.sql.gz")

    execute(
        "build_deploy",
        "--run-dir", run,
        "--expected-db", args.remote_db,
        "--dml-sha256", dml_sha,
    )

    deploy_sha = file_sha256(
        directory / "deploy_v2.sql.gz"
    )

    validate_package(run, deploy_sha)

    print("STATUS: DEPLOYMENT_BUILD_PASS")
    print("DEPLOY_SHA256:", deploy_sha)
    print("REMOTE_APPLY_PERFORMED: FALSE")


def apply(args, run):
    require(
        args.maintenance_confirmed,
        "Maintenance confirmation required"
    )

    execute(
        "apply_remote",
        "--run-dir", run,
        "--deploy-sha256", args.deploy_sha256,
        "--remote-project", args.project,
        "--remote-zone", args.remote_zone,
        "--remote-vm", args.remote_vm,
        "--remote-container", args.remote_container,
        "--remote-db", args.remote_db,
        "--remote-user", args.remote_user,
        "--maintenance-confirmed",
        "--apply",
    )

    print("STATUS: DEPLOYMENT_APPLY_PASS")


def release_paths(args, result):
    release = (
        f'{result["snapshot"]}-p{result["b03_policy"]}'
    )

    baseline = (
        Path(args.baseline_root).resolve() / release
    )
    package = (
        Path(args.package_root).resolve() / release
    )

    return baseline, package


def validate_baseline(baseline, delta, deploy_sha, log):
    provenance = read_json(baseline / "provenance.json")

    require(
        provenance["status"] == "BASELINE_ADVANCE_PASS",
        "Unvalidated baseline"
    )
    require(
        provenance["run_id"] == delta["run_id"]
        and provenance["snapshot"] == delta["target_snapshot"]
        and provenance["b03_policy"] == delta["target_b03_policy"],
        "Baseline provenance mismatch"
    )
    require(
        provenance["deploy_sha256"] == deploy_sha,
        "Baseline deployment SHA256 mismatch"
    )
    require(
        provenance["apply_log_sha256"] == file_sha256(log),
        "Baseline apply log mismatch"
    )

    actual = load_baseline(baseline)
    tables = actual["tables"]

    require(
        actual["source_deploy_sha256"] == deploy_sha
        and actual["source_apply_log_sha256"] == file_sha256(log),
        "Baseline source files changed"
    )

    require(
        set(tables) == set(delta["tables"]),
        "Baseline table coverage mismatch"
    )

    for name, meta in delta["tables"].items():
        require(
            tables[name]["count"] == meta["after"]
            and tables[name]["fingerprint"] == meta["target_fingerprint"],
            f"Baseline target mismatch: {name}"
        )

    print("TARGET BASELINE PASS", flush=True)


def backup(args, run, baseline, mode):
    options = [
        "--run-dir", run,
        "--baseline-dir", baseline,
        "--package-root", args.package_root,
        "--embedding-root", args.embedding_root,
        "--project", args.project,
        "--bucket", args.bucket,
    ]

    if args.dry_run_log:
        options.extend([
            "--dry-run-log", args.dry_run_log
        ])

    execute("backup_gcs", *options, mode)


def finalize(args, run, result):
    directory = run / "deployment"

    _, delta, fingerprints = validate_package(
        run, args.deploy_sha256
    )

    state = read_json(directory / "apply_state.json")
    log = directory / "apply.log"

    require(
        state["status"] == "COMMIT_CONFIRMED",
        "Unconfirmed COMMIT: do not finalize or retry apply"
    )
    require(
        state["run_id"] == delta["run_id"]
        and state["deploy_sha256"] == args.deploy_sha256
        and state["snapshot"] == delta["target_snapshot"]
        and state["b03_policy"] == delta["target_b03_policy"],
        "Apply state mismatch"
    )
    require(
        state["remote_project"] == args.project
        and state["remote_vm"] == args.remote_vm
        and state["remote_db"] == args.remote_db,
        "Remote deployment identity mismatch"
    )
    require(
        state["apply_log_sha256"] == file_sha256(log),
        "Apply log checksum mismatch"
    )

    verify_log(log, fingerprints)

    baseline, package = release_paths(args, result)

    if baseline.exists():
        print("REUSE EXISTING BASELINE")
    else:
        require(
            args.parent_baseline,
            "Parent baseline required for advancement"
        )

        execute(
            "advance_baseline",
            "--baseline-dir", args.parent_baseline,
            "--deployment-dir", directory,
            "--apply-log", log,
            "--deploy-sha256", args.deploy_sha256,
            "--output-dir", baseline,
        )

    validate_baseline(
        baseline, delta, args.deploy_sha256, log
    )

    mode = (
        "--upload-existing"
        if package.exists()
        else "--backup"
    )

    backup(args, run, baseline, mode)

    write_state(directory / "finalize_state.json", {
        "contract_version": "deployment-finalize-v1",
        "status": "FINALIZE_CONFIRMED",
        "run_id": delta["run_id"],
        "snapshot": delta["target_snapshot"],
        "b03_policy": delta["target_b03_policy"],
        "deploy_sha256": args.deploy_sha256,
        "apply_log_sha256": file_sha256(log),
        "baseline_dir": str(baseline),
        "package_dir": str(package),
        "bucket": args.bucket,
    })

    print("FINALIZATION RECEIPT SAVED")
    print("STATUS: DEPLOYMENT_FINALIZE_PASS")
    print("REMOTE_APPLY_PERFORMED: FALSE")


def verify_existing(args, run, result):
    require(args.existing_log, "Existing apply log required")

    log = Path(args.existing_log).resolve()

    _, delta, fingerprints = validate_package(
        run, args.deploy_sha256
    )

    verify_log(log, fingerprints)

    baseline, package = release_paths(args, result)

    require(baseline.is_dir(), "Missing target baseline")
    require(package.is_dir(), "Missing backup package")

    validate_baseline(
        baseline, delta, args.deploy_sha256, log
    )

    backup(args, run, baseline, "--verify-existing")

    print("=== DEPLOYMENT INTEGRATION RESULT ===")
    print("STATUS: DEPLOYMENT_INTEGRATION_PASS")
    print("REMOTE_APPLY_PERFORMED: FALSE")
    print("UPLOAD_PERFORMED: FALSE")
    print("DATABASE_CHANGES: NONE")


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--run-dir", required=True)
    parser.add_argument(
        "--step",
        required=True,
        choices=[
            "build", "apply",
            "finalize", "verify-existing"
        ],
    )

    parser.add_argument("--parent-baseline")
    parser.add_argument("--deploy-sha256")
    parser.add_argument("--existing-log")
    parser.add_argument("--dry-run-log")

    parser.add_argument(
        "--maintenance-confirmed",
        action="store_true"
    )

    parser.add_argument(
        "--local-db", default=os.environ.get("AF_LOCAL_DB", "content_exploration")
    )
    parser.add_argument(
        "--remote-db", default="content_exploration_r09"
    )
    parser.add_argument(
        "--remote-user", default="root"
    )
    parser.add_argument(
        "--remote-vm", default="content-exploration"
    )
    parser.add_argument(
        "--remote-zone", default="us-west1-a"
    )
    parser.add_argument(
        "--remote-container",
        default="exploration-postgres-pg18"
    )
    parser.add_argument(
        "--project", default="content-exploration"
    )
    parser.add_argument(
        "--bucket",
        default="gs://content-exploration-backups-904783797420"
    )
    parser.add_argument(
        "--baseline-root",
        default=str(Path.home() / "Backups/deployment-baselines")
    )
    parser.add_argument(
        "--package-root",
        default=str(Path.home() / "Backups/gcs-packages")
    )
    parser.add_argument(
        "--embedding-root",
        default="data/enrichment/enrichment_v2/embeddings"
    )

    args = parser.parse_args()
    start = time.monotonic()

    run = Path(args.run_dir).resolve()
    result = check_run(run)

    if args.step != "build":
        require(
            args.deploy_sha256,
            "Explicit deployment SHA256 required"
        )

    if args.step == "verify-existing":
        verify_existing(args, run, result)
    else:
        directory = run / "deployment"
        directory.mkdir(parents=True, exist_ok=True)

        with run_lock(directory):
            if args.step == "build":
                build(args, run)
            elif args.step == "apply":
                apply(args, run)
            elif args.step == "finalize":
                finalize(args, run, result)

    print(
        "ELAPSED_SECONDS:",
        round(time.monotonic() - start, 2)
    )


if __name__ == "__main__":
    main()
