from pathlib import Path
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone

import csv
import hashlib
import json
import subprocess
import tempfile


OUT = Path("data/export/neo4j/graph_v1")

EXPECTED_NODES = {
    "CONTENT": 85395,
    "CONCEPT": 24472,
    "TOPIC": 9902,
    "ENTITY": 16693,
    "ERA": 232,
}

EXPECTED_EDGES = {
    "CONTENT_CONCEPT": 302933,
    "CONCEPT_RELATION": 32704,
    "CONTENT_TOPIC": 9902,
    "TOPIC_RELATION": 24759,
    "TOPIC_CONCEPT": 4350,
    "CONTENT_ENTITY": 57450,
    "CONTENT_ERA": 4399,
    "ERA_RELATION": 20,
}

NODE_LABELS = {
    "CONTENT": "Content",
    "CONCEPT": "Concept",
    "TOPIC": "Topic",
    "ENTITY": "Entity",
    "ERA": "Era",
}

CONTENT_LABELS = {
    "movie": "Movie",
    "tv": "Tv",
    "book": "Book",
}

NODE_EXTRA = [
    ("wikidata_qid", "string"),
    ("canonical_entity_id", "string"),
    ("era_code", "string"),
    ("start_year", "long"),
    ("end_year_exclusive", "long"),
    ("effective_start_year", "long"),
    ("effective_end_year_exclusive", "long"),
    ("year_range_filterable", "boolean"),
    ("approximate_range_filterable", "boolean"),
    ("temporal_conflict_eligible", "boolean"),
    ("identity_statuses", "string[]"),
    ("identity_risks", "string[]"),
]

FLAGS = [
    "graph_export_eligible",
    "general_semantic_eligible",
    "explicit_exploration_eligible",
    "traversal_eligible",
    "next_hop_eligible",
    "filter_eligible",
    "rag_eligible",
    "semantic_expansion_eligible",
    "temporal_traversal_eligible",
    "topic_candidate_eligible",
]

EDGE_EXTRA = [
    ("service_activated", "boolean"),
    ("era_association_filter_eligible", "boolean"),
    ("setting_filter_eligible", "boolean"),
    ("tier", "string"),
    ("setting_status", "string"),
    ("decision_source", "string"),
    ("era_review_id", "string"),
]

NODE_HEADER = [
    "node_key:ID",
    "display_label:string",
    "node_type:string",
    "node_subtype:string",
    "native_id:string",
    ":LABEL",
] + [
    f"{key}:{kind}" for key, kind in NODE_EXTRA
]

EDGE_FIELDS = [
    "edge_key",
    "canonical_pair_key",
    "edge_group",
    "relation_type",
    "direction_mode",
    "usage_scope",
    "candidate_tier",
    "policy_version",
    "review_id",
    "review_decision",
    "review_policy_version",
]

EDGE_HEADER = [
    ":START_ID",
    ":END_ID",
    ":TYPE",
] + [
    f"{key}:string" for key in EDGE_FIELDS
] + [
    "score:double",
    "evidence_count:long",
] + [
    f"{key}:boolean" for key in FLAGS
] + [
    f"{key}:{kind}" for key, kind in EDGE_EXTRA
]


# 동일 SQL 문 안에서 전체 export 스냅샷 생성.
# 원본 properties는 통째로 내보내지 않고
# 서비스에 필요한 속성만 선택한다.

