"""Validate a previously applied deployment baseline."""

import argparse
import csv
import gzip
import hashlib
import json
import re
import sys
import time

from collections import defaultdict, deque
from pathlib import Path


csv.field_size_limit(sys.maxsize)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def file_sha256(path, opener=open):
    with opener(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fingerprint(hashes):
    digest = hashlib.md5()

    for h in sorted(hashes):
        digest.update(h.encode("ascii"))

    return digest.hexdigest()


def validate_hash(h):
    require(
        re.fullmatch(r"[0-9a-f]{32}", h),
        f"Invalid row hash: {h}"
    )


def _legacy_sql_fingerprints(path):
    """Recover approved final fingerprints from deployment SQL."""

    expected = {}
    recent = deque(maxlen=24)
    inside_copy = False

    with gzip.open(path, "rt") as f:
        for line in f:
            s = line.strip()

            if inside_copy:
                if s == r"\.":
                    inside_copy = False
                continue

            if (
                re.match(r"^(?:\\copy|COPY)\b", s, re.I)
                and re.search(r"\bFROM\s+STDIN\b", s, re.I)
            ):
                inside_copy = True
                recent.clear()
                continue

            match = re.search(
                r"'([a-z0-9_.]+): final fingerprint mismatch'",
                s
            )

            if match:
                name = match.group(1)
                block = "\n".join(recent)

                values = re.findall(
                    r"\)\s*x\s*\)\s*=\s*'([0-9a-f]{32})'",
                    block
                )

                require(
                    len(values) == 1,
                    f"Ambiguous SQL fingerprint: {name}"
                )

                require(
                    name not in expected,
                    f"Duplicate SQL fingerprint: {name}"
                )

                require(
                    "string_agg" in block
                    and "md5(to_jsonb(t)::text)" in block,
                    f"Unexpected hash format: {name}"
                )

                expected[name] = values[0]
                recent.clear()

            else:
                recent.append(s)

    return expected



def sql_fingerprints(path):
    """Read legacy and current deployment fingerprint guards."""
    legacy = _legacy_sql_fingerprints(path)

    if legacy:
        return legacy

    expected = {}
    name = None
    block = []
    inside_copy = False

    with gzip.open(path, "rt") as f:
        for line in f:
            s = line.strip()

            if inside_copy:
                if s == r"\.":
                    inside_copy = False
                continue

            if (
                re.match(r"^(?:\\copy|COPY)\b", s, re.I)
                and re.search(r"\bFROM\s+STDIN\b", s, re.I)
            ):
                inside_copy = True
                continue

            match = re.fullmatch(
                r"\\echo === FINAL VERIFY ([a-z0-9_.]+) ===",
                s
            )

            if match:
                require(name is None, "Unclosed fingerprint guard")
                name = match.group(1)
                block = []
                continue

            if name is None:
                continue

            block.append(s)

            if s != "$af05$;":
                continue

            body = " ".join(v for v in block if v)

            values = re.findall(
                r"\)\)\s*=\s*'([0-9a-f]{32})'",
                body
            )

            relation = ".".join(
                '"' + part + '"'
                for part in name.split(".")
            )

            require(len(values) == 1,
                    f"Invalid fingerprint guard: {name}")

            require(
                "md5(to_jsonb(t)::text)" in body
                and 'ORDER BY h COLLATE "C"' in body
                and f"FROM {relation} t" in body
                and re.search(r"SELECT count\(\*\) = \d+", body)
                and (
                    f"Final fingerprint mismatch: {name}"
                    in body
                ),
                f"Unexpected fingerprint format: {name}"
            )

            require(name not in expected,
                    f"Duplicate fingerprint: {name}")

            expected[name] = values[0]

            name = None
            block = []

    require(name is None, "Incomplete fingerprint guard")
    require(bool(expected), "No SQL fingerprints found")

    return expected


def load_baseline(directory):
    base = Path(directory).resolve()

    apply_log = (base / "apply.log").read_text()

    require(
        "=== ALL VALIDATION PASS ===" in apply_log
        and apply_log.strip().endswith("COMMIT"),
        "Previous deployment was not committed successfully"
    )

    manifest = json.loads(
        (base / "relations/manifest.json").read_text()
    )

    keys = json.loads(
        (base / "relation_keys.json").read_text()
    )

    require(
        set(keys) == set(manifest["tables"]),
        "Relation manifest/key mismatch"
    )

    expected = sql_fingerprints(
        base / "deploy.sql.gz"
    )

    graph_tables = {
        "NODE": "graph_store_v1.node",
        "EDGE": "graph_store_v1.edge",
    }

    current = set(keys) | set(graph_tables.values())
    retained = manifest.get("retained_parent_fingerprints", {})

    require(
        isinstance(retained, dict),
        "Invalid retained parent fingerprints"
    )

    require(
        not (current & set(retained)),
        "Retained parent overlaps active baseline"
    )

    require(
        set(expected) == current | set(retained),
        "Deployment SQL table coverage mismatch"
    )

    for name, fp in retained.items():
        validate_hash(fp)

        require(
            expected[name] == fp,
            f"Retained parent fingerprint mismatch: {name}"
        )

    states = {}

    for name, meta in manifest["tables"].items():
        path = base / "relations" / f"{name}.csv.gz"

        compressed_sha = file_sha256(path)

        require(
            compressed_sha == meta["sha256"]
            or file_sha256(path, gzip.open) == meta["sha256"],
            f"File checksum mismatch: {name}"
        )

        hashes = []
        identities = set()

        with gzip.open(path, "rt", newline="") as f:
            for h, payload in csv.reader(f):
                validate_hash(h)

                require(
                    hashlib.md5(
                        payload.encode("utf-8")
                    ).hexdigest() == h,
                    f"Row hash mismatch: {name}"
                )

                record = json.loads(payload)

                identity = tuple(
                    record[k] for k in keys[name]
                )

                require(
                    None not in identity,
                    f"NULL identity: {name}"
                )

                require(
                    identity not in identities,
                    f"Duplicate identity: {name}"
                )

                identities.add(identity)
                hashes.append(h)

        fp = fingerprint(hashes)

        require(
            len(hashes) == meta["rows"],
            f"Row count mismatch: {name}"
        )

        require(
            fp == expected[name],
            f"Approved fingerprint mismatch: {name}"
        )

        states[name] = {
            "count": len(hashes),
            "fingerprint": fp,
            "keys": keys[name],
            "file_sha256": compressed_sha,
        }

        print(
            f"BASELINE PASS {name} "
            f"rows={len(hashes)}",
            file=sys.stderr
        )

    graph_path = base / "graph_local.csv"
    graph_hashes = defaultdict(list)
    graph_keys = set()

    with graph_path.open(newline="") as f:
        for kind, subtype, key, h in csv.reader(f):
            require(kind in graph_tables, kind)
            require(bool(key), "Empty graph key")
            validate_hash(h)

            identity = (kind, key)

            require(
                identity not in graph_keys,
                f"Duplicate graph key: {identity}"
            )

            graph_keys.add(identity)
            graph_hashes[kind].append(h)

    graph_sha = file_sha256(graph_path)

    for kind, name in graph_tables.items():
        hashes = graph_hashes[kind]
        fp = fingerprint(hashes)

        require(
            fp == expected[name],
            f"Approved graph fingerprint mismatch: {name}"
        )

        states[name] = {
            "count": len(hashes),
            "fingerprint": fp,
            "keys": [
                "node_key" if kind == "NODE" else "edge_key"
            ],
            "file_sha256": graph_sha,
        }

        print(
            f"BASELINE PASS {name} "
            f"rows={len(hashes)}",
            file=sys.stderr
        )

    return {
        "contract_version": "deployment-baseline-v1",
        "status": "BASELINE_FILES_PASS",
        "source_directory": str(base),
        "source_deploy_sha256": file_sha256(
            base / "deploy.sql.gz"
        ),
        "source_apply_log_sha256": file_sha256(
            base / "apply.log"
        ),
        "tables": states,
        "remote_state_verified": False,
        "deployment_authorized": False,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline-dir", required=True)
    args = parser.parse_args()

    start = time.monotonic()
    result = load_baseline(args.baseline_dir)

    print("=== BASELINE VALIDATION ===")
    print("TABLES:", len(result["tables"]))
    print("STATUS:", result["status"])
    print(
        "ELAPSED_SECONDS:",
        round(time.monotonic() - start, 2)
    )
    print("REMOTE_STATE_VERIFIED: FALSE")
    print("DEPLOYMENT_AUTHORIZED: FALSE")
    print("DATABASE_CHANGES: NONE")


if __name__ == "__main__":
    main()
