"""Create policy-qualified incremental input snapshots."""

import argparse
import hashlib
import json
import os
import tempfile

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter

import psycopg
from dotenv import load_dotenv

from build_relations.enrichment_v2.pipeline.inputs import (
    active_policy,
    load_topics,
    require_eligible,
    require_topic_owners,
)


def create_snapshot(conn, purpose, content_ids, output_root):
    policy = active_policy(conn)

    topics = load_topics(
        conn, purpose, content_ids=content_ids
    )

    require_eligible(
        conn,
        [r["content_id"] for r in topics],
        purpose
    )

    require_topic_owners(
        conn,
        [(r["topic_id"], r["content_id"]) for r in topics],
        purpose
    )

    payload = "".join(
        json.dumps(
            r, ensure_ascii=False,
            sort_keys=True, default=str,
            separators=(",", ":")
        ) + "\n"
        for r in topics
    ).encode("utf-8")

    digest = hashlib.sha256(payload).hexdigest()

    now = datetime.now(timezone.utc)
    run_id = now.strftime("%Y%m%dT%H%M%S%fZ")

    manifest = {
        "contract_version": "pipeline-input-v1",
        "run_id": run_id,
        "created_at": now.isoformat(),
        "policy_version": policy,
        "purpose": purpose,
        "selection": (
            "FULL" if content_ids is None else "SUBSET"
        ),
        "requested_content_ids": (
            None if content_ids is None
            else sorted(set(content_ids))
        ),
        "topic_count": len(topics),
        "content_count": len({
            r["content_id"] for r in topics
        }),
        "topics_by_type": dict(Counter(
            r["content_type"] for r in topics
        )),
        "input_file": "topics.jsonl",
        "input_sha256": digest
    }

    output_root.mkdir(parents=True, exist_ok=True)
    final = output_root / run_id

    with tempfile.TemporaryDirectory(
        dir=output_root, prefix=".building-"
    ) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir()

        (stage / "topics.jsonl").write_bytes(payload)

        (stage / "manifest.json").write_text(
            json.dumps(
                manifest, ensure_ascii=False, indent=2
            ),
            encoding="utf-8"
        )

        if final.exists():
            raise FileExistsError(final)

        stage.rename(final)

    return final, manifest



def validate_snapshot(conn, path, purpose):
    """Validate integrity and current policy before reuse."""
    path = Path(path)

    manifest = json.loads(
        (path / "manifest.json").read_text()
    )

    if manifest["contract_version"] != "pipeline-input-v1":
        raise RuntimeError("Unsupported snapshot contract")

    if manifest["purpose"] != purpose:
        raise RuntimeError("Snapshot purpose mismatch")

    if manifest["policy_version"] != active_policy(conn):
        raise RuntimeError("Snapshot policy mismatch")

    payload = (path / "topics.jsonl").read_bytes()

    if hashlib.sha256(payload).hexdigest() != manifest["input_sha256"]:
        raise RuntimeError("Snapshot checksum mismatch")

    rows = [
        json.loads(line)
        for line in payload.splitlines()
        if line.strip()
    ]

    pairs = [
        (int(r["topic_id"]), int(r["content_id"]))
        for r in rows
    ]

    if len(rows) != manifest["topic_count"]:
        raise RuntimeError("Snapshot topic count mismatch")

    if len({t for t,c in pairs}) != len(rows):
        raise RuntimeError("Duplicate snapshot topic")

    if len({c for t,c in pairs}) != manifest["content_count"]:
        raise RuntimeError("Snapshot content count mismatch")

    require_eligible(
        conn, [c for t,c in pairs], purpose
    )

    require_topic_owners(conn, pairs, purpose)

    current = {
        int(r["topic_id"]): r
        for r in load_topics(
            conn, purpose,
            content_ids=[c for t,c in pairs]
        )
    }

    for row in rows:
        now = current[int(row["topic_id"])]

        old_payload = json.dumps(
            row, sort_keys=True, default=str
        )
        new_payload = json.dumps(
            now, sort_keys=True, default=str
        )

        if old_payload != new_payload:
            raise RuntimeError(
                f"Snapshot topic changed: {row['topic_id']}"
            )

    return rows, manifest


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--purpose",
        required=True,
        choices=["embedding", "relation_build"]
    )

    parser.add_argument(
        "--content-id",
        type=int,
        action="append",
        default=None
    )

    parser.add_argument(
        "--output-root",
        required=True,
        type=Path
    )

    args = parser.parse_args()

    load_dotenv(dotenv_path=Path.cwd()/".env")

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"]
    ) as conn:
        conn.execute("""
            SET TRANSACTION ISOLATION LEVEL
            REPEATABLE READ READ ONLY
        """)

        path, manifest = create_snapshot(
            conn,
            args.purpose,
            args.content_id,
            args.output_root
        )

    print(json.dumps(
        manifest, ensure_ascii=False, indent=2
    ))
    print("Snapshot:", path)


if __name__ == "__main__":
    main()
