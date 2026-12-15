"""
신규 역사적 시대 및 사건 Wikidata 수집.

- 기존 시대 수집기 재사용
- 시대 전용 캐시 우선
- 일반 Wikidata 캐시 재사용
- 누락 QID만 추가 수집
- 기존 결과 파일 보존
- 자동 QID 및 역사 범위 승인 없음
- DB 변경 없음
"""

import csv
import json
import importlib.util
import fcntl

from pathlib import Path
from collections import defaultdict, Counter


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"

OUT = BASE / "08_era_extension_v1"

GENERAL_CACHE = (
    ROOT / "data/wikidata_v2/raw/entity_cache.jsonl"
)

OLD_ENTITY_CACHE = BASE / "wikidata_entity_cache"

NEW_ENTITY_CACHE = OUT / "wikidata_entity_cache"

SEARCH_PLAN = OUT / "additional_search_plan.csv"


# ==========================================
# 1. 기존 수집기 로드
# ==========================================

def load_collector():

    path = (
        Path(__file__).parent
        / "03_collect_wikidata_eras.py"
    )

    spec = importlib.util.spec_from_file_location(
        "era_collector",
        path,
    )

    module = importlib.util.module_from_spec(spec)

    spec.loader.exec_module(module)

    # 기존 검색 캐시는 그대로 재사용.
    # 신규 상세정보는 별도 경로에 저장.

    module.ENTITY_CACHE = NEW_ENTITY_CACHE

    module.MAXLAG = 20

    return module


# ==========================================
# 2. 추가 검색 대상
# ==========================================

def load_groups():

    with SEARCH_PLAN.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        rows = list(csv.DictReader(f))

    groups = {}

    for row in rows:

        code = row["era_code"]

        if code in groups:
            raise RuntimeError(f"중복 코드: {code}")

        query = row["search_query"]

        groups[code] = {

            "era_code": code,

            "era_kind": row["era_kind"],

            "search_query": query,

            "expected_aliases": [
                query,
                *[
                    x.strip()
                    for x in row[
                        "expected_aliases"
                    ].split("|")
                    if x.strip()
                ],
            ],

            "group_source": row["group_source"],
        }

    return groups


# ==========================================
# 3. 기존 엔터티 캐시 재사용
# ==========================================

def valid_entity(entity, qid):

    return (
        isinstance(entity, dict)
        and "missing" not in entity
        and entity.get("id") == qid
        and isinstance(entity.get("claims"), dict)
    )


def reuse_cached_entities(qids, collector):

    counts = Counter()

    pending = set()

    for qid in sorted(qids):

        dest = NEW_ENTITY_CACHE / f"{qid}.json"

        if dest.exists():

            counts["EXTENSION_CACHE"] += 1

            continue

        old = OLD_ENTITY_CACHE / f"{qid}.json"

        if old.exists():

            record = collector.read_json(old)

            if valid_entity(
                record.get("entity"), qid
            ):

                collector.write_json(dest, {
                    **record,
                    "cache_source": "ERA_CACHE",
                })

                counts["ERA_CACHE"] += 1

                continue

        pending.add(qid)

    # 일반 Wikidata 캐시를 읽되 수정하지 않음.

    if pending and GENERAL_CACHE.exists():

        found = {}

        with GENERAL_CACHE.open(
            encoding="utf-8"
        ) as f:

            for line in f:

                try:

                    row = json.loads(line)

                except json.JSONDecodeError:

                    # 수집 중인 마지막 불완전 행은 건너뜀.
                    # 중간 행 손상은 오류로 처리.

                    if not line.endswith("\n"):

                        print(
                            "[WARN] 불완전한 마지막 "
                            "캐시 행 제외"
                        )

                        continue

                    raise

                qid = row.get("qid")

                if qid not in pending:
                    continue

                if row.get("status") != "success":
                    continue

                if row.get("resolved_qid") != qid:
                    continue

                entity = row.get("entity")

                if not valid_entity(entity, qid):
                    continue

                # 동일 QID의 마지막 정상 캐시 활용.

                found[qid] = {

                    "requested_qid": qid,

                    "collected_at": row.get(
                        "saved_at"
                    ),

                    "entity": entity,

                    "cache_source":
                        "GENERAL_WIKIDATA_CACHE",

                    "source_version": row.get(
                        "version"
                    ),
                }

        for qid, record in found.items():

            collector.write_json(
                NEW_ENTITY_CACHE / f"{qid}.json",
                record,
            )

            counts["GENERAL_CACHE"] += 1

            pending.remove(qid)

    counts["API_REQUIRED"] = len(pending)

    print(
        "캐시 재사용 결과:",
        dict(counts),
        flush=True,
    )

    return dict(counts)


