import os
import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from .context import load_context

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = "build_relations.enrichment_v2.pipeline"


def verify_extraction(context):
    directory = Path(context["extraction_dir"])
    manifest = json.loads(
        (directory / "manifest.json").read_text()
    )

    if (
        manifest["contract_version"] != "extraction-export-v1"
        or manifest["status"] != "SUCCESS"
    ):
        raise RuntimeError("Invalid extraction manifest")

    for name in (
        "snapshot.csv",
        "evidence.csv",
        "local_releases.jsonl",
    ):
        with (directory / name).open("rb") as f:
            actual = hashlib.file_digest(f, "sha256").hexdigest()

        if actual != manifest["sha256"][name]:
            raise RuntimeError(f"Checksum mismatch: {name}")

    return manifest



def run_command(context, name, command, stdin=None, env=None):
    log_dir = Path(context["log_dir"])
    log_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now(timezone.utc).strftime(
        "%Y%m%dT%H%M%S%fZ"
    )

    log = log_dir / f"{name}-{timestamp}.log"

    print(f"START | {name}", flush=True)

    with log.open("x") as f:
        result = subprocess.run(
            command,
            cwd=ROOT,
            stdin=stdin,
            env=env,
            stdout=f,
            stderr=subprocess.STDOUT,
        )

    if result.returncode != 0:
        raise RuntimeError(f"FAILED | {name} | log={log}")

    print(f"PASS | {name} | log={log}", flush=True)
    return log


def run_step(context, name, module, args):
    return run_command(
        context,
        name,
        [
            sys.executable,
            "-m",
            f"{PACKAGE}.{module}",
            *map(str, args),
        ],
    )


def sync_stage(context, commit=False):
    manifest = verify_extraction(context)

    if manifest["no_changes"]:
        print("SKIP | sync_extraction | no changes")
        return

    args = ["--snapshot", context["extraction_dir"]]

    if commit:
        args.append("--commit")

    return run_step(
        context,
        "sync_extraction",
        "incremental.sync_extraction",
        args,
    )



def refresh_policy_stage(context):
    from .incremental.sync_extraction import connect_local

    with connect_local() as conn:
        result = conn.execute(
            "SELECT content_policy_v1.refresh_active_policy()"
        ).fetchone()

        conn.commit()

    print("PASS | refresh_policy", flush=True)
    return result


def snapshot_stage(context):
    from .snapshot import create_snapshot, validate_snapshot
    from .incremental.sync_extraction import connect_local

    root = Path(context["embedding_input_root"])

    existing = [
        p.parent
        for p in root.rglob("manifest.json")
    ]

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        if len(existing) > 1:
            raise RuntimeError("Ambiguous embedding snapshot")

        if existing:
            path = existing[0]
            validate_snapshot(conn, path, "embedding")
            print("REUSE | embedding_snapshot", path.name)

        else:
            path, manifest = create_snapshot(
                conn,
                "embedding",
                None,
                root,
            )
            print("PASS | embedding_snapshot", path.name)

    return path



