"""Execute an explicitly authorized remote deployment."""

import argparse
import json
import os
import re
import shlex
import subprocess
import tempfile
import time

from datetime import datetime, timezone
from pathlib import Path

from .baseline import file_sha256, sql_fingerprints
from .prepare import require, dynamic_keys


def now():
    return datetime.now(timezone.utc).isoformat()


def read_json(path):
    return json.loads(path.read_text())


def write_state(path, state, exclusive=False):
    if exclusive:
        with path.open("x") as f:
            json.dump(state, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        return

    fd, name = tempfile.mkstemp(
        prefix=".apply-state-",
        dir=path.parent
    )

    temp = Path(name)

    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())

        os.replace(temp, path)

    finally:
        temp.unlink(missing_ok=True)


def validate_package(run, expected_sha):
    directory = run / "deployment"

    deploy = directory / "deploy_v2.sql.gz"
    delta_path = directory / "delta_v1/manifest.json"

    context = read_json(run / "context.json")
    result = read_json(run / "result.json")
    delta = read_json(delta_path)

    require(
        re.fullmatch(r"[0-9a-f]{64}", expected_sha),
        "Invalid expected SHA256"
    )

    require(
        file_sha256(deploy) == expected_sha,
        "Deployment SQL checksum mismatch"
    )

    require(
        result["status"] == "SUCCESS"
        and delta["status"] == "LOCAL_DELTA_PASS",
        "Local pipeline validation incomplete"
    )

    require(
        context["run_id"] == result["run_id"] == delta["run_id"],
        "Run ID mismatch"
    )

    require(
        result["snapshot"] == delta["target_snapshot"]
        and result["b03_policy"] == delta["target_b03_policy"],
        "Target snapshot mismatch"
    )

    fingerprints = sql_fingerprints(deploy)

    parents = dynamic_keys(
        delta["parent_snapshot"],
        delta["parent_b03_policy"]
    )

    require(
        set(fingerprints)
        == set(delta["tables"]) | set(parents),
        "SQL fingerprint coverage mismatch"
    )

    for name, meta in delta["tables"].items():
        require(
            fingerprints[name] == meta["target_fingerprint"],
            f"SQL fingerprint mismatch: {name}"
        )

    print("DEPLOYMENT PACKAGE PASS", flush=True)
    print("FINGERPRINT GUARDS:", len(fingerprints))

    return deploy, delta, fingerprints


def verify_log(path, expected_tables):
    lines = path.read_text().splitlines()
    lines = [line.strip() for line in lines if line.strip()]

    require(bool(lines), "Empty deployment log")

    require(
        lines.count("=== ALL VALIDATION PASS ===") == 1,
        "Final validation marker missing or duplicated"
    )

    require(
        lines[-2:] == [
            "=== ALL VALIDATION PASS ===",
            "COMMIT"
        ],
        "Final COMMIT not confirmed"
    )

    require(
        "=== CHANGED ROWS DML PASS ===" in lines,
        "DML validation marker missing"
    )

    verified = []

    for line in lines:
        match = re.fullmatch(
            r"=== FINAL VERIFY ([a-z0-9_.]+) ===",
            line
        )

        if match:
            verified.append(match.group(1))

    require(
        len(verified) == len(set(verified)),
        "Duplicate final verification"
    )

    require(
        set(verified) == set(expected_tables),
        "Final verification coverage mismatch"
    )

    require(
        not any(
            re.search(
                r"(?:^|\s)(?:ERROR|FATAL|PANIC):",
                line
            )
            for line in lines
        ),
        "Database error found in log"
    )

    print("LOG FINGERPRINT COVERAGE PASS:", len(verified))
    print("COMMIT LOG PASS")