SQL = """
WITH export_edges AS MATERIALIZED (

    SELECT *
    FROM serving_v2.edge
    WHERE graph_export_eligible

),

export_keys AS MATERIALIZED (

    SELECT node_key
    FROM serving_v2.node
    WHERE node_type = 'CONTENT'

    UNION

    SELECT source_key
    FROM export_edges

    UNION

    SELECT target_key
    FROM export_edges

)

SELECT jsonb_build_object(
    'kind', 'node',

    'row', to_jsonb(n) - 'properties',

    'properties', jsonb_build_object(
        'wikidata_qid',
            n.properties->'wikidata_qid',
        'canonical_entity_id',
            n.properties->'canonical_entity_id',
        'era_code',
            n.properties->'era_code',
        'start_year',
            n.properties->'start_year',
        'end_year_exclusive',
            n.properties->'end_year_exclusive',
        'effective_start_year',
            n.properties->'effective_start_year',
        'effective_end_year_exclusive',
            n.properties->'effective_end_year_exclusive',
        'year_range_filterable',
            n.properties->'year_range_filterable',
        'approximate_range_filterable',
            n.properties->'approximate_range_filterable',
        'temporal_conflict_eligible',
            n.properties->'temporal_conflict_eligible',
        'identity_statuses',
            n.properties->'identity_statuses',
        'identity_risks',
            n.properties->'identity_risks'
    )

)::text

FROM serving_v2.node n

JOIN export_keys k USING (node_key)

UNION ALL

SELECT jsonb_build_object(
    'kind', 'edge',

    'row', to_jsonb(e) - 'properties',

    'properties', jsonb_build_object(
        'service_activated',
            e.properties->'service_activated',

        'era_association_filter_eligible',
            CASE WHEN e.edge_group = 'CONTENT_ERA'
            THEN e.properties
                ->'era_association_filter_eligible'
            END,

        'setting_filter_eligible',
            CASE WHEN e.edge_group = 'CONTENT_ERA'
            THEN e.properties
                ->'setting_filter_eligible'
            END,

        'tier',
            CASE WHEN e.edge_group = 'CONTENT_ERA'
            THEN e.properties->'tier'
            END,

        'setting_status',
            CASE WHEN e.edge_group = 'CONTENT_ERA'
            THEN e.properties->'setting_status'
            END,

        'decision_source',
            CASE WHEN e.edge_group = 'CONTENT_ERA'
            THEN e.properties->'decision_source'
            END,

        'era_review_id',
            CASE WHEN e.edge_group = 'CONTENT_ERA'
            THEN e.properties->'review_id'
            END
    )

)::text

FROM export_edges e;
"""


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def encode(value):
    if value is None:
        return ""

    if isinstance(value, bool):
        return "true" if value else "false"

    if isinstance(value, list):
        require(
            all(";" not in str(v) for v in value),
            "배열 구분자 충돌",
        )
        return ";".join(str(v) for v in value)

    return value


def sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def export(stage):

    node_counts = Counter()
    edge_counts = Counter()

    node_keys = set()
    edge_keys = set()
    endpoint_keys = set()

    era_settings = 0
    era_associations = 0

    command = [
        "docker", "exec",
        "content-exploration-pgdatabase-1",
        "psql", "-X", "-qAt",
        "-v", "ON_ERROR_STOP=1",
        "-U", "root",
        "-d", "content_exploration",
        "-c", SQL,
    ]

    with ExitStack() as stack:

        node_writers = {}
        edge_writers = {}

        for group in EXPECTED_NODES:

            f = stack.enter_context(
                (stage / f"nodes_{group.lower()}.csv")
                .open("w", encoding="utf-8", newline="")
            )

            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(NODE_HEADER)
            node_writers[group] = writer

        for group in EXPECTED_EDGES:

            f = stack.enter_context(
                (stage / f"rels_{group.lower()}.csv")
                .open("w", encoding="utf-8", newline="")
            )

            writer = csv.writer(f, lineterminator="\n")
            writer.writerow(EDGE_HEADER)
            edge_writers[group] = writer

        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )

        try:

            for line in proc.stdout:

                record = json.loads(line)
                row = record["row"]
                props = record["properties"]

                if record["kind"] == "node":

                    group = row["node_type"]
                    key = row["node_key"]

                    require(
                        group in EXPECTED_NODES,
                        f"예상하지 않은 노드 유형: {group}"
                    )

                    require(
                        key not in node_keys,
                        f"중복 노드: {key}"
                    )

                    labels = [
                        "GraphNode",
                        NODE_LABELS[group],
                    ]

                    if group == "CONTENT":
                        labels.append(
                            CONTENT_LABELS[row["node_subtype"]]
                        )

                    # CSV 내부 줄바꿈 방지
                    label = (
                        row["display_label"]
                        .replace("\r", " ")
                        .replace("\n", " ")
                    )

                    values = [
                        key,
                        label,
                        group,
                        row["node_subtype"],
                        row["native_id"],
                        ";".join(labels),
                    ]

                    values += [
                        props.get(name)
                        for name, _ in NODE_EXTRA
                    ]

                    node_writers[group].writerow(
                        [encode(v) for v in values]
                    )

                    node_keys.add(key)
                    node_counts[group] += 1

                elif record["kind"] == "edge":

                    group = row["edge_group"]
                    key = row["edge_key"]

                    require(
                        group in EXPECTED_EDGES,
                        f"예상하지 않은 엣지 유형: {group}"
                    )

                    require(
                        key not in edge_keys,
                        f"중복 엣지: {key}"
                    )

                    require(
                        row["graph_export_eligible"] is True,
                        f"비활성 엣지: {key}"
                    )

                    require(
                        row["source_key"] != row["target_key"],
                        f"Self-loop: {key}"
                    )

                    for flag in FLAGS:
                        require(
                            isinstance(row[flag], bool),
                            f"플래그 타입 오류: {key}/{flag}"
                        )

                    if group == "CONTENT_ERA":

                        require(
                            props["era_association_filter_eligible"]
                            is True,
                            f"역사 연관 정책 위반: {key}"
                        )

                        require(
                            isinstance(
                                props["setting_filter_eligible"],
                                bool
                            ),
                            f"역사 배경 속성 오류: {key}"
                        )

                        require(
                            props["tier"] not in {
                                "HOLD", "EXCLUDED"
                            },
                            f"보류·제외 역사 관계: {key}"
                        )

                        era_associations += 1

                        if props["setting_filter_eligible"]:
                            era_settings += 1

                    values = [
                        row["source_key"],
                        row["target_key"],
                        row["relation_type"],
                    ]

                    values += [
                        row[name] for name in EDGE_FIELDS
                    ]

                    values += [
                        row["score"],
                        row["evidence_count"],
                    ]

                    values += [
                        row[name] for name in FLAGS
                    ]

                    values += [
                        props.get(name)
                        for name, _ in EDGE_EXTRA
                    ]

                    edge_writers[group].writerow(
                        [encode(v) for v in values]
                    )

                    edge_keys.add(key)

                    endpoint_keys.update([
                        row["source_key"],
                        row["target_key"],
                    ])

                    edge_counts[group] += 1

                else:
                    raise RuntimeError("알 수 없는 레코드")

            require(
                proc.wait() == 0,
                "PostgreSQL export 실패"
            )

        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

            proc.stdout.close()

    # 파일을 모두 닫은 뒤 최종 검증

    require(
        dict(node_counts) == EXPECTED_NODES,
        f"노드 건수 불일치: {node_counts}"
    )

    require(
        dict(edge_counts) == EXPECTED_EDGES,
        f"엣지 건수 불일치: {edge_counts}"
    )

    missing = endpoint_keys - node_keys

    require(
        not missing,
        f"누락 엔드포인트: {len(missing)}"
    )

    require(
        era_associations == 4399,
        "역사 연관성 건수 불일치"
    )

    require(
        era_settings == 2303,
        "역사 배경 건수 불일치"
    )

    files = {}

    for path in sorted(stage.glob("*.csv")):

        files[path.name] = {
            "bytes": path.stat().st_size,
            "sha256": sha256(path),
        }

    manifest = {
        "version": "graph_v1",
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "status": "EXPORT_VALIDATED",

        "source": [
            "serving_v2.node",
            "serving_v2.edge",
        ],

        "total_nodes": len(node_keys),
        "total_edges": len(edge_keys),

        "node_counts": dict(node_counts),
        "edge_counts": dict(edge_counts),

        "missing_endpoints": len(missing),

        "era_associations": era_associations,
        "era_settings": era_settings,

        "node_policy":
            "ALL_CONTENTS_AND_ACTIVE_EDGE_ENDPOINTS",

        "edge_policy":
            "FINAL_GRAPH_EXPORT_ELIGIBLE_ONLY",

        "policy_flags":
            "FINAL_VIEW_COLUMNS",

        "unverified_authors_exported": False,

        "raw_evidence_location": "PostgreSQL",

        "files": files,

        "db_changed": False,
    }

    (stage / "manifest.json").write_text(
        json.dumps(
            manifest,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    return manifest


def main():

    require(
        not OUT.exists(),
        f"기존 export 경로 존재: {OUT}"
    )

    OUT.parent.mkdir(parents=True, exist_ok=True)

    print("=== Neo4j CSV export 시작 ===", flush=True)

    with tempfile.TemporaryDirectory(
        dir=OUT.parent,
        prefix=".export_"
    ) as tmp:

        stage = Path(tmp) / "graph_v1"
        stage.mkdir()

        manifest = export(stage)

        # 검증이 끝난 파일만 최종 경로로 이동
        stage.rename(OUT)

    print(json.dumps(
        manifest,
        ensure_ascii=False,
        indent=2
    ))

    print("\n=== Neo4j CSV EXPORT PASS ===")
    print("노드:", manifest["total_nodes"])
    print("엣지:", manifest["total_edges"])
    print("저장 경로:", OUT)
    print("DB 변경 없음")


if __name__ == "__main__":
    main()