def file_sha256(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def embedding_stage(context, snapshot_path):
    from .snapshot import validate_snapshot
    from .incremental.sync_extraction import connect_local

    snapshot_path = Path(snapshot_path)

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        _, manifest = validate_snapshot(
            conn, snapshot_path, "embedding"
        )

        releases = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

    if len(releases) != 1:
        raise RuntimeError("Invalid dictionary release")

    parent = ROOT / context["parent_embedding_dir"]
    output = parent.parent / manifest["run_id"]

    if not output.exists():
        run_step(
            context,
            "embed_topics",
            "incremental.embed_topics",
            [
                "--parent", context["parent_snapshot"],
                "--snapshot", snapshot_path,
            ],
        )
    else:
        print("REUSE | embed_topics", output.name)

    meta = json.loads(
        (output / "metadata.json").read_text()
    )

    parent_meta = json.loads(
        (parent / "metadata.json").read_text()
    )

    expected = {
        "snapshot_id": manifest["run_id"],
        "parent_snapshot_id": context["parent_snapshot"],
        "parent_vector_sha256": parent_meta["vector_sha256"],
        "dictionary_release_id": releases[0][0],
        "source_topic_sha256": file_sha256(
            snapshot_path / "topics.jsonl"
        ),
        "vector_sha256": file_sha256(
            output / "topic_embeddings.npz"
        ),
    }

    for key, value in expected.items():
        if meta.get(key) != value:
            raise RuntimeError(f"Embedding mismatch: {key}")

    if not (output / "topics.json").is_file():
        raise RuntimeError("Missing topics.json")

    return output


def prepare_b03_stage(context, snapshot_path):
    snapshot = json.loads(
        (Path(snapshot_path) / "manifest.json").read_text()
    )["run_id"]

    embedding_dir = (
        ROOT / context["parent_embedding_dir"]
    ).parent / snapshot

    metadata = json.loads(
        (embedding_dir / "metadata.json").read_text()
    )

    if metadata["snapshot_id"] != snapshot:
        raise RuntimeError("Embedding snapshot mismatch")

    output = (
        Path(__file__).resolve().parents[1]
        / "embedding/incremental/results"
        / snapshot
    )

    if not output.exists():
        run_step(
            context,
            "prepare_b03",
            "incremental.prepare_b03",
            [
                "--embedding-dir", embedding_dir,
                "--parent-policy", context["parent_b03_policy"],
            ],
        )

    manifest = json.loads(
        (output / "manifest.json").read_text()
    )

    if manifest["parent_policy_id"] != context["parent_b03_policy"]:
        raise RuntimeError("B03 parent mismatch")

    return snapshot


def load_b03_stage(context, snapshot, commit=False):
    import re

    args = ["--snapshot", snapshot]

    if commit:
        args.append("--commit")

    log = run_step(
        context,
        "load_b03",
        "incremental.load_b03",
        args,
    )

    policies = re.findall(
        '(?m)^POLICY_ID:\\s*(\\d+)\\s*$',
        log.read_text(),
    )

    if len(policies) != 1:
        raise RuntimeError("Cannot identify B03 policy")

    if commit:
        return int(policies[0])

    return None



def b03_state(context, snapshot):
    import re
    from .incremental.sync_extraction import connect_local

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )

        definitions = conn.execute("""
            SELECT
                pg_get_viewdef(
                    'serving_v1.topic_concept'::regclass, true
                ),
                pg_get_viewdef(
                    'serving_integration_v1.topic_concept_link'
                    ::regclass, true
                )
        """).fetchone()

        policies = set(map(int, re.findall(
            '\\bd\\.policy_id\\s*=\\s*(\\d+)',
            definitions[0],
        )))

        serving = set(map(int, re.findall(
            'topic_concept_link_p(\\d+)_snapshot',
            definitions[1],
        )))

        if len(policies) != 1 or policies != serving:
            raise RuntimeError("B03 active policy mismatch")

        registered = conn.execute("""
            SELECT policy_id
            FROM enrichment.concept_link_policy
            WHERE parent_policy_id = %s
              AND selected_parameters->>'snapshot_id' = %s
        """, (
            context["parent_b03_policy"],
            snapshot,
        )).fetchall()

    if len(registered) > 1:
        raise RuntimeError("Ambiguous registered B03 policy")

    return {
        "active": next(iter(policies)),
        "registered": registered[0][0] if registered else None,
    }



def run_local_sql(
    context, name, *,
    script=None, statement=None, variables=None
):
    if (script is None) == (statement is None):
        raise ValueError("Specify script or statement")

    command = [
        "docker", "exec", "-i",
        "content-exploration-pgdatabase-1",
        "psql", "-X",
        "-U", "root",
        "-d", os.environ.get("AF_LOCAL_DB", "content_exploration"),
        "-v", "ON_ERROR_STOP=1",
        "-P", "pager=off",
    ]

    for key, value in (variables or {}).items():
        command.extend(["-v", f"{key}={value}"])

    if statement is not None:
        return run_command(
            context, name, command + ["-c", statement]
        )

    with Path(script).open() as source:
        return run_command(
            context, name, command, stdin=source
        )


def apply_b03_stage(context, policy, apply=False):
    return run_local_sql(
        context,
        "apply_b03" if apply else "apply_b03_dry_run",
        script=(
            ROOT / "build_relations/enrichment_v2/pipeline/"
            "incremental/apply_b03.sql"
        ),
        variables={
            "parent_policy": context["parent_b03_policy"],
            "policy": policy,
            "apply": "on" if apply else "off",
        },
    )


