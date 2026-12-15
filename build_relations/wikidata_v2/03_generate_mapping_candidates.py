
import os
import csv
import json
import hashlib
import runpy
import tempfile

from pathlib import Path
from collections import Counter, defaultdict

import numpy as np
import psycopg

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]

load_dotenv(ROOT / ".env")

INDEX = (
    ROOT
    / "data/wikidata_v2/processed/entity_index_v1"
)

SEARCH = (
    ROOT
    / "exploration_v3/experiments/keyword_relations"
    / "results/wikidata_full"
)

SNAPSHOT_ID = "20261126T112015675981Z"

NPZ = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "topic_embeddings.npz"
)

OUT = (
    ROOT
    / "data/wikidata_v2/processed/mapping_candidates_v1"
)

# 기존 인덱스 구축 코드의 정규화 함수 재사용
normalize_name = runpy.run_path(
    str(
        Path(__file__).with_name(
            "02_build_entity_index.py"
        )
    )
)["normalize_name"]


def sha256_file(path):
    h = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(
            lambda: f.read(1024 * 1024), b""
        ):
            h.update(chunk)

    return h.hexdigest()


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def read_csv(path):
    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:
        yield from csv.DictReader(f)


def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    allow_nan=False,
                ) + "\n"
            )


# ==================================================
# 1. Wikidata 인덱스 검증 및 로딩
# ==================================================

def load_index():

    summary = read_json(
        INDEX / "summary.json"
    )

    for name, expected in (
        summary["output_sha256"].items()
    ):
        if sha256_file(INDEX / name) != expected:
            raise RuntimeError(
                f"인덱스 해시 불일치: {name}"
            )

    profiles = {
        r["qid"]: r
        for r in read_jsonl(
            INDEX / "entity_profiles.jsonl"
        )
    }

    request_map = {
        r["requested_qid"]: r["canonical_qid"]
        for r in read_jsonl(
            INDEX / "qid_request_map.jsonl"
        )
    }

    name_index = {
        r["normalized_name"]: r["matches"]
        for r in read_jsonl(
            INDEX / "name_index.jsonl"
        )
    }

    if len(profiles) != summary["canonical_qid_count"]:
        raise RuntimeError("개체 수 불일치")

    if len(request_map) != summary["requested_qid_count"]:
        raise RuntimeError("요청 QID 수 불일치")

    if len(name_index) != summary["name_index_key_count"]:
        raise RuntimeError("명칭 인덱스 수 불일치")

    print("[PASS] Wikidata 인덱스 검증")

    return summary, profiles, request_map, name_index


# ==================================================
# 2. 기존 Wikidata 검색 근거 로딩
# ==================================================

def load_search(summary, request_map):

    path = SEARCH / "search_candidates.csv"

    expected_hash = next(
        value
        for key, value
        in summary["input_sha256"].items()
        if key.endswith("/search_candidates.csv")
    )

    if sha256_file(path) != expected_hash:
        raise RuntimeError(
            "검색 후보 CSV가 인덱스 구축 이후 변경됨"
        )

    search_hits = defaultdict(
        lambda: defaultdict(list)
    )

    for row in read_csv(path):

        qid = request_map.get(row["qid"])

        if qid is None:
            raise RuntimeError(
                f"검색 QID 누락: {row['qid']}"
            )

        search_hits[row["term"]][qid].append({
            "requested_qid": row["qid"],
            "search_rank": int(
                row["search_rank"] or 999
            ),
            "search_language": row["search_language"],
            "matched_text": row["matched_text"],
            "match_type": row["match_type"],
            "match_language": row["match_language"],
        })

    terms = []

    for row in read_csv(
        SEARCH / "search_status.csv"
    ):

        terms.append({
            "source_type": "TERM",
            "source_id": row["term_id"],
            "surface": row["term"],
            "language": row["language"],
            "content_df": int(
                row["content_df"] or 0
            ),
            "previous_search_status": row["status"],
        })

    print("[OK] 기존 검색 키워드:", len(terms))

    return terms, search_hits


# ==================================================
# 3. 기존 개념 사전 읽기
# ==================================================

