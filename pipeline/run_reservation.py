# Exclusive run reservation (claim, check, release) so only one pipeline run owns the local DB.

import argparse
import fcntl
import json
import os
import tempfile

from datetime import datetime, timezone
from pathlib import Path


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def write_atomic(path, value):
    fd, name = tempfile.mkstemp(
        prefix=".reservation-",
        dir=path.parent,
    )

    temp = Path(name)

    try:
        with os.fdopen(fd, "w") as f:
            json.dump(value, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())

        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def reservation(action, state_dir, run_dir=None):
    state_dir = Path(state_dir).resolve()
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    state_path = state_dir / "active_run.json"
    lock_path = state_dir / "reservation.lock"

    with lock_path.open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)

        current = (
            json.loads(state_path.read_text())
            if state_path.exists()
            else None
        )

        if action == "status":
            print(json.dumps(current, indent=2))
            return current

        run = Path(run_dir).resolve()
        context = json.loads((run / "context.json").read_text())

        require(
            context["contract_version"] == "pipeline-context-v1",
            "Unsupported context"
        )

        identity = {
            "run_id": context["run_id"],
            "run_dir": str(run),
        }

        matches = current is not None and all(
            current.get(k) == v
            for k, v in identity.items()
        )

        if action == "claim":
            if current is None:
                write_atomic(state_path, {
                    **identity,
                    "claimed_at": datetime.now(
                        timezone.utc
                    ).isoformat(),
                })
                print("RUN RESERVATION ACQUIRED")
            else:
                require(
                    matches,
                    f"Another run owns the pipeline: {current}"
                )
                print("RUN RESERVATION REUSED")

        elif action == "check":
            require(matches, "Run does not own pipeline")
            print("RUN RESERVATION PASS")

        elif action == "release":
            require(matches, "Run does not own pipeline")

            applied = json.loads(
                (run / "deployment/apply_state.json").read_text()
            )

            require(
                applied["run_id"] == identity["run_id"]
                and applied["status"] == "COMMIT_CONFIRMED",
                "Cannot release unconfirmed deployment"
            )

            receipt_path = (
                run / "deployment/finalize_state.json"
            )

            require(
                receipt_path.is_file(),
                "Finalization receipt missing"
            )

            receipt = json.loads(receipt_path.read_text())

            require(
                receipt.get("contract_version")
                == "deployment-finalize-v1"
                and receipt.get("status")
                == "FINALIZE_CONFIRMED",
                "Finalization not confirmed"
            )

            for key in (
                "run_id",
                "snapshot",
                "b03_policy",
                "deploy_sha256",
                "apply_log_sha256",
            ):
                require(
                    key in receipt
                    and key in applied
                    and receipt[key] == applied[key],
                    f"Finalization receipt mismatch: {key}"
                )

            state_path.unlink()
            print("RUN RESERVATION RELEASED")

        else:
            raise RuntimeError(f"Unsupported action: {action}")


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "action",
        choices=["claim", "check", "release", "status"],
    )
    parser.add_argument("--run-dir")
    parser.add_argument("--state-dir")

    args = parser.parse_args()

    if args.action != "status":
        require(args.run_dir, "Run directory required")

    state_dir = (
        args.state_dir
        or Path(os.environ["AIRFLOW_HOME"])
        / "content-exploration-control"
    )

    reservation(args.action, state_dir, args.run_dir)


if __name__ == "__main__":
    main()
