"""Generate snapshot DDL and serving view switch fragments."""

import argparse
import json
import os
import re
import tempfile

from collections import Counter
from pathlib import Path

from .baseline import file_sha256
from .build_dml import ident, qi, literal, check
from .prepare import (
    require,
    dynamic_keys,
    VIEW_NAMES,
    parse_active_state,
)


def owned_constraints(schema, name, kind=None):
    return [
        c for c in schema[name]["constraints"]
        if c[2] == name
        and (kind is None or c[1] == kind)
    ]


def index_shapes(table):
    result = []

    for definition, unique, valid, ready in table["indexes"]:
        require(valid and ready, "Invalid template index")

        match = re.search(
            r"\sUSING\s.+$",
            definition
        )

        require(match, "Unsupported index definition")

        result.append((unique, match.group(0)))

    return Counter(result)


def validate_template(schema, parent, target):
    a = schema[parent]
    b = schema[target]

    require(
        a["columns"] == b["columns"],
        f"Template column mismatch: {target}"
    )

    require(
        not a["triggers"] and not b["triggers"],
        f"Unexpected snapshot trigger: {target}"
    )

    require(
        not any(
            c["sequence"] or c["identity"]
            for c in b["columns"]
        ),
        f"Snapshot sequence needs explicit handling: {target}"
    )

    for name in (parent, target):
        require(
            all(
                c[5]
                for c in owned_constraints(schema, name)
            ),
            f"Unvalidated snapshot constraint: {name}"
        )

    parent_constraints = Counter(
        (c[1], c[4])
        for c in owned_constraints(schema, parent)
    )

    target_constraints = Counter(
        (c[1], c[4])
        for c in owned_constraints(schema, target)
    )

    require(
        parent_constraints == target_constraints,
        f"Template constraint mismatch: {target}"
    )

    require(
        index_shapes(a) == index_shapes(b),
        f"Template index mismatch: {target}"
    )


