# Create and load a pipeline run context (run dir, extraction dir, log and output paths).

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .incremental.parent_context import active_parent


def load_context(run_dir):
    path = Path(run_dir) / "context.json"
    context = json.loads(path.read_text())

    if context["contract_version"] != "pipeline-context-v1":
        raise RuntimeError("Unsupported context version")

    return context


def create_context(run_dir, extraction_dir=None):
    run_dir = Path(run_dir).resolve()

    if run_dir.exists():
        raise FileExistsError(run_dir)

    if extraction_dir is None:
        extraction_dir = run_dir / "extraction"
    else:
        extraction_dir = Path(extraction_dir).resolve()

        if not (extraction_dir / "manifest.json").is_file():
            raise RuntimeError("Missing extraction manifest")

    context = {
        "contract_version": "pipeline-context-v1",
        "run_id": uuid4().hex,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "run_dir": str(run_dir),
        **active_parent(),
        "extraction_dir": str(extraction_dir),
        "embedding_input_root": str(run_dir / "embedding_input"),
        "ranking_dir": str(run_dir / "ranking"),
        "deployment_dir": str(run_dir / "deployment"),
        "log_dir": str(run_dir / "logs"),
    }

    run_dir.mkdir(parents=True, exist_ok=False)

    with (run_dir / "context.json").open("x") as f:
        json.dump(context, f, indent=2)

    return context


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["init", "show"])
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--extraction-dir", type=Path)
    args = parser.parse_args()

    if args.action == "init":
        context = create_context(
            args.run_dir, args.extraction_dir
        )
    else:
        context = load_context(args.run_dir)

    print(json.dumps(context, indent=2))


if __name__ == "__main__":
    main()
