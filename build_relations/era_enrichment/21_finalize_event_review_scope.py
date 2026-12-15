"""
Finalize historical event review scope.

- 19번 후보 및 원문 보존
- 20번 DB 감사 로직 재사용
- 기존 활성 관계 재사용
- 남북전쟁 문맥별 기존 판정 재사용
- 실제 LLM 평가 대상 확정
- API 호출 및 영구 DB 변경 없음
"""

import json
import runpy
import hashlib

from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent

BASE = ROOT / "data/enrichment/era_enrichment"

SOURCE = BASE / "19_event_context_extension_v1"
OUT = BASE / "21_event_review_scope_v1"

VERSION = "event-review-scope-policy-v1"

CIVIL_WAR_CONCEPT = (
    "C_f4018b1dc5e05b0d228a8ccfd999c2e6"
)


# ==================================================
# 1. 공통 함수
# ==================================================

def require(condition, message):

    if not condition:
        raise RuntimeError(message)


def sha256(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def write_json(path, value):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    temp.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True
        ) + "\n",
        encoding="utf-8"
    )

    temp.replace(path)


def write_jsonl(path, rows):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp.open(
        "w", encoding="utf-8"
    ) as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    sort_keys=True
                ) + "\n"
            )

    temp.replace(path)


# ==================================================
# 2. 기존 20번 감사 코드 재사용
# ==================================================

def load_audit():

    result = runpy.run_path(

        str(
            HERE
            / "20_inspect_event_review_scope.py"
        )

    )

    required = {

        "candidates",
        "contexts",
        "rows",
        "era_keys",
        "existing_edges",
        "counts",
        "report",

    }

    require(

        required <= set(result),

        "20번 감사 코드 구조 변경"

    )

    require(

        dict(result["counts"]) == {

            "NEW_ERA_TARGET": 543,
            "NEW_CONTENT_ERA_LINK": 507,
            "EXISTING_ACTIVE_REUSE": 408,
            "TARGETED_EXISTING_REVIEW": 103,

        },

        "기존 평가 범위 변경"

    )

    return result


# ==================================================
# 3. 기존 ERA 관계 기준 분류
# ==================================================

def classify(row, audit):

    code = row["proposed_code"]

    content_key = row["content_key"]

    keys = audit["era_keys"].get(
        code, []
    )

    edges = [

        edge

        for era_key in keys

        for edge in audit[
            "existing_edges"
        ].get(
            (content_key, era_key),
            []
        )

    ]

    if not keys:

        status = "NEW_ERA_TARGET"

    elif len(keys) > 1:

        status = "ERA_IDENTITY_REVIEW"

    elif not edges:

        status = "NEW_CONTENT_ERA_LINK"

    elif not any(

        edge["graph_export_eligible"] is True

        for edge in edges

    ):

        status = "EXISTING_INACTIVE"

    elif (

        code == "COLD_WAR"

        or (

            code == "DECADE_1980"

            and row["content_type"] == "book"

        )

    ):

        status = "TARGETED_EXISTING_REVIEW"

    else:

        status = "EXISTING_ACTIVE_REUSE"

    return status, edges


# ==================================================
# 4. 남북전쟁 기존 문맥별 판정 재사용
# ==================================================

def reuse_civil_war_mapping(
    row,
    scoped_by_content,
    existing_edges
):

    if row["proposed_code"] != "AMERICAN_CIVIL_WAR":
        return None

    content_key = row["content_key"]

    mappings = [

        record["evidence"]

        for record in scoped_by_content.get(
            content_key, []
        )

        if record["evidence"].get("concept_id")
           == CIVIL_WAR_CONCEPT

    ]

    if not mappings:
        return None

    # 같은 개념에 상충하는 판정이 있으면 재사용하지 않음.

    if not all(

        m.get("mapping_status")
        == "CONTEXT_SUPPORTED"

        and m.get("era_code")
        == "KOREAN_WAR"

        for m in mappings

    ):

        return None

    # 한국전쟁 관계가 현재도 실제 활성 상태인지 확인.

    korean_war_edges = existing_edges.get(

        (content_key, "era:KOREAN_WAR"),

        []

    )

    if not any(

        e["graph_export_eligible"] is True

        for e in korean_war_edges

    ):

        return None

    # 미국 남북전쟁 후보가 동일한 모호한 개념에서만
    # 발견된 경우에 한해 기존 판정 재사용.
    #
    # 독립적인 제목, 원문, 토픽 근거가 있으면
    # 평가 대상으로 유지.

    evidence = row["evidence"]

    if not evidence:
        return None

    same_concept_only = all(

        e["record_type"] == "CONTENT_MEMBERSHIP"

        and e["evidence"].get("node_key")
            == f"concept:{CIVIL_WAR_CONCEPT}"

        for e in evidence

    )

    if not same_concept_only:
        return None

    return {

        "decision_source":
            "EXISTING_SCOPED_MAPPING",

        "decision":
            "EXCLUDE_WRONG_EVENT_CANDIDATE",

        "proposed_code":
            "AMERICAN_CIVIL_WAR",

        "resolved_era_code":
            "KOREAN_WAR",

        "mapping_status":
            "CONTEXT_SUPPORTED",

        "matched_concept_id":
            CIVIL_WAR_CONCEPT,

        "reason":
            "동일 개념의 기존 문맥별 매핑이 "
            "한국전쟁으로 확정되었으며 "
            "미국 남북전쟁에 대한 독립 발견 근거가 없음",

        "scoped_evidence":
            mappings,

        "existing_korean_war_edges":
            korean_war_edges,

    }