def remote_command(args):
    values = (
        args.remote_vm,
        args.remote_project,
        args.remote_zone,
        args.remote_container,
        args.remote_user,
        args.remote_db,
    )

    require(
        all(
            value and re.fullmatch(
                r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value
            )
            for value in values
        ),
        "Invalid remote configuration"
    )

    psql = shlex.join([
        "sudo", "-n", "docker", "exec", "-i",
        args.remote_container,
        "psql", "-X",
        "-v", "ON_ERROR_STOP=1",
        "-v", "apply=true",
        "-U", args.remote_user,
        "-d", args.remote_db,
        "-f", "-"
    ])

    pipeline = "gzip -dc | " + psql

    command = shlex.join([
        "bash", "-o", "pipefail", "-c", pipeline
    ])

    return [
        "gcloud", "compute", "ssh", args.remote_vm,
        f"--project={args.remote_project}",
        f"--zone={args.remote_zone}",
        "--tunnel-through-iap",
        "--quiet",
        f"--command={command}",
        "--", "-T",
        "-o", "BatchMode=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=10",
        "-o", "ConnectTimeout=15",
    ]


def apply(args, deploy, delta, fingerprints):
    directory = deploy.parent

    state_path = directory / "apply_state.json"
    log_path = directory / "apply.log"

    require(
        args.maintenance_confirmed,
        "Confirm Worker and concurrent writers are paused"
    )

    require(
        not state_path.exists(),
        "Existing deployment state: reconcile before proceeding"
    )

    require(
        not log_path.exists()
        and not list(directory.glob("apply_v*.????????"))
        and not list(directory.glob("apply_v*.*")),
        "Existing apply log: do not redeploy"
    )

    command = remote_command(args)

    state = {
        "contract_version": "remote-apply-v1",
        "run_id": delta["run_id"],
        "snapshot": delta["target_snapshot"],
        "b03_policy": delta["target_b03_policy"],
        "deploy_sha256": args.deploy_sha256,
        "remote_project": args.remote_project,
        "remote_vm": args.remote_vm,
        "remote_db": args.remote_db,
        "started_at": now(),
        "status": "STARTED",
        "log": str(log_path),
    }

    write_state(state_path, state, exclusive=True)

    try:
        with (
            deploy.open("rb") as source,
            log_path.open("x") as log
        ):
            with subprocess.Popen(
                command,
                stdin=source,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            ) as proc:
                for line in proc.stdout:
                    log.write(line)
                    log.flush()
                    print(line, end="", flush=True)

                code = proc.wait()

            log.flush()
            os.fsync(log.fileno())

        require(
            code == 0,
            f"Remote command failed: exit={code}"
        )

        verify_log(log_path, fingerprints)

        state.update({
            "status": "COMMIT_CONFIRMED",
            "completed_at": now(),
            "apply_log_sha256": file_sha256(log_path),
        })

        write_state(state_path, state)

    except BaseException as exc:
        state.update({
            "status": "UNKNOWN",
            "failed_at": now(),
            "error": repr(exc),
        })

        write_state(state_path, state)

        print("REMOTE COMMIT STATUS UNKNOWN", flush=True)
        print("DO NOT AUTOMATICALLY RETRY", flush=True)
        raise

    print("=== REMOTE APPLY RESULT ===")
    print("STATUS: COMMIT_CONFIRMED")
    print("LOG:", log_path)
    print("STATE:", state_path)


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--deploy-sha256", required=True)

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify-existing-log")

    parser.add_argument(
        "--maintenance-confirmed",
        action="store_true"
    )

    parser.add_argument("--remote-project")
    parser.add_argument("--remote-zone")
    parser.add_argument("--remote-vm")
    parser.add_argument("--remote-container")
    parser.add_argument("--remote-db")
    parser.add_argument("--remote-user", default="root")

    args = parser.parse_args()
    start = time.monotonic()

    run = Path(args.run_dir).resolve()

    deploy, delta, fingerprints = validate_package(
        run, args.deploy_sha256
    )

    if args.verify_existing_log:
        path = Path(args.verify_existing_log).resolve()
        verify_log(path, fingerprints)

        print("STATUS: EXISTING_APPLY_LOG_PASS")
        print("REMOTE_CONNECTION: NONE")
        print("DATABASE_CHANGES: NONE")
    else:
        apply(args, deploy, delta, fingerprints)

    print(
        "ELAPSED_SECONDS:",
        round(time.monotonic() - start, 2)
    )


if __name__ == "__main__":
    main()