# ==========================================
# 4. 신규 검색 및 상세정보 수집
# ==========================================

def run():

    collector = load_collector()

    groups = load_groups()

    candidates = defaultdict(
        lambda: defaultdict(set)
    )

    print("추가 검색 대상:", len(groups))

    # A. 검색 캐시 우선 사용.

    collector.collect_search_results(
        groups,
        candidates,
    )

    qids = {

        qid

        for group in candidates.values()

        for qid in group
    }

    print("\n=== 시대 엔터티 상세정보 ===")

    entity_reuse = reuse_cached_entities(
        qids,
        collector,
    )

    # 기존 함수는 캐시가 없는 QID만 수집.

    collector.collect_entities(qids)

    # B. P31 유형 정보 확보.

    type_qids = set()

    for qid in qids:

        entity = collector.load_entity(qid)

        type_qids.update(
            collector.item_values(entity, "P31")
        )

    print("\n=== 엔터티 유형 상세정보 ===")

    type_reuse = reuse_cached_entities(
        type_qids,
        collector,
    )

    collector.collect_entities(type_qids)

    # C. 기존 검토표 생성 함수 재사용.

    rows = collector.build_review_rows(
        groups,
        candidates,
    )

    if not rows:
        raise RuntimeError("검토 후보 없음")

    path = OUT / "09_era_qid_review.csv"

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=list(rows[0]),
        )

        writer.writeheader()
        writer.writerows(rows)

    # D. 그룹별 검토 현황.

    group_summary = []

    for code, group in groups.items():

        members = [
            r for r in rows
            if r["era_code"] == code
        ]

        exact = [
            r for r in members
            if r["label_validation"]
            == "EXACT_NAME_MATCH"
        ]

        group_summary.append({

            "era_code": code,

            "search_query":
                group["search_query"],

            "candidate_count": len(members),

            "exact_name_matches": len(exact),

            "candidate_status": dict(Counter(
                r["entity_status"]
                for r in members
            )),

            "review_status": "PENDING",
        })

        print(
            f"\n{code} | "
            f"후보 {len(members)} | "
            f"명칭 일치 {len(exact)}"
        )

        # 명칭 일치 후보 우선 표시.
        # 실제 승인하지 않음.

        for r in (exact or members[:3]):

            print(
                " ", r["qid"],
                "|", r["labels"],
                "|", r["p31_labels"],
                "|", r["descriptions"],
            )

    report = {

        "groups": len(groups),

        "unique_candidate_qids": len(qids),

        "unique_type_qids": len(type_qids),

        "candidate_rows": len(rows),

        "entity_cache_reuse": entity_reuse,

        "type_cache_reuse": type_reuse,

        "entity_status": dict(Counter(
            r["entity_status"]
            for r in rows
        )),

        "group_summary": group_summary,

        "approved_qids": 0,

        "approved_ranges": 0,

        "llm_api_called": False,

        "db_changed": False,
    }

    collector.write_json(
        OUT / "09_collection_summary.json",
        report,
    )

    print("\n=== 수집 결과 ===")

    print(json.dumps(
        {
            k: v
            for k, v in report.items()
            if k != "group_summary"
        },
        ensure_ascii=False,
        indent=2,
    ))

    print("\n저장:", path)

    print("DB 변경 없음")


def main():

    NEW_ENTITY_CACHE.mkdir(
        parents=True,
        exist_ok=True,
    )

    with (OUT / "09_collection.lock").open(
        "a+"
    ) as lock:

        fcntl.flock(
            lock.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )

        run()


if __name__ == "__main__":
    main()