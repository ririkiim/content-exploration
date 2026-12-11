"""Package and verify immutable GCS deployment backups."""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

from pathlib import Path

from .baseline import file_sha256, require


CORE_FILES = (
    "baseline.tar.gz",
    "deployment-artifacts.tar.gz",
    "pipeline-result.tar.gz",
)

CACHE_FILES = (
    "topic-cache.tar.gz",
    "concept-cache.tar.gz",
)

ALL_FILES = CORE_FILES + CACHE_FILES + (
    "SHA256SUMS",
    "CACHE_SHA256SUMS",
)

CONCEPT_CACHE = "bge_m3_dense_1024_len128_v1"


def read_json(path):
    return json.loads(path.read_text())


def archive(output, entries):
    with tarfile.open(
        output, "w:gz", compresslevel=1
    ) as tar:
        for source, name in entries:
            require(source.exists(), f"Missing source: {source}")
            tar.add(source, arcname=name)

    print("PACKAGE PASS", output.name, flush=True)


def write_checksums(directory, names, filename):
    lines = [
        f"{file_sha256(directory / name)}  {name}"
        for name in names
    ]

    (directory / filename).write_text(
        "\n".join(lines) + "\n"
    )


def verify_checksums(directory, names, filename):
    expected = {}

    for line in (directory / filename).read_text().splitlines():
        digest, name = line.split(None, 1)
        name = name.strip()

        require(name not in expected, f"Duplicate checksum: {name}")
        require(
            re.fullmatch(r"[0-9a-f]{64}", digest),
            f"Invalid SHA256: {name}"
        )

        expected[name] = digest

    require(set(expected) == set(names), "Checksum coverage mismatch")

    for name in names:
        require(
            file_sha256(directory / name) == expected[name],
            f"Local SHA256 mismatch: {name}"
        )
        print("LOCAL SHA256 PASS", name, flush=True)


def validate_context(run, baseline):
    context = read_json(run / "context.json")
    result = read_json(run / "result.json")
    provenance = read_json(baseline / "provenance.json")

    require(result["status"] == "SUCCESS", "Pipeline incomplete")

    require(
        provenance["status"] == "BASELINE_ADVANCE_PASS",
        "Baseline not validated"
    )

    require(
        context["run_id"] == result["run_id"] == provenance["run_id"],
        "Run ID mismatch"
    )

    require(
        result["snapshot"] == provenance["snapshot"]
        and result["b03_policy"] == provenance["b03_policy"],
        "Baseline target mismatch"
    )

    require(
        file_sha256(baseline / "deploy.sql.gz")
        == provenance["deploy_sha256"],
        "Baseline deployment checksum mismatch"
    )

    require(
        file_sha256(baseline / "apply.log")
        == provenance["apply_log_sha256"],
        "Baseline apply log checksum mismatch"
    )

    require(
        file_sha256(run / "deployment/delta_v1/manifest.json")
        == provenance["delta_manifest_sha256"],
        "Delta manifest checksum mismatch"
    )

    require(
        re.fullmatch(
            r"\d{8}T\d{12}Z", result["snapshot"]
        ),
        "Invalid snapshot"
    )

    require(
        isinstance(result["b03_policy"], int)
        and result["b03_policy"] > 0,
        "Invalid B03 policy"
    )

    return result


def package(args, run, baseline, result, output):
    require(not output.exists(), "Backup package already exists")

    embeddings = Path(args.embedding_root).resolve()
    snapshot = result["snapshot"]

    deployment = run / "deployment"

    artifacts = [
        "delta_v1",
        "schema_v1.json",
        "ddl_manifest_v1.json",
        "snapshot_ddl_v1.sql",
        "view_switch_v1.sql",
    ]

    if args.dry_run_log:
        dry_log = Path(args.dry_run_log).resolve()

        require(
            dry_log.parent == deployment,
            "Dry run log must belong to deployment"
        )

        artifacts.append(dry_log.name)

    output.parent.mkdir(parents=True, exist_ok=True)

    temp = Path(tempfile.mkdtemp(
        prefix=".gcs-package-",
        dir=output.parent
    ))

    try:
        archive(
            temp / "baseline.tar.gz",
            [(baseline, ".")]
        )

        archive(
            temp / "deployment-artifacts.tar.gz",
            [(deployment / n, n) for n in artifacts]
        )

        archive(
            temp / "pipeline-result.tar.gz",
            [
                (run / n, n)
                for n in (
                    "context.json",
                    "result.json",
                    "ranking_inputs.json",
                )
            ]
        )

        archive(
            temp / "topic-cache.tar.gz",
            [
                (
                    embeddings / "topics" / snapshot,
                    f"topics/{snapshot}"
                )
            ]
        )

        archive(
            temp / "concept-cache.tar.gz",
            [(embeddings / CONCEPT_CACHE, CONCEPT_CACHE)]
        )

        write_checksums(temp, CORE_FILES, "SHA256SUMS")
        write_checksums(temp, CACHE_FILES, "CACHE_SHA256SUMS")

        require(
            not output.exists(),
            "Backup destination appeared during packaging"
        )

        temp.rename(output)

    except BaseException:
        shutil.rmtree(temp, ignore_errors=True)
        raise

    print("PACKAGE CREATION PASS", output)


def md5_base64(path):
    with path.open("rb") as f:
        return base64.b64encode(
            hashlib.file_digest(f, "md5").digest()
        ).decode()


def verify_archive_identity(output, run, baseline):
    checks = (
        (
            "baseline.tar.gz",
            "provenance.json",
            baseline / "provenance.json",
        ),
        (
            "pipeline-result.tar.gz",
            "context.json",
            run / "context.json",
        ),
        (
            "pipeline-result.tar.gz",
            "result.json",
            run / "result.json",
        ),
        (
            "deployment-artifacts.tar.gz",
            "delta_v1/manifest.json",
            run / "deployment/delta_v1/manifest.json",
        ),
    )

    for archive_name, member_name, source in checks:
        with tarfile.open(output / archive_name, "r:gz") as tar:
            matches = [
                m for m in tar.getmembers()
                if m.name.removeprefix("./") == member_name
            ]

            require(
                len(matches) == 1 and matches[0].isfile(),
                f"Missing or ambiguous archive member: {member_name}"
            )

            with tar.extractfile(matches[0]) as f:
                require(
                    f.read() == source.read_bytes(),
                    f"Archive source mismatch: {member_name}"
                )

        print("ARCHIVE IDENTITY PASS", member_name)


def upload(project, destination, output):
    env = dict(os.environ)
    env["CLOUDSDK_STORAGE_PARALLEL_COMPOSITE_UPLOAD_ENABLED"] = "False"

    for name in ALL_FILES:
        path = output / name

        subprocess.run(
            [
                "gcloud", "storage", "cp",
                str(path), f"{destination}/{name}",
                f"--project={project}",
                "--no-clobber",
                f"--content-md5={md5_base64(path)}",
            ],
            stdin=subprocess.DEVNULL,
            env=env,
            check=True,
        )


def verify_remote(project, destination, output):
    total = 0

    for name in ALL_FILES:
        path = output / name

        raw = subprocess.check_output(
            [
                "gcloud", "storage", "objects", "describe",
                f"{destination}/{name}",
                f"--project={project}",
                "--format=json",
            ],
            stdin=subprocess.DEVNULL,
            text=True,
        )

        meta = json.loads(raw)

        remote_md5 = (
            meta.get("md5_hash") or meta.get("md5Hash")
        )

        require(
            remote_md5 == md5_base64(path),
            f"Remote MD5 mismatch: {name}"
        )

        size = path.stat().st_size

        require(
            int(meta["size"]) == size,
            f"Remote size mismatch: {name}"
        )

        total += size

        print("REMOTE PASS", name, size, flush=True)

    return total


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--baseline-dir", required=True)
    parser.add_argument("--package-root", required=True)
    parser.add_argument("--embedding-root")
    parser.add_argument("--project", required=True)
    parser.add_argument("--bucket", required=True)
    parser.add_argument("--dry-run-log")

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--backup", action="store_true")
    mode.add_argument("--upload-existing", action="store_true")
    mode.add_argument("--verify-existing", action="store_true")

    args = parser.parse_args()
    start = time.monotonic()

    require(
        re.fullmatch(r"gs://[a-z0-9][a-z0-9._-]+", args.bucket),
        "Invalid bucket URI"
    )

    run = Path(args.run_dir).resolve()
    baseline = Path(args.baseline_dir).resolve()

    result = validate_context(run, baseline)

    release = (
        f'{result["snapshot"]}-p{result["b03_policy"]}'
    )

    output = Path(args.package_root).resolve() / release
    destination = f"{args.bucket}/releases/{release}"

    if args.backup:
        require(args.embedding_root, "Embedding root required")
        package(args, run, baseline, result, output)

    require(output.is_dir(), "Backup package not found")

    verify_checksums(output, CORE_FILES, "SHA256SUMS")
    verify_checksums(output, CACHE_FILES, "CACHE_SHA256SUMS")

    verify_archive_identity(output, run, baseline)

    if args.backup or args.upload_existing:
        upload(args.project, destination, output)

    total = verify_remote(args.project, destination, output)

    print("=== GCS BACKUP RESULT ===")
    print("STATUS: GCS_BACKUP_PASS")
    print("OBJECTS:", len(ALL_FILES))
    print("TOTAL_BYTES:", total)
    print("TOTAL_GiB:", round(total / 1024**3, 3))
    print("LOCAL:", output)
    print("REMOTE:", destination)
    print("UPLOAD_PERFORMED:", not args.verify_existing)
    print("DATABASE_CHANGES: NONE")
    print("ELAPSED_SECONDS:", round(time.monotonic() - start, 2))


if __name__ == "__main__":
    main()