def build(run):
    directory = run / "deployment"
    manifest_path = directory / "delta_v1/manifest.json"

    manifest = json.loads(manifest_path.read_text())
    contract = json.loads(
        (directory / "schema_v1.json").read_text()
    )

    require(
        manifest["status"] == "LOCAL_DELTA_PASS",
        "Invalid delta status"
    )

    require(
        contract["run_id"] == manifest["run_id"],
        "Run ID mismatch"
    )

    require(
        contract["delta_manifest_sha256"]
        == file_sha256(manifest_path),
        "Manifest checksum mismatch"
    )

    parents = dynamic_keys(
        manifest["parent_snapshot"],
        manifest["parent_b03_policy"]
    )

    targets = dynamic_keys(
        manifest["target_snapshot"],
        manifest["target_b03_policy"]
    )

    require(
        parents == contract["parent_keys"]
        and targets == contract["target_keys"],
        "Snapshot contract mismatch"
    )

    require(
        not set(parents) & set(targets),
        "Parent and target overlap"
    )

    schema = contract["tables"]

    create_path = directory / "snapshot_ddl_v1.sql"
    switch_path = directory / "view_switch_v1.sql"
    output_path = directory / "ddl_manifest_v1.json"

    for path in (create_path, switch_path, output_path):
        require(
            not path.exists(),
            f"Output already exists: {path}"
        )

    with tempfile.TemporaryDirectory(
        prefix=".ddl-",
        dir=directory
    ) as tmp:

        tmp = Path(tmp)
        create_tmp = tmp / create_path.name
        switch_tmp = tmp / switch_path.name
        output_tmp = tmp / output_path.name

        guard = (
            "current_setting("
            "'af05.deployment_run_id', true"
            ") = " + literal(manifest["run_id"])
        )

        with create_tmp.open("w") as out:
            out.write(
                "-- AF05 snapshot creation fragment\n"
                "\\set ON_ERROR_STOP on\n"
            )

            check(
                out, guard,
                "Deployment transaction guard missing"
            )

            for parent, target in zip(
                parents, targets, strict=True
            ):
                require(
                    parents[parent] == targets[target],
                    "Snapshot key mismatch"
                )

                validate_template(
                    schema, parent, target
                )

                meta = manifest["tables"][target]

                require(
                    meta["before"] == 0
                    and meta["update"] == 0
                    and meta["delete"] == 0
                    and meta["insert"] == meta["after"],
                    f"Non-insert snapshot delta: {target}"
                )

                check(
                    out,
                    f"to_regclass({literal(target)}) IS NULL",
                    f"Target already exists: {target}"
                )

                out.write(f"""
CREATE TABLE {ident(target)}
    (LIKE {ident(parent)} INCLUDING ALL);

REVOKE ALL ON {ident(target)} FROM PUBLIC;
""")

                for c in owned_constraints(
                    schema, target, "f"
                ):
                    out.write(
                        f"ALTER TABLE {ident(target)} "
                        f"ADD CONSTRAINT {qi(c[0])} "
                        f"{c[4]};\n"
                    )

                print(
                    "SNAPSHOT DDL PASS",
                    parent, "->", target
                )

        views = contract["views"]

        require(
            set(views) == set(VIEW_NAMES),
            "Unexpected view coverage"
        )

        active = parse_active_state(
            views,
            [
                manifest["local_active"][
                    "dictionary_release_id"
                ]
            ]
        )

        require(
            active["snapshot"]
                == manifest["target_snapshot"]
            and active["b03_policy"]
                == manifest["target_b03_policy"],
            "Target view state mismatch"
        )

        with switch_tmp.open("w") as out:
            out.write(
                "-- AF05 serving view switch fragment\n"
                "\\set ON_ERROR_STOP on\n"
            )

            check(
                out, guard,
                "Deployment transaction guard missing"
            )

            for name in targets:
                check(
                    out,
                    f"to_regclass({literal(name)}) "
                    "IS NOT NULL",
                    f"Missing target snapshot: {name}"
                )

                check(
                    out,
                    f"(SELECT count(*) FROM {ident(name)})"
                    f" = {manifest['tables'][name]['after']}",
                    f"Snapshot count mismatch: {name}"
                )

            for name in VIEW_NAMES:
                definition = views[name].strip()

                require(
                    re.match(
                        r"^(SELECT|WITH)\b",
                        definition,
                        re.I
                    ),
                    f"Invalid view definition: {name}"
                )

                out.write(
                    f"\nCREATE OR REPLACE VIEW "
                    f"{ident(name)} AS\n"
                    f"{definition.rstrip(';')};\n"
                )

                print("VIEW SQL PASS", name)

        result = {
            "contract_version": "deployment-ddl-v1",
            "status": "DDL_GENERATED",
            "run_id": manifest["run_id"],
            "delta_manifest_sha256": file_sha256(
                manifest_path
            ),
            "schema_sha256": file_sha256(
                directory / "schema_v1.json"
            ),
            "snapshot_ddl_sha256": file_sha256(create_tmp),
            "view_switch_sha256": file_sha256(switch_tmp),
            "snapshot_tables": list(targets),
            "views": list(VIEW_NAMES),
            "deployment_authorized": False,
        }

        output_tmp.write_text(
            json.dumps(result, indent=2) + "\n"
        )

        os.link(create_tmp, create_path)
        os.link(switch_tmp, switch_path)
        os.link(output_tmp, output_path)

    print("\n=== DDL GENERATION RESULT ===")
    print("SNAPSHOTS:", len(targets))
    print("VIEWS:", len(views))
    print("STATUS: DDL_GENERATED")
    print("DEPLOYMENT_AUTHORIZED: FALSE")
    print("DATABASE_CHANGES: NONE")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", required=True)
    args = parser.parse_args()

    build(Path(args.run_dir).resolve())


if __name__ == "__main__":
    main()
