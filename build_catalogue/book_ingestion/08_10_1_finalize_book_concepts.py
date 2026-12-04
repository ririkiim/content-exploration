import hashlib
import importlib.util
import json
import re

from collections import Counter
from pathlib import Path


# =====================================================
# 01. 기존 v2 코드 로드
# =====================================================

BASE = Path(__file__).resolve().parent

BASE_SCRIPT = (
    BASE / "08_10_reselect_book_concepts.py"
)

spec = importlib.util.spec_from_file_location(
    "book_concept_selection_v2",
    BASE_SCRIPT,
)

pipeline = importlib.util.module_from_spec(spec)

spec.loader.exec_module(pipeline)


if (
    pipeline.RULE_VERSION
    != "book-concept-reselection-v2"
):
    raise RuntimeError(
        "기존 08_10 파일이 v2 버전인지 확인하세요."
    )


# =====================================================
# 02. 최종 정책 및 출력 경로
# =====================================================

pipeline.RULE_VERSION = (
    "book-concept-reselection-v3"
)

pipeline.RELATION_POLICY = (
    "book-relation-final-filter-v2"
)

pipeline.OUTPUT_DIR = (
    BASE
    / "results"
    / "08_10_concept_selection_v3"
    / pipeline.RUN_ID
)

MIN_KDC_COVERAGE = 0.80

MIN_LITERATURE_SHARE = 0.60


# 문학 소개문 등에서 잘린 표현으로
# 사용될 가능성이 높은 단독 어근

SHORT_FRAGMENT_TERMS = {
    "특유",
    "예리",
    "여실",
    "이듬해",
}


# 추가 도서 메타 표현

ADDITIONAL_BOOK_META = {
    "포브스",
    "차트",
    "서점대상",
}


# 수상명 접미사
# 일반적인 '대상' 전체를 제거하지 않는다.

AWARD_SUFFIXES = (
    "서점대상",
    "문학대상",
    "소설대상",
    "출판문화대상",
    "미스터리대상",
)


# '집' 자체를 접미사로 사용하지 않는다.

FORMAT_SUFFIXES = (
    "전집",
    "선집",
    "문집",
    "작품집",
    "단편집",
    "중편집",
    "장편집",
    "소설집",
    "시집",
    "수필집",
    "에세이집",
    "희곡집",
    "동화집",
    "만화집",
    "모음집",
    "사진집",
    "화집",
    "평론집",
    "기행문집",
    "소설",
    "코믹",
    "노블",
)


LITERATURE_FORMATS = {
    "세계문학",
    "고전문학",
    "현대문학",
    "한국문학",
    "일본문학",
    "영미문학",
    "중국문학",
    "프랑스문학",
    "독일문학",
    "러시아문학",
    "아동문학",
    "청소년문학",
}


# =====================================================
# 03. 기존 함수 보존
# =====================================================

original_build_node_features = (
    pipeline.build_node_features
)

original_concept_risk_decision = (
    pipeline.concept_risk_decision
)

original_decide_concepts = (
    pipeline.decide_concepts
)

original_write_json = (
    pipeline.write_json
)


# =====================================================
# 04. KDC 통계 읽기
#
# 08_7에서 계산한 통계 재사용
# =====================================================