def load_dictionary():

    dsn = os.environ["ENRICHMENT_DB_DSN"]

    concepts = []

    term_links = defaultdict(list)

    roles = defaultdict(set)

    with psycopg.connect(dsn) as conn:
        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION ISOLATION LEVEL
                REPEATABLE READ
            """)

            cur.execute(
                "SET TRANSACTION READ ONLY"
            )

            cur.execute("""
                SELECT
                    concept_id,
                    search_role
                FROM dictionary_v2.concept_role_v1
                ORDER BY concept_id, search_role
            """)

            for cid, role in cur.fetchall():
                roles[str(cid)].add(role)

            cur.execute("""
                SELECT
                    concept_id,
                    concept_label,
                    concept_type,
                    concept_status
                FROM dictionary_v2.concept
                ORDER BY concept_id
            """)

            for cid, label, ctype, status in cur.fetchall():

                concepts.append({
                    "source_type": "CONCEPT",
                    "source_id": str(cid),
                    "surface": label,
                    "concept_type": ctype,
                    "concept_status": status,
                    "search_roles": sorted(
                        roles[str(cid)]
                    ),
                })

            cur.execute("""
                SELECT
                    term_id,
                    concept_id,
                    mapping_method,
                    mapping_status
                FROM dictionary_v2.term_concept
                ORDER BY term_id, concept_id,
                         mapping_method, mapping_status
            """)

            for tid, cid, method, status in cur.fetchall():

                term_links[str(tid)].append({
                    "concept_id": str(cid),
                    "mapping_method": method,
                    "mapping_status": status,
                })

    print("[OK] 기존 개념:", len(concepts))

    return concepts, term_links


# ==================================================
# 4. 고정된 토픽 스냅샷에서 Anchor 읽기
# ==================================================

def load_anchors():

    expected_hash = (
        "2d27ccc19813958a884d67a12c870a435"
        "f15f887fba537272db9d2e53a28fe3b"
    )

    if sha256_file(NPZ) != expected_hash:
        raise RuntimeError(
            "기존 토픽 임베딩 스냅샷 해시 불일치"
        )

    with np.load(
        NPZ,
        allow_pickle=False,
    ) as data:

        names = data["anchors"].tolist()

        topic_ids = data[
            "anchor_topic_ids"
        ].tolist()

        valid_topic_ids = {
            int(tid)
            for tid in data["topic_ids"].tolist()
        }

    if len(names) != len(topic_ids):
        raise RuntimeError("Anchor 배열 길이 불일치")

    if not all(
        int(tid) in valid_topic_ids
        for tid in topic_ids
    ):
        raise RuntimeError("Anchor 소속 토픽 불일치")

    result = []

    seen = set()

    for tid, surface in zip(
        topic_ids, names
    ):

        tid = int(tid)

        if not isinstance(surface, str):
            raise RuntimeError("Anchor 자료형 불일치")

        normalized = normalize_name(surface)

        if not normalized:
            continue

        key = (tid, surface)

        if key in seen:
            continue

        seen.add(key)

        result.append({
            "source_type": "ANCHOR",
            "source_id": f"{tid}:{len(result)}",
            "topic_id": tid,
            "surface": surface,
        })

    print("[OK] Anchor 원본 행:", len(names))
    print("[OK] 고유 토픽-Anchor 쌍:", len(result))

    return result


# ==================================================
# 5. 매핑 후보 생성
# ==================================================

def match_source(
    source,
    name_index,
    profiles,
    search_hits,
):

    normalized = normalize_name(
        source["surface"]
    )

    hits = defaultdict(list)

    for match in name_index.get(
        normalized, []
    ):

        hits[match["qid"]].append({
            "method": (
                "LABEL_EXACT_NORMALIZED"
                if match["kind"] == "LABEL"
                else "ALIAS_EXACT_NORMALIZED"
            ),
            "language": match["language"],
            "matched_surface": match["surface"],
        })

    # 명칭·별칭으로 발견된 QID 수.
    # 검색 API 결과와 섞지 않고 별도 계산.
    exact_qids = set(hits)

    if source["source_type"] == "TERM":

        for qid, evidence in search_hits.get(
            source["surface"], {}
        ).items():

            hits[qid].append({
                "method": "WIKIDATA_SEARCH",
                "search_evidence": evidence,
            })

    candidates = []

    for qid, evidence in sorted(hits.items()):

        profile = profiles[qid]

        has_label = any(
            e["method"] == "LABEL_EXACT_NORMALIZED"
            for e in evidence
        )

        has_alias = any(
            e["method"] == "ALIAS_EXACT_NORMALIZED"
            for e in evidence
        )

        risk_flags = []

        if len(exact_qids) > 1:
            risk_flags.append(
                "AMBIGUOUS_EXACT_NAME"
            )

        if not profile["p31"]:
            risk_flags.append("P31_MISSING")

        if not profile["descriptions"]:
            risk_flags.append("DESCRIPTION_MISSING")

        if "Q4167410" in profile["p31"]:
            risk_flags.append(
                "DISAMBIGUATION_PAGE"
            )

        if (
            len(normalized.replace(" ", "")) <= 2
        ):
            risk_flags.append("SHORT_SURFACE")

        if not has_label and has_alias:
            risk_flags.append("ALIAS_ONLY")

        if qid not in exact_qids:
            risk_flags.append(
                "SEARCH_ONLY_NO_EXACT_NAME"
            )

        if profile["source_kind"] == "LEGACY":
            risk_flags.append("LEGACY_PROFILE")

        candidates.append({
            "qid": qid,
            "evidence": evidence,

            "exact_name_match": (
                qid in exact_qids
            ),

            "labels": profile["labels"],
            "descriptions": profile["descriptions"],
            "p31": profile["p31"],

            "source_lastrevid": profile["lastrevid"],

            "risk_flags": risk_flags,

            "status": "CANDIDATE",
        })

    return {
        **source,

        "normalized_surface": normalized,

        "exact_qid_count": len(exact_qids),

        "candidate_qid_count": len(candidates),

        "candidates": candidates,

        "mapping_accepted": False,
    }


# ==================================================
# 6. 통계 계산
# ==================================================

def summarize(rows):

    counts = Counter()

    risks = Counter()

    matched_qids = set()

    for row in rows:

        counts["source_count"] += 1

        n = row["exact_qid_count"]

        if n == 0:
            counts["no_exact_match"] += 1

        elif n == 1:
            counts["unique_exact_match"] += 1

        else:
            counts["ambiguous_exact_match"] += 1

        if row["candidate_qid_count"]:
            counts["any_candidate"] += 1

        if (
            n == 0
            and row["candidate_qid_count"] > 0
        ):
            counts["search_only_source"] += 1

        counts["candidate_pairs"] += (
            row["candidate_qid_count"]
        )

        counts["exact_candidate_pairs"] += n

        for candidate in row["candidates"]:

            matched_qids.add(candidate["qid"])

            risks.update(
                candidate["risk_flags"]
            )

    return {
        **dict(counts),
        "matched_unique_qids": len(matched_qids),
        "risk_counts": dict(risks),
        "accepted_count": 0,
    }


def search_recovery_stats(term_rows):

    result = {}

    for status in sorted({
        r["previous_search_status"]
        for r in term_rows
    }):

        subset = [
            r for r in term_rows
            if r["previous_search_status"] == status
        ]

        found = [
            r for r in subset
            if r["exact_qid_count"] > 0
        ]

        result[status] = {
            "term_count": len(subset),

            "exact_match_found": len(found),

            "unique_exact_match": sum(
                r["exact_qid_count"] == 1
                for r in found
            ),

            "ambiguous_exact_match": sum(
                r["exact_qid_count"] > 1
                for r in found
            ),

            "matched_content_df_sum": sum(
                r["content_df"]
                for r in found
            ),
        }

    return result


# ==================================================
# 7. Main
# ==================================================

def main():

    if OUT.exists():
        raise FileExistsError(
            f"기존 결과 보존: {OUT}"
        )

    input_paths = [
        INDEX / "summary.json",
        SEARCH / "search_candidates.csv",
        SEARCH / "search_status.csv",
        NPZ,
    ]

    input_hashes = {
        str(path.relative_to(ROOT)):
            sha256_file(path)
        for path in input_paths
    }

    (
        index_summary,
        profiles,
        request_map,
        name_index,
    ) = load_index()

    terms, search_hits = load_search(
        index_summary,
        request_map,
    )

    concepts, term_links = load_dictionary()

    anchors = load_anchors()

    for term in terms:
        term["existing_concept_mappings"] = (
            term_links.get(
                term["source_id"], []
            )
        )

    outputs = {}

    for kind, sources in (
        ("term", terms),
        ("concept", concepts),
        ("anchor", anchors),
    ):

        rows = [
            match_source(
                source,
                name_index,
                profiles,
                search_hits,
            )
            for source in sources
        ]

        outputs[kind] = rows

        print(f"[OK] {kind} 매핑 후보 생성")

    summary = {
        "mapping_version": (
            "wikidata_mapping_candidates_v1"
        ),

        "snapshot_id": SNAPSHOT_ID,

        "normalization": (
            "NFC_WHITESPACE_CASEFOLD"
        ),

        "input_sha256": input_hashes,

        "results": {
            kind: summarize(rows)
            for kind, rows in outputs.items()
        },

        "search_recovery": (
            search_recovery_stats(
                outputs["term"]
            )
        ),

        "anchor_topics_with_exact_candidate": len({
            r["topic_id"]
            for r in outputs["anchor"]
            if r["exact_qid_count"] > 0
        }),

        "mapping_validation_completed": False,

        "concept_merge_performed": False,

        "relation_expansion_performed": False,

        "db_changed": False,

        "external_api_called": False,

        "llm_api_called": False,
    }

    # 처리 도중 입력 파일 변경 확인
    for path in input_paths:

        relative = str(path.relative_to(ROOT))

        if sha256_file(path) != input_hashes[relative]:
            raise RuntimeError(
                f"입력 파일 변경 감지: {path}"
            )

    OUT.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temp = Path(tempfile.mkdtemp(
        prefix=".mapping_candidates_v1_",
        dir=OUT.parent,
    ))

    for kind, rows in outputs.items():

        write_jsonl(
            temp / f"{kind}_qid_candidates.jsonl",
            rows,
        )

    # DB에서 읽은 입력도 따로 보존
    write_jsonl(
        temp / "dictionary_input.jsonl",
        concepts,
    )

    write_jsonl(
        temp / "term_input.jsonl",
        terms,
    )

    summary["output_sha256"] = {
        path.name: sha256_file(path)
        for path in sorted(temp.glob("*.jsonl"))
    }

    (temp / "summary.json").write_text(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )

    temp.rename(OUT)

    print("\n=== Wikidata 매핑 후보 생성 완료 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장 위치:", OUT)
    print("DB 변경 없음")
    print("LLM API 호출 없음")
    print("외부 API 호출 없음")


if __name__ == "__main__":
    main()