def b03_stage(context, snapshot_path, *, commit=False):
    snapshot = json.loads(
        (Path(snapshot_path) / "manifest.json").read_text()
    )["run_id"]

    state = b03_state(context, snapshot)

    if state["active"] != context["parent_b03_policy"]:
        if state["active"] == state["registered"]:
            print("REUSE | B03 active policy", state["active"])
            return state["active"]

        raise RuntimeError("Unexpected active B03 policy")

    prepare_b03_stage(context, snapshot_path)

    policy = load_b03_stage(
        context, snapshot, commit=commit
    )

    if not commit:
        return None

    if b03_state(context, snapshot)["registered"] != policy:
        raise RuntimeError("Registered B03 policy mismatch")

    apply_b03_stage(context, policy, apply=False)
    apply_b03_stage(context, policy, apply=True)

    if b03_state(context, snapshot)["active"] != policy:
        raise RuntimeError("B03 activation failed")

    return policy



def b04_candidates_stage(context, snapshot_path, b03_policy):
    snapshot = json.loads(
        (Path(snapshot_path) / "manifest.json").read_text()
    )["run_id"]

    state = b03_state(context, snapshot)

    if state["active"] != b03_policy:
        raise RuntimeError("B04 requires active B03 policy")

    root = (
        ROOT / context["parent_embedding_dir"]
    ).parent / snapshot

    current = root / "service_topic_candidates_v1"
    merged = root / "service_topic_candidates_v2"

    parent_args = [
        "--snapshot", snapshot,
        "--parent", context["parent_snapshot"],
    ]

    carry_args = parent_args + [
        "--parent-candidate-dir",
        context["parent_candidate_dir"],
    ]

    policy_args = [
        "--b03-policy", b03_policy,
    ]

    # 1. Candidate generation
    if not current.exists():
        run_step(
            context,
            "prepare_b04",
            "incremental.prepare_b04",
            parent_args + policy_args,
        )
    else:
        print("REUSE | B04 candidates")

    summary = json.loads(
        (current / "summary.json").read_text()
    )

    if (
        summary["snapshot_id"] != snapshot
        or summary["parent_snapshot_id"] != context["parent_snapshot"]
        or summary["b03_policy_id"] != b03_policy
        or summary["candidate_file_sha256"]
        != file_sha256(current / "candidates.jsonl")
    ):
        raise RuntimeError("B04 candidate mismatch")

    # 2. Cross-Encoder
    ce = current / "cross_encoder_v1"

    phases = (
        ("full",)
        if (ce / "summary.json").exists()
        else ("plan", "pilot", "full")
    )

    for phase in phases:
        run_step(
            context,
            f"score_b04_{phase}",
            "incremental.score_b04",
            parent_args + ["--phase", phase],
        )

    # 3. Evidence and carry-over inputs
    evidence = current / "evidence_inputs_v1"

    if not evidence.exists():
        run_step(
            context,
            "prepare_b04_evidence",
            "incremental.prepare_b04_evidence",
            carry_args + policy_args,
        )
    else:
        print("REUSE | B04 evidence")

    manifest = json.loads(
        (evidence / "manifest.json").read_text()
    )

    if (
        manifest["snapshot"] != snapshot
        or manifest["parent"] != context["parent_snapshot"]
        or manifest["b03_policy"] != b03_policy
        or manifest["candidate_sha256"]
        != summary["candidate_file_sha256"]
        or manifest["idf_sha256"]
        != file_sha256(evidence / "idf_weights.json")
        or manifest["carry_over_sha256"]
        != file_sha256(evidence / "carry_over_plan.jsonl")
    ):
        raise RuntimeError("B04 evidence mismatch")

    # 4. Merge previous relations
    if not merged.exists():
        run_step(
            context,
            "merge_b04_carry",
            "incremental.merge_b04_carry",
            carry_args,
        )
    else:
        print("REUSE | B04 carry-over")

    # 5. Validate provenance
    provenance = merged / "carry_provenance.json"

    if not provenance.exists():
        run_step(
            context,
            "verify_b04_carry",
            "incremental.verify_b04_carry",
            [
                "--snapshot", snapshot,
                "--candidate-dir", merged.name,
            ],
        )

    record = json.loads(provenance.read_text())

    if (
        record["candidate_sha256"]
        != file_sha256(merged / "candidates.jsonl")
        or record["score_sha256"]
        != file_sha256(
            merged / "cross_encoder_v1/scored_candidates.jsonl"
        )
    ):
        raise RuntimeError("B04 carry-over mismatch")

    return merged