def load_kdc_features():

    result = {}

    with pipeline.psycopg.connect(
        pipeline.DB_URL
    ) as conn:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ
                    READ ONLY
            """)

            cur.execute(
                "SELECT current_database()"
            )

            assert (
                cur.fetchone()[0]
                == "content_exploration"
            )

            cur.execute("""
                SELECT
                    keyword_normalized,
                    retained_df,
                    dominant_kdc,
                    dominant_share,
                    kdc_coverage

                FROM
                    dictionary_v2.book_term_expansion_role_v1

                WHERE role_rule_version = %s

                  AND embedding_eligible IS TRUE

                ORDER BY keyword_normalized COLLATE "C"
            """, (
                pipeline.ROLE_VERSION,
            ))

            for (
                label,
                retained_df,
                major,
                share,
                coverage,
            ) in cur:

                result[label] = {

                    "retained_df":
                        int(retained_df),

                    "dominant_kdc":
                        str(major)
                        if major is not None
                        else "",

                    "dominant_share":
                        float(share)
                        if share is not None
                        else 0.0,

                    "kdc_coverage":
                        float(coverage)
                        if coverage is not None
                        else 0.0,
                }

    assert len(result) == 18103

    print(
        "KDC 추가 근거:",
        len(result),
    )

    return result


KDC_FEATURES = {}


# =====================================================
# 05. 추가 위험 검사
# =====================================================

def additional_risk(
    label,
    vocabulary,
):

    key = pipeline.compact(label)

    # 서점 수상명, 매체, 순위 관련 표현

    if (
        key in ADDITIONAL_BOOK_META

        or key.endswith(AWARD_SUFFIXES)
    ):

        return "HOLD_ADDITIONAL_BOOK_META"

    # 명확한 도서 형식 및 장르 분류 표현

    if (
        key.endswith(FORMAT_SUFFIXES)

        or key in LITERATURE_FORMATS
    ):

        return "HOLD_FORMAT_CANDIDATE"

    # 독립적인 주제 개념으로 사용하기 어려운
    # 알려진 단독 표현

    if key in SHORT_FRAGMENT_TERMS:

        return "HOLD_SHORT_FRAGMENT"

    # 3글자 이상이며 '적'을 제거한
    # 어근이 사전에 존재하는 경우만 보류
    #
    # 목적, 기적, 유적 등은 제외하지 않는다.

    if re.fullmatch(
        r"[가-힣]{2,}적",
        key,
    ):

        stem = key[:-1]

        if stem in vocabulary:

            return "HOLD_ADJECTIVAL_VARIANT"

    return None


# =====================================================
# 06. 기존 노드 특징에 추가 위험 결합
# =====================================================

def build_node_features(
    node_map,
    publishers,
):

    features, vocabulary = (
        original_build_node_features(
            node_map,
            publishers,
        )
    )

    new_labels = {

        node["label"]

        for node in node_map.values()

        if node["node_type"]
        == "BOOK_CANDIDATE"
    }

    assert new_labels == set(KDC_FEATURES)

    for nid, node in node_map.items():

        feature = features[nid]

        label = node["label"]

        is_new = (
            node["node_type"]
            == "BOOK_CANDIDATE"
        )

        risk = None

        literature_short = False

        kdc = {}

        if is_new:

            kdc = KDC_FEATURES[label]

            assert (
                kdc["retained_df"]
                == node["retained_df"]
            )

            risk = additional_risk(
                label,
                vocabulary,
            )

            literature_short = (

                bool(re.fullmatch(
                    r"[가-힣]{2}",
                    pipeline.compact(label),
                ))

                and kdc["dominant_kdc"] == "8"

                and kdc["dominant_share"]
                    >= MIN_LITERATURE_SHARE

                and kdc["kdc_coverage"]
                    >= MIN_KDC_COVERAGE
            )

        feature.update({

            "additional_concept_risk":
                risk or "",

            "literature_short_risk":
                int(literature_short),

            "dominant_kdc":
                kdc.get("dominant_kdc", ""),

            "dominant_kdc_share":
                kdc.get("dominant_share", 0.0),

            "kdc_coverage":
                kdc.get("kdc_coverage", 0.0),
        })

    print(
        "추가 노드 위험 검사: PASS"
    )

    return features, vocabulary


# =====================================================
# 07. 관계 및 개념 위험 조건 확장
#
# 기존 v2 위험 판단을 우선 유지한다.
# =====================================================

def concept_risk_decision(feature):

    previous = (
        original_concept_risk_decision(
            feature
        )
    )

    if previous:

        return previous

    return (
        feature.get(
            "additional_concept_risk"
        )
        or None
    )


# =====================================================
# 08. 신규 개념 채택 조건 확장
#
# 문학 집중 두 글자 개념은
# KDC 근거만으로 채택하지 않는다.
# =====================================================

def decide_concepts(
    role_rows,
    node_map,
    features,
    supported,
    relation_degree,
    p0_mapping,
):

    (
        decisions,
        new_mapping,
        _,
    ) = original_decide_concepts(

        role_rows,

        node_map,

        features,

        supported,

        relation_degree,

        p0_mapping,
    )

    for row in decisions:

        # 모든 CSV 행에 동일한 추가 컬럼 보장

        row.setdefault(
            "additional_concept_risk", ""
        )

        row.setdefault(
            "literature_short_risk", 0
        )

        row.setdefault(
            "dominant_kdc", ""
        )

        row.setdefault(
            "dominant_kdc_share", 0.0
        )

        row.setdefault(
            "kdc_coverage", 0.0
        )

        row["final_role_candidate"] = (
            row["original_role_hint"]
        )

        label = row["keyword_normalized"]

        decision = row["concept_decision"]

        # 형식 표현은 별도 후보로 기록

        if decision == "HOLD_FORMAT_CANDIDATE":

            row["final_role_candidate"] = "FORM"

        # 문학 집중 두 글자 개념 중
        # KDC 근거만 있는 개념 보류

        if (

            decision == "SELECTED_KDC_TOPIC"

            and row["literature_short_risk"]

            and not row["relation_supported"]
        ):

            row.update({

                "concept_decision":
                    "HOLD_LITERATURE_SHORT_KDC_ONLY",

                "selected_for_next_stage": 0,

                "target_node_id": None,

                "effective_role": "",

                "selected_work_links": 0,

                "service_eligible": 0,
            })

            new_mapping.pop(label, None)

    counts = Counter(

        row["concept_decision"]

        for row in decisions
    )

    assert len(decisions) == 128086

    assert sum(counts.values()) == 128086

    assert len(new_mapping) == sum(

        row["concept_decision"] in {

            "SELECTED_RELATION_SUPPORTED",

            "SELECTED_KDC_TOPIC",
        }

        for row in decisions
    )

    print("\n=== 최종 추가 개념 위험 검사 ===")

    for name, count in counts.most_common():

        print(f"{name}: {count:,}")

    return decisions, new_mapping, counts


# =====================================================
# 09. 최종 정책 manifest에 기록
# =====================================================

def write_json(path, data):

    if path.name == "manifest.json":

        data["base_pipeline"] = (
            "book-concept-reselection-v2"
        )

        data["base_script_sha256"] = (
            pipeline.sha256_file(BASE_SCRIPT)
        )

        data["extension_script_sha256"] = (
            pipeline.sha256_file(
                Path(__file__).resolve()
            )
        )

        kdc_snapshot = json.dumps(

            KDC_FEATURES,

            ensure_ascii=False,

            sort_keys=True,
        )

        data["kdc_snapshot_sha256"] = (

            hashlib.sha256(
                kdc_snapshot.encode("utf-8")
            ).hexdigest()
        )

        data["policy"].update({

            "adjectival_variant":
                "HANGUL_MIN3_WITH_EXISTING_STEM",

            "literature_short":
                "REQUIRE_RELATION_SUPPORT",

            "min_literature_share":
                MIN_LITERATURE_SHARE,

            "min_kdc_coverage":
                MIN_KDC_COVERAGE,

            "additional_meta":
                sorted(ADDITIONAL_BOOK_META),

            "award_suffixes":
                list(AWARD_SUFFIXES),

            "short_fragment_terms":
                sorted(SHORT_FRAGMENT_TERMS),

            "format_suffixes":
                list(FORMAT_SUFFIXES),

            "literature_formats":
                sorted(LITERATURE_FORMATS),

            "format_graph_export":
                False,

            "existing_dictionary_modified":
                False,
        })

    original_write_json(
        path,
        data,
    )


# =====================================================
# 10. 기존 v2 파이프라인 실행
# =====================================================

def main():

    global KDC_FEATURES

    if pipeline.OUTPUT_DIR.exists():

        raise RuntimeError(
            f"결과 폴더 존재: "
            f"{pipeline.OUTPUT_DIR}"
        )

    KDC_FEATURES = load_kdc_features()

    # 이번 실행에서만 추가 정책 적용
    # 기존 v2 소스 파일은 변경하지 않는다.

    pipeline.build_node_features = (
        build_node_features
    )

    pipeline.concept_risk_decision = (
        concept_risk_decision
    )

    pipeline.decide_concepts = (
        decide_concepts
    )

    pipeline.write_json = (
        write_json
    )

    print("\n=== 08_10 최종 보완 실행 ===")

    print(
        "정책 버전:",
        pipeline.RULE_VERSION,
    )

    print(
        "관계 정책:",
        pipeline.RELATION_POLICY,
    )

    pipeline.main()


if __name__ == "__main__":

    main()