# ==================================================
# 5. 평가 대상 및 재사용 대상 확정
# ==================================================

def finalize(audit):

    scoped_by_content = defaultdict(list)

    for row in audit["rows"]:

        if row["record_type"] == "SCOPED_MAPPING":

            scoped_by_content[
                row["content_key"]
            ].append(row)

    pending = []
    reused = []
    all_rows = []

    for candidate in audit["candidates"]:

        row = dict(candidate)

        scope, existing = classify(
            row,
            audit
        )

        row["original_review_scope"] = scope

        row["existing_era_edges"] = existing

        scoped_decision = reuse_civil_war_mapping(

            row,

            scoped_by_content,

            audit["existing_edges"]

        )

        if scoped_decision is not None:

            row["review_scope"] = (
                "SCOPED_MAPPING_REUSE"
            )

            row["reused_decision"] = (
                scoped_decision
            )

            row["requires_llm_review"] = False

        elif scope == "EXISTING_ACTIVE_REUSE":

            row["review_scope"] = scope

            row["reused_decision"] = {

                "decision_source":
                    "EXISTING_ERA_POLICY",

                "decision":
                    "PRESERVE_EXISTING_POLICY",

            }

            row["requires_llm_review"] = False

        else:

            row["review_scope"] = scope

            row["requires_llm_review"] = True

        # 원본 근거의 식별자와 별개인
        # 안정적인 리뷰 식별자 생성.

        identity = json.dumps(

            [

                row["proposed_code"],
                row["content_key"]

            ],

            ensure_ascii=False,

            separators=(",", ":")

        )

        row["review_id"] = (

            "EVENT-"

            + hashlib.sha256(
                identity.encode("utf-8")
            ).hexdigest()[:24]

        )

        all_rows.append(row)

        if row["requires_llm_review"]:

            pending.append(row)

        else:

            reused.append(row)

    return all_rows, pending, reused


# ==================================================
# 6. 무결성 검증
# ==================================================

def validate(audit, all_rows, pending, reused):

    def keys(rows):

        return {

            (
                r["proposed_code"],
                r["content_key"]
            )

            for r in rows

        }

    source_keys = keys(
        audit["candidates"]
    )

    require(
        len(all_rows) == 1561,
        "전체 후보 수 변경"
    )

    require(
        keys(all_rows) == source_keys,
        "원본 후보 누락 또는 추가"
    )

    require(
        not keys(pending) & keys(reused),
        "평가 대상 및 재사용 대상 중복"
    )

    require(
        keys(pending) | keys(reused)
        == source_keys,
        "평가 범위 누락"
    )

    require(

        len({
            r["review_id"]
            for r in all_rows
        }) == len(all_rows),

        "리뷰 ID 중복"

    )

    require(

        all(

            r["candidate_status"]
            == "UNREVIEWED"

            and r["graph_export_eligible"]
                is False

            for r in all_rows

        ),

        "후보가 사전 활성화됨"

    )

    require(

        sum(

            r["review_scope"]
            == "EXISTING_ACTIVE_REUSE"

            for r in reused

        ) == 408,

        "기존 활성 관계 재사용 수 변경"

    )


# ==================================================
# 7. 결과 저장
# ==================================================

def main():

    OUT.mkdir(
        parents=True,
        exist_ok=True
    )

    audit = load_audit()

    all_rows, pending, reused = finalize(
        audit
    )

    validate(
        audit,
        all_rows,
        pending,
        reused
    )

    scope_counts = Counter(

        row["review_scope"]

        for row in all_rows

    )

    pending_events = Counter(

        row["proposed_code"]

        for row in pending

    )

    print("\n=== 최종 평가 범위 ===")

    for status, count in scope_counts.items():

        print(status, count)

    print("\n=== 문맥별 판정 재사용 ===")

    for row in reused:

        if row["review_scope"] == "SCOPED_MAPPING_REUSE":

            print(

                row["content_key"],

                row["title"],

                row["reused_decision"][
                    "resolved_era_code"
                ]

            )

    print("\n=== 사건별 실제 평가 대상 ===")

    for code, count in pending_events.most_common():

        print(code, count)

    paths = {

        "all_candidates.jsonl":
            all_rows,

        "pending_review.jsonl":
            pending,

        "reused_decisions.jsonl":
            reused,

    }

    for filename, rows in paths.items():

        write_jsonl(
            OUT / filename,
            rows
        )

    manifest = {

        "policy_version": VERSION,

        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "total_candidates":
            len(all_rows),

        "pending_review":
            len(pending),

        "reused_decisions":
            len(reused),

        "scope_counts":
            dict(scope_counts),

        "pending_event_counts":
            dict(pending_events),

        "source_sha256":
            audit["report"]["output_sha256"],

        "audit_script_sha256":
            sha256(
                HERE
                / "20_inspect_event_review_scope.py"
            ),

        "output_sha256": {

            filename: sha256(
                OUT / filename
            )

            for filename in paths

        },

        "script_sha256":
            sha256(Path(__file__)),

        "service_activated": False,

        "db_changed": False,

        "api_called": False,

    }

    write_json(

        OUT / "review_scope_manifest.json",

        manifest

    )

    print("\n=== 평가 범위 확정 결과 ===")

    print(json.dumps(

        manifest,

        ensure_ascii=False,

        indent=2

    ))

    print("저장:", OUT)
    print("API 호출 없음")
    print("영구 DB 변경 없음")


if __name__ == "__main__":

    main()