def b04_ranking_stage(context, candidate_dir, b03_policy):
    import os
    from psycopg.conninfo import make_conninfo
    from .incremental.sync_extraction import connect_local

    base = Path(candidate_dir)
    snapshot = base.parent.name

    # Risk Screening must use the local database.
    with connect_local() as conn:
        dsn = make_conninfo(
            conn.info.dsn,
            password=conn.info.password,
        )

    env = dict(os.environ)
    env.update({
        "B04_CANDIDATE_DIR": base.name,
        "ENRICHMENT_DB_DSN": dsn,
        "DATABASE_URL": dsn,
    })

    candidate_hash = file_sha256(base / "candidates.jsonl")
    score_hash = file_sha256(
        base / "cross_encoder_v1/scored_candidates.jsonl"
    )

    risk1 = base / "risk_screening_v1"
    risk2 = base / "risk_screening_v2"

    # 1. Risk screening
    if not risk1.exists():
        run_command(
            context,
            "b04_risk_screening_v1",
            [
                sys.executable,
                "-m",
                "build_relations.enrichment_v2.topic_relations."
                "11b_screen_service_candidates",
                "--snapshot-id", snapshot,
            ],
            env=env,
        )
    else:
        print("REUSE | B04 risk screening v1")

    r1 = json.loads(
        (risk1 / "summary.json").read_text()
    )

    if (
        r1["risk_screening_completed"] is not True
        or r1["snapshot_id"] != snapshot
        or r1["source_candidate_sha256"] != candidate_hash
    ):
        raise RuntimeError("B04 risk v1 mismatch")

    # 2. Visibility screening
    if not risk2.exists():
        run_command(
            context,
            "b04_risk_screening_v2",
            [
                sys.executable,
                "-m",
                f"{PACKAGE}.incremental.screen_b04_visibility",
                "--snapshot", snapshot,
            ],
            env=env,
        )
    else:
        print("REUSE | B04 risk screening v2")

    r2 = json.loads(
        (risk2 / "summary.json").read_text()
    )

    if (
        r2["risk_screening_completed"] is not True
        or r2["snapshot_id"] != snapshot
        or r2["source_candidate_sha256"] != candidate_hash
        or r2["source_score_sha256"] != score_hash
        or r2["parent_summary_sha256"]
        != file_sha256(risk1 / "summary.json")
    ):
        raise RuntimeError("B04 risk v2 mismatch")

    for name, digest in r2["output_sha256"].items():
        if file_sha256(risk2 / name) != digest:
            raise RuntimeError(f"Risk output mismatch: {name}")

    # 3. Final evidence ranking
    ranking = base / "evidence_ranking_v1"

    if not ranking.exists():
        run_step(
            context,
            "run_b04_ranking",
            "incremental.run_b04_ranking",
            [
                "--snapshot", snapshot,
                "--candidate-dir", base.name,
            ],
        )
    else:
        print("REUSE | B04 evidence ranking")

    serving = ranking / "serving_policy_v1"

    manifest = json.loads(
        (serving / "manifest.json").read_text()
    )

    if (
        manifest["snapshot_id"] != snapshot
        or manifest["candidate_dir"] != base.name
        or manifest["b03_policy"] != b03_policy
        or manifest["output_sha256"]["serving"]
        != file_sha256(serving / "serving_candidates.jsonl")
    ):
        raise RuntimeError("B04 serving manifest mismatch")

    return base


def b04_active_snapshot():
    import re
    from .incremental.sync_extraction import connect_local

    with connect_local() as conn:
        conn.execute("SET TRANSACTION READ ONLY")

        definition = conn.execute("""
            SELECT pg_get_viewdef(
                'serving_integration_v1.topic_relation_candidate'
                ::regclass, true
            )
        """).fetchone()[0]

    tables = set(re.findall(
        r"b04_serving_snapshot_r(\d{8}t\d+z)",
        definition,
    ))

    manifests = set(re.findall(
        r"b04_serving_manifest_r(\d{8}t\d+z)",
        definition,
    ))

    if len(tables) != 1 or tables != manifests:
        raise RuntimeError("B04 active snapshot mismatch")

    return next(iter(tables)).upper()


def load_b04_stage(context, candidate_dir, *, commit=False):
    from .incremental.parent_context import active_parent

    base = Path(candidate_dir)
    snapshot = base.parent.name
    active = b04_active_snapshot()

    if active == snapshot:
        resolved = active_parent()

        if (
            resolved["parent_snapshot"] != snapshot
            or resolved["parent_candidate_dir"] != base.name
        ):
            raise RuntimeError("B04 activation mismatch")

        print("REUSE | B04 active snapshot", snapshot)
        return snapshot

    if active != context["parent_snapshot"]:
        raise RuntimeError("Unexpected B04 parent")

    args = [
        "--snapshot", snapshot,
        "--candidate-dir", base.name,
    ]

    run_step(
        context,
        "load_b04_dry_run",
        "incremental.load_b04",
        args,
    )

    if not commit:
        return None

    run_step(
        context,
        "load_b04",
        "incremental.load_b04",
        args + ["--apply"],
    )

    resolved = active_parent()

    if (
        resolved["parent_snapshot"] != snapshot
        or resolved["parent_candidate_dir"] != base.name
    ):
        raise RuntimeError("B04 activation failed")

    return snapshot


def b04_stage(context, snapshot_path, b03_policy, *, commit=False):
    candidates = b04_candidates_stage(
        context, snapshot_path, b03_policy
    )

    ranked = b04_ranking_stage(
        context, candidates, b03_policy
    )

    return load_b04_stage(
        context, ranked, commit=commit
    )



def local_environment():
    import os
    from psycopg.conninfo import make_conninfo
    from .incremental.sync_extraction import connect_local

    with connect_local() as conn:
        dsn = make_conninfo(
            conn.info.dsn,
            password=conn.info.password,
        )

    env = dict(os.environ)

    env.update({
        "DATABASE_URL": dsn,
        "ENRICHMENT_DB_DSN": dsn,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [
                str(ROOT),
                env.get("PYTHONPATH"),
            ])
        ),
    })

    return env


def era_stage(context, *, commit=False):
    base = ROOT / "build_relations/era_enrichment"

    command = [
        sys.executable,
        str(base / "production/03_era_worker.py"),
    ]

    if commit:
        command.append("--apply")

    run_command(
        context,
        "era_worker",
        command,
        env=local_environment(),
    )

    if not commit:
        return

    script = base / "incremental/04_load_serving_era.sql"

    for apply in ("off", "on"):
        run_local_sql(
            context,
            "era_serving" if apply == "on"
            else "era_serving_dry_run",
            script=script,
            variables={"apply": apply},
        )


def graph_stage(context):
    return run_local_sql(
        context,
        "refresh_graph",
        statement=(
            "BEGIN ISOLATION LEVEL REPEATABLE READ; "
            "SET LOCAL max_parallel_workers_per_gather = 0; "
            "SET LOCAL max_parallel_maintenance_workers = 0; "
            "SELECT graph_store_v1.refresh_graph(); "
            "COMMIT;"
        ),
    )



def ranking_reference(context):
    import os
    from .incremental.sync_extraction import connect_local

    record = Path(context["run_dir"]) / "ranking_inputs.json"
    saved = json.loads(record.read_text()) if record.exists() else None

    concept = ROOT / Path(
        saved["concept_path"] if saved else os.getenv(
            "CONCEPT_EMBEDDING_PATH",
            "data/enrichment/enrichment_v2/embeddings/"
            "bge_m3_dense_1024_len128_v1/bge_embeddings.npz"
        )
    )

    policy = (
        ROOT / "build_relations/serving/refactor/"
        "contextual_ranking_policy_v1.json"
    )

    config = json.loads(policy.read_text())
    concept_hash = file_sha256(concept)

    if config["version"] != "contextual-ranking-v1":
        raise RuntimeError("Invalid ranking policy")

    if concept_hash != config["input_sha256"]["concept"]:
        raise RuntimeError("Concept embedding mismatch")

    parent = json.loads(
        (ROOT / context["parent_embedding_dir"]
         / "metadata.json").read_text()
    )

    with connect_local() as conn:
        conn.execute("SET TRANSACTION READ ONLY")

        releases = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

    if len(releases) != 1:
        raise RuntimeError("Invalid dictionary release")

    release = str(releases[0][0])

    if str(parent["dictionary_release_id"]) != release:
        raise RuntimeError("Dictionary changed: refresh concept artifact")

    reference = {
        "concept_path": str(concept.resolve()),
        "concept_sha256": concept_hash,
        "policy_path": str(policy.resolve()),
        "policy_sha256": file_sha256(policy),
        "dictionary_release_id": release,
    }

    if saved is not None:
        if saved != reference:
            raise RuntimeError("Ranking reference changed")
    else:
        with record.open("x") as f:
            json.dump(reference, f, indent=2)

    return reference


def ranking_environment():
    import os
    from psycopg.conninfo import conninfo_to_dict
    from service.personalization.db import database_url
    from .incremental.sync_extraction import connect_local

    dsn = database_url(role="read")
    params = conninfo_to_dict(dsn)

    def host(value):
        if value in ("localhost", "127.0.0.1", "::1"):
            return "loopback"
        return value

    with connect_local() as conn:
        expected = (
            host(conn.info.host),
            str(conn.info.port),
            conn.info.dbname,
        )

    actual = (
        host(params.get("host")),
        params.get("port", "5432"),
        params.get("dbname"),
    )

    if actual != expected:
        raise RuntimeError("Ranking DSN is not the local database")

    if params.get("user") != "service_read_login":
        raise RuntimeError("Ranking requires service read role")

    env = dict(os.environ)
    env["SERVICE_READ_DSN"] = dsn
    env["INTEGRATED_DATABASE_NAME"] = expected[2]

    return env


def ranking_stage(context, embedding_dir, *, commit=False):
    reference = ranking_reference(context)

    embedding_dir = Path(embedding_dir)
    topic = embedding_dir / "topic_embeddings.npz"

    metadata = json.loads(
        (embedding_dir / "metadata.json").read_text()
    )

    if (
        metadata["parent_snapshot_id"] != context["parent_snapshot"]
        or str(metadata["dictionary_release_id"])
        != reference["dictionary_release_id"]
    ):
        raise RuntimeError("Ranking embedding context mismatch")

    topic_hash = file_sha256(topic)

    if topic_hash != metadata["vector_sha256"]:
        raise RuntimeError("Topic embedding mismatch")

    if b04_active_snapshot() != metadata["snapshot_id"]:
        raise RuntimeError("Ranking requires active B04 snapshot")

    output = Path(context["ranking_dir"])

    if not output.exists():
        run_command(
            context,
            "build_contextual_ranking",
            [
                sys.executable,
                "-m",
                "build_relations.serving.refactor.build_contextual_ranking",
                reference["concept_path"],
                str(topic),
                reference["policy_path"],
                str(output),
            ],
            env=ranking_environment(),
        )
    else:
        print("REUSE | contextual ranking")

    policy = json.loads(
        (output / "policy.json").read_text()
    )

    expected = {
        "concept": reference["concept_sha256"],
        "topic": topic_hash,
    }

    if policy["input_sha256"] != expected:
        raise RuntimeError("Ranking input mismatch")

    for name in ("relevance.tsv", "duplicates.tsv"):
        if file_sha256(output / name) != policy["artifact_sha256"][name]:
            raise RuntimeError(f"Ranking artifact mismatch: {name}")

    run_step(
        context,
        "load_ranking_dry_run",
        "incremental.load_ranking",
        [output],
    )

    if commit:
        run_step(
            context,
            "load_ranking",
            "incremental.load_ranking",
            [output, "--apply"],
        )

    return output



from contextlib import contextmanager


@contextmanager
def pipeline_lock():
    import fcntl

    lock_path = (
        ROOT
        / "data/enrichment/enrichment_v2/embeddings"
        / ".pipeline.lock"
    )

    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a") as f:
        try:
            fcntl.flock(
                f.fileno(),
                fcntl.LOCK_EX | fcntl.LOCK_NB,
            )
        except BlockingIOError as exc:
            raise RuntimeError(
                "Another incremental pipeline is running"
            ) from exc

        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)



def validate_pipeline_result(
    context, snapshot, b03_policy, ranking_dir
):
    from .incremental.parent_context import active_parent
    from .incremental.sync_extraction import connect_local

    resolved = active_parent()

    if (
        resolved["parent_snapshot"] != snapshot
        or resolved["parent_b03_policy"] != b03_policy
    ):
        raise RuntimeError("Final active parent mismatch")

    ranking = json.loads(
        (Path(ranking_dir) / "policy.json").read_text()
    )

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL "
            "REPEATABLE READ READ ONLY"
        )
        conn.execute("SET LOCAL jit=off")
        conn.execute("SET LOCAL statement_timeout='180s'")

        nodes = conn.execute("""
            SELECT count(*) FROM graph_store_v1.node
        """).fetchone()[0]

        edges = conn.execute("""
            SELECT count(*) FROM graph_store_v1.edge
        """).fetchone()[0]

        invalid_edges = conn.execute("""
            SELECT count(*)
            FROM graph_store_v1.edge e
            LEFT JOIN graph_store_v1.node s
              ON s.node_key = e.source_key
            LEFT JOIN graph_store_v1.node t
              ON t.node_key = e.target_key
            WHERE s.node_key IS NULL
               OR t.node_key IS NULL
        """).fetchone()[0]

        if nodes <= 0 or edges <= 0 or invalid_edges:
            raise RuntimeError("Graph integrity failure")

        result = {
            "snapshot": snapshot,
            "b03_policy": b03_policy,
            "nodes": nodes,
            "edges": edges,
            "invalid_edges": invalid_edges,
        }

        specs = (
            (
                "contextual_relevance_v1",
                "content_key",
                "concept_key",
                "relevance_count",
            ),
            (
                "contextual_overlap_v1",
                "left_key",
                "right_key",
                "duplicate_pair_count",
            ),
        )

        for table, left, right, count_key in specs:
            count, invalid = conn.execute(f"""
                SELECT count(*),
                       count(*) FILTER (
                           WHERE a.node_key IS NULL
                              OR b.node_key IS NULL
                       )
                FROM serving_integration_v1.{table} r
                LEFT JOIN graph_store_v1.node a
                  ON a.node_key = r.{left}
                LEFT JOIN graph_store_v1.node b
                  ON b.node_key = r.{right}
            """).fetchone()

            if count != ranking[count_key] or invalid:
                raise RuntimeError(
                    f"Final ranking mismatch: {table}"
                )

            result[count_key] = count
            result[f"{table}_invalid"] = invalid

    result["status"] = "SUCCESS"

    print(json.dumps(result, indent=2))
    print("FINAL PIPELINE VALIDATION: PASS")

    return result



def run_pipeline(context, *, through="validate"):
    from .incremental.sync_extraction import (
        connect_local,
        read_releases,
    )

    with pipeline_lock():
        manifest = verify_extraction(context)

        result_file = (
            Path(context["run_dir"]) / "result.json"
        )

        # 1. Completed run: validation only.
        if result_file.exists():
            previous = json.loads(result_file.read_text())

            if (
                previous["run_id"] != context["run_id"]
                or previous["status"] != "SUCCESS"
            ):
                raise RuntimeError("Invalid completed run record")

            validate_pipeline_result(
                context,
                previous["snapshot"],
                previous["b03_policy"],
                context["ranking_dir"],
            )

            print("REUSE | completed pipeline")
            return previous

        # 2. Check active state before any DB changes.
        root = Path(context["embedding_input_root"])
        existing = list(root.rglob("manifest.json"))

        if len(existing) > 1:
            raise RuntimeError("Ambiguous embedding snapshot")

        snapshot = (
            json.loads(existing[0].read_text())["run_id"]
            if existing else None
        )

        active_b04 = b04_active_snapshot()

        if active_b04 not in (
            context["parent_snapshot"], snapshot
        ):
            raise RuntimeError("Unexpected active B04 snapshot")

        state = b03_state(
            context,
            snapshot or context["parent_snapshot"],
        )

        allowed = {context["parent_b03_policy"]}

        if snapshot and state["registered"] is not None:
            allowed.add(state["registered"])

        if state["active"] not in allowed:
            raise RuntimeError("Unexpected active B03 policy")

        # 3. No-change detection.
        if manifest["no_changes"]:
            baseline_path = (
                Path(context["extraction_dir"])
                / "local_releases.jsonl"
            )

            baseline = {
                r["release_id"]: r
                for r in map(
                    json.loads,
                    baseline_path.read_text().splitlines(),
                )
            }

            with connect_local() as conn:
                conn.execute(
                    "SET TRANSACTION ISOLATION LEVEL "
                    "REPEATABLE READ READ ONLY"
                )
                conn.execute("SET LOCAL TIME ZONE 'UTC'")
                current = read_releases(conn)

            if current != baseline:
                raise RuntimeError(
                    "No-change baseline is no longer current"
                )

            print("SKIP | pipeline | no extraction changes")
            return None

        # 4. Preflight ranking dependencies.
        ranking_reference(context)
        ranking_environment()

        print("RUN ID:", context["run_id"])
        print("PARENT:", context["parent_snapshot"])
        print("NEW RELEASES:", manifest["new_release_count"])

        # 5. Extraction sync.
        sync_stage(context, commit=True)

        if through == "sync":
            print("STOP | sync")
            return

        # 6. Content policy and frozen input snapshot.
        if not existing:
            refresh_policy_stage(context)
        else:
            print("REUSE | frozen content policy context")

        snapshot_path = snapshot_stage(context)

        snapshot = json.loads(
            (snapshot_path / "manifest.json").read_text()
        )["run_id"]

        # 7. Topic embedding.
        embedding_dir = embedding_stage(
            context, snapshot_path
        )

        if through == "embedding":
            print("STOP | embedding")
            return

        # 8. B03.
        b03_policy = b03_stage(
            context, snapshot_path, commit=True
        )

        if through == "b03":
            print("STOP | B03", b03_policy)
            return

        # 9. B04.
        if b04_active_snapshot() == snapshot:
            from .incremental.parent_context import active_parent

            resolved = active_parent()

            if (
                resolved["parent_snapshot"] != snapshot
                or resolved["parent_b03_policy"] != b03_policy
            ):
                raise RuntimeError("B04 reuse mismatch")

            print("REUSE | active B04", snapshot)
        else:
            b04_stage(
                context,
                snapshot_path,
                b03_policy,
                commit=True,
            )

        if through == "b04":
            print("STOP | B04", snapshot)
            return

        # 10. Era enrichment.
        era_stage(context, commit=True)

        if through == "era":
            print("STOP | era")
            return

        # 11. Graph refresh.
        graph_stage(context)

        if through == "graph":
            print("STOP | graph")
            return

        # 12. Contextual ranking.
        #
        # If a previous incomplete run produced rankings,
        # preserve them and rebuild against the refreshed graph.
        ranking_dir = Path(context["ranking_dir"])

        if ranking_dir.exists():
            stamp = datetime.now(timezone.utc).strftime(
                "%Y%m%dT%H%M%S%fZ"
            )

            previous_dir = ranking_dir.with_name(
                ranking_dir.name + ".previous-" + stamp
            )

            ranking_dir.rename(previous_dir)

            print(
                "PRESERVE | previous ranking",
                previous_dir,
            )

        ranking_dir = ranking_stage(
            context, embedding_dir, commit=True
        )

        if through == "ranking":
            print("STOP | ranking")
            return

        # 13. Final read-only integrity validation.
        result = validate_pipeline_result(
            context,
            snapshot,
            b03_policy,
            ranking_dir,
        )

        result.update({
            "run_id": context["run_id"],
            "parent_snapshot": context["parent_snapshot"],
            "completed_at": datetime.now(
                timezone.utc
            ).isoformat(),
        })

        # 14. Atomic completion record.
        temporary = result_file.with_suffix(".json.tmp")

        temporary.write_text(
            json.dumps(result, indent=2) + chr(10)
        )

        temporary.replace(result_file)

        print("PIPELINE COMPLETE")
        print("RESULT:", result_file)

        return result


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--run-dir", required=True, type=Path
    )

    parser.add_argument(
        "--step",
        required=True,
        choices=["check", "sync", "run"],
    )

    parser.add_argument(
        "--through",
        choices=[
            "sync",
            "embedding",
            "b03",
            "b04",
            "era",
            "graph",
            "ranking",
            "validate",
        ],
        default="validate",
    )

    parser.add_argument(
        "--commit",
        action="store_true",
        help="Allow actual local database changes",
    )

    args = parser.parse_args()

    if args.step == "run" and not args.commit:
        parser.error("Full pipeline requires --commit")

    if args.step != "run" and args.commit:
        parser.error("--commit requires --step run")

    context = load_context(args.run_dir)

    if args.step == "check":
        manifest = verify_extraction(context)

        print("Run ID:", context["run_id"])
        print("Parent:", context["parent_snapshot"])
        print("New releases:", manifest["new_release_count"])
        print(
            "Changed releases:",
            manifest["changed_existing_releases"],
        )
        print("PASS | extraction integrity")

    elif args.step == "sync":
        with pipeline_lock():
            sync_stage(context, commit=False)

    elif args.step == "run":
        run_pipeline(context, through=args.through)


if __name__ == "__main__":
    main()
