import csv
import hashlib
import json
import os
import re
import runpy
import unicodedata

from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path

import psycopg

from dotenv import load_dotenv


# =====================================================
# 1. 설정
# =====================================================

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]

load_dotenv(ROOT / ".env")

DB_URL = os.environ["DATABASE_URL"]

RUN_ID = "20261128T012655035422Z"

INPUT_DIR = (
    BASE / "results"
    / "08_9_cross_encoder"
    / RUN_ID
)

OUTPUT_DIR = (
    BASE / "results"
    / "08_9_relation_selection"
    / RUN_ID
)

RULE_VERSION = "book-relation-selection-v1"

MIN_CO_WORKS = 2
MIN_DICE = 0.10
MIN_OVERLAP = 0.50
MIN_LIFT = 2.0

# 서비스 탐색용 초기 정책 가중치.
# 정확성 확률이나 학습된 점수가 아님.
PROVISIONAL_WEIGHT = 0.60


# =====================================================
# 2. 공통 함수
# =====================================================

def sha256_file(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for block in iter(
            lambda: f.read(1024 * 1024), b""
        ):
            h.update(block)

    return h.hexdigest()


def normalize(text):

    return re.sub(
        r"\s+",
        "",
        unicodedata.normalize(
            "NFKC", str(text or "")
        ).casefold()
    )


def number(value):

    if value is None or value == "":
        return None

    return float(value)


# =====================================================
# 3. CE 결과 검증
# =====================================================

def load_scored_candidates():

    manifest = json.loads(
        (INPUT_DIR / "manifest.json")
        .read_text(encoding="utf-8")
    )

    assert manifest["status"] == "COMPLETE"
    assert manifest["run_id"] == RUN_ID

    for name, expected in (
        manifest["artifacts"].items()
    ):

        actual = sha256_file(INPUT_DIR / name)

        if actual != expected:
            raise ValueError(
                f"해시 불일치: {name}"
            )

    path = (
        INPUT_DIR
        / "scored_relation_candidates.csv"
    )

    with path.open(
        encoding="utf-8", newline=""
    ) as f:

        rows = list(csv.DictReader(f))

    assert len(rows) == manifest["scored_pairs"]
    assert len(rows) == 71221

    keys = {
        (r["concept_a"], r["concept_b"])
        for r in rows
    }

    assert len(keys) == len(rows)

    assert all(
        r["relation_accepted"] == "0"
        and r["graph_export_eligible"] == "0"
        for r in rows
    )

    print("CE 입력 검증: PASS")

    return rows, manifest


# =====================================================
# 4. 기존 공동 출현 계산 코드 재사용
# =====================================================

def load_associations():

    previous = runpy.run_path(
        str(
            BASE
            / "08_9_1_build_relation_features.py"
        )
    )

    nodes, _, _ = previous["load_inputs"]()

    works, population = previous[
        "load_book_associations"
    ](nodes)

    node_map = {
        n["node_id"]: n for n in nodes
    }

    return node_map, works, population


# =====================================================
# 5. 도서 제목, 저자, 출판사 근거
#
# 명시적으로 확인된 author/original_author만
# 저자 다양성 판단에 사용.
#
# 번역자, 감수자, 추정 저자는 제외.
# =====================================================

def load_work_metadata():

    metadata = {}

    with psycopg.connect(DB_URL) as conn:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ
                    READ ONLY
            """)

            cur.execute("SELECT current_database()")

            assert (
                cur.fetchone()[0]
                == "content_exploration"
            )

            cur.execute("""
                SELECT
                    c.content_id,
                    c.title,
                    c.normalized_title,
                    b.publisher,
                    s.metadata->'contributors'

                FROM public.content c

                JOIN public.book_edition b
                    USING (content_id)

                JOIN book_ingestion.edition_state s
                    USING (book_edition_id)

                WHERE c.content_type = 'book'

                  AND c.merge_status = 'ACTIVE'
            """)

            for (
                cid,
                title,
                normalized_title,
                publisher,
                contributors,
            ) in cur:

                item = metadata.setdefault(
                    cid,
                    {
                        "title": title,

                        "title_key": normalize(
                            normalized_title or title
                        ),

                        "authors": set(),

                        "publishers": set(),
                    }
                )

                if publisher:

                    item["publishers"].add(
                        normalize(publisher)
                    )

                for contributor in (
                    contributors or []
                ):

                    if (
                        contributor.get("role")
                        not in {
                            "author",
                            "original_author",
                        }
                    ):
                        continue

                    if (
                        contributor.get("role_basis")
                        != "EXPLICIT"
                    ):
                        continue

                    name = normalize(
                        contributor.get("name")
                    )

                    if name:

                        item["authors"].add(name)

    print(
        "도서 메타데이터:",
        len(metadata)
    )

    return metadata


# =====================================================
# 6. 공동 출현의 다양성 검증
# =====================================================

def diversity_evidence(
    common_works,
    metadata,
):

    titles = defaultdict(set)

    authors = set()
    publishers = set()

    author_counts = Counter()

    known_author_works = 0

    for cid in common_works:

        item = metadata.get(cid)

        if not item:
            continue

        title = item["title_key"]

        names = item["authors"]

        publishers.update(
            item["publishers"]
        )

        if title:
            titles[title].update(names)

        authors.update(names)

        if names:

            known_author_works += 1

            author_counts.update(names)

    # 서로 다른 제목 그룹이면서
    # 명시 저자 집합이 겹치지 않는 사례 확인
    groups = [
        names
        for names in titles.values()
        if names
    ]

    distinct_author_title_support = any(
        a.isdisjoint(b)
        for a, b in combinations(groups, 2)
    )

    concentration = (

        max(author_counts.values())
        / known_author_works

        if known_author_works > 0

        else None
    )

    return {

        "co_distinct_titles": len(titles),

        "co_distinct_authors": len(authors),

        "co_distinct_publishers":
            len(publishers),

        "co_known_author_works":
            known_author_works,

        "co_unknown_author_works":
            len(common_works)
            - known_author_works,

        "co_max_author_concentration":
            concentration,

        "co_independent_title_author_support":
            int(distinct_author_title_support),

    }


# =====================================================
# 7. 구조적 위험 특징
#
# 정상적인 복합어를 일괄 제거하지 않는다.
# =====================================================

def structural_features(row, node_map):

    new_labels = []

    long_phrase = False

    for suffix in ("a", "b"):

        node = node_map[
            row[f"concept_{suffix}"]
        ]

        if (
            node["node_type"]
            != "BOOK_CANDIDATE"
        ):
            continue

        new_labels.append(
            node["label"]
        )

        long_phrase |= bool(
            node.get("long_phrase_risk")
        )

    leading_punctuation = any(

        bool(
            re.match(
                r"^\s*[-–—]",
                label
            )
        )

        for label in new_labels
    )

    numeric_only = any(

        bool(
            re.fullmatch(
                r"[\d\s.,:/-]+",
                label
            )
        )

        for label in new_labels
    )

    numeric_suffix = any(

        bool(
            re.search(
                r"\d$",
                label.strip()
            )
        )

        for label in new_labels
    )

    return {

        "new_long_phrase_risk":
            int(long_phrase),

        "new_numeric_suffix_risk":
            int(numeric_suffix),

        "new_structural_risk":
            int(
                leading_punctuation
                or numeric_only
            ),

    }


# =====================================================
# 8. 관계 근거 및 선정
# =====================================================

def select_relation(
    source,
    node_map,
    works,
    population,
    metadata,
):

    row = dict(source)

    a = row["concept_a"]
    b = row["concept_b"]

    wa = works.get(a, set())
    wb = works.get(b, set())

    common = wa & wb

    df_a = len(wa)
    df_b = len(wb)

    co = len(common)

    # 08_9_1 스냅샷과 재계산 결과 검증
    assert df_a == int(row["book_df_a"])
    assert df_b == int(row["book_df_b"])

    assert co == int(
        row["co_occurrence_works"]
    )

    assert population == int(
        row["book_population"]
    )

    overlap = (

        co / min(df_a, df_b)

        if min(df_a, df_b) > 0

        else None
    )

    dice = number(row["dice"])
    lift = number(row["lift"])

    row["overlap_coefficient"] = overlap

    strong_dice = (
        dice is not None
        and dice >= MIN_DICE
    )

    strong_overlap = (
        overlap is not None
        and overlap >= MIN_OVERLAP
    )

    strong_co = (

        co >= MIN_CO_WORKS

        and lift is not None

        and lift >= MIN_LIFT

        and (
            strong_dice
            or strong_overlap
        )
    )

    row["strong_co_v2"] = int(strong_co)

    row["dice_pass"] = int(strong_dice)

    row["overlap_pass"] = int(
        strong_overlap
    )

    row.update(
        diversity_evidence(
            common,
            metadata,
        )
    )

    row.update(
        structural_features(
            row,
            node_map,
        )
    )

    row["co_work_ids"] = json.dumps(
        sorted(common)
    )

    # 선정 조건 순서 고정

    if row["general_role_candidate"] != "1":

        decision = "HOLD_ROLE"

    elif (
        row["lexical_relation"]
        == "NORMALIZED_EXACT"
    ):

        # 개념 관계가 아니라
        # 기존 개념 매핑 가능성을 별도로 검토
        decision = "HOLD_MAPPING_CANDIDATE"

    elif row["new_structural_risk"]:

        decision = "HOLD_STRUCTURAL_RISK"

    elif co < MIN_CO_WORKS:

        decision = "HOLD_LOW_CO_SUPPORT"

    elif not strong_co:

        decision = "HOLD_WEAK_CO_SUPPORT"

    elif not row[
        "co_independent_title_author_support"
    ]:

        decision = "HOLD_LOW_DIVERSITY"

    else:

        decision = "SELECTED_PROVISIONAL"

    selected = (
        decision == "SELECTED_PROVISIONAL"
    )

    row.update({

        "selection_decision": decision,

        "selected_for_next_stage":
            int(selected),

        "proposed_relation_type": (

            "RELATED_CO_TOPIC"

            if selected

            else ""
        ),

        "proposed_weight": (

            PROVISIONAL_WEIGHT

            if selected

            else None
        ),

        "selection_status": (

            "PROVISIONAL"

            if selected

            else "PROPOSED"
        ),

        "selection_rule_version":
            RULE_VERSION,

        # 실제 DB 통합 전이므로
        # 최종 채택 및 그래프 노출은 하지 않음
        "relation_accepted": 0,

        "graph_export_eligible": 0,

    })

    return row


# =====================================================
# 9. 결과 파일 생성
# =====================================================

def write_csv(path, rows, fields):

    with path.open(

        "w",

        encoding="utf-8",

        newline="",

    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=fields,
        )

        writer.writeheader()

        writer.writerows(rows)


# =====================================================
# 10. 대표 관계 검증
# =====================================================

def print_examples(rows):

    examples = {

        "전체주의",

        "공진화",

        "과학혁명",

        "농업혁명",

        "인지혁명",

        "스토아",

        "스토아철학",

        "양자컴퓨터",

        "자유무역",

    }

    print("\n=== 대표 관계 선정 결과 ===")

    for label in sorted(examples):

        items = [

            r for r in rows

            if label in {
                r["label_a"],
                r["label_b"]
            }
        ]

        items.sort(

            key=lambda r: (

                -r["selected_for_next_stage"],

                -int(
                    r["co_occurrence_works"]
                ),

                -float(
                    r["ce_score_mean"]
                ),
            )
        )

        print(f"\n[{label}]")

        for r in items[:10]:

            other = (

                r["label_b"]

                if r["label_a"] == label

                else r["label_a"]
            )

            print(

                f"{other:18s} | "

                f"co={r['co_occurrence_works']} | "

                f"titles={r['co_distinct_titles']} | "

                f"authors={r['co_distinct_authors']} | "

                f"diversity="
                f"{r['co_independent_title_author_support']} | "

                f"CE={float(r['ce_score_mean']):.3f} | "

                f"{r['selection_decision']}"
            )


# =====================================================
# 11. 실행
# =====================================================

def main():

    if OUTPUT_DIR.exists():

        raise RuntimeError(
            f"기존 결과 폴더 존재: {OUTPUT_DIR}"
        )

    rows, input_manifest = (
        load_scored_candidates()
    )

    node_map, works, population = (
        load_associations()
    )

    metadata = load_work_metadata()

    decisions = []

    selected = []

    counts = Counter()

    by_scope = defaultdict(Counter)

    strong_co_count = 0

    for source in rows:

        result = select_relation(

            source,

            node_map,

            works,

            population,

            metadata,
        )

        decisions.append(result)

        decision = result["selection_decision"]

        counts[decision] += 1

        by_scope[
            result["pair_scope"]
        ][decision] += 1

        strong_co_count += result[
            "strong_co_v2"
        ]

        if result["selected_for_next_stage"]:

            selected.append(result)

    assert len(decisions) == len(rows)

    assert sum(counts.values()) == len(rows)

    assert strong_co_count == 5860, (
        f"강한 공동 출현 수 불일치: "
        f"{strong_co_count}"
    )

    assert all(

        r["relation_accepted"] == 0

        and r["graph_export_eligible"] == 0

        for r in decisions
    )

    selected_nodes = set()

    for r in selected:

        for suffix in ("a", "b"):

            if (

                r[f"node_type_{suffix}"]
                == "BOOK_CANDIDATE"

            ):

                selected_nodes.add(
                    r[f"concept_{suffix}"]
                )

    print("\n=== 최종 관계 선정 ===")

    print("평가 관계:", len(decisions))

    print(
        "강한 공동 출현 v2:",
        strong_co_count
    )

    for name, count in counts.most_common():

        print(f"{name}: {count:,}")

    print("\n=== 관계 범위별 선정 ===")

    for scope, values in (
        by_scope.items()
    ):

        print(scope, dict(values))

    print(
        "\n신규 의미 관계 잠정 선정:",
        len(selected)
    )

    print(
        "선정 관계에 포함된 신규 개념:",
        len(selected_nodes)
    )

    print(

        "선정 관계 중 CE 음수:",

        sum(
            float(r["ce_score_mean"]) < 0
            for r in selected
        )
    )

    print_examples(decisions)

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=False,
    )

    fields = list(decisions[0])

    write_csv(

        OUTPUT_DIR
        / "relation_selection.csv",

        decisions,

        fields,
    )

    write_csv(

        OUTPUT_DIR
        / "selected_relations.csv",

        selected,

        fields,
    )

    manifest = {

        "run_id": RUN_ID,

        "status": "COMPLETE",

        "rule_version": RULE_VERSION,

        "policy": {

            "min_co_works": MIN_CO_WORKS,

            "min_dice": MIN_DICE,

            "min_overlap": MIN_OVERLAP,

            "min_lift": MIN_LIFT,

            "distinct_author_title_required":
                True,

            "ce_hard_threshold": None,

            "weight": PROVISIONAL_WEIGHT,

            "policy_validation":
                "EXPLORATORY_HEURISTIC",

        },

        "input_manifest_sha256":

            sha256_file(
                INPUT_DIR / "manifest.json"
            ),

        "input_rule_version":
            input_manifest["rule_version"],

        "strong_co_v2_count":
            strong_co_count,

        "counts": dict(counts),

        "scope_counts": {

            scope: dict(values)

            for scope, values
            in by_scope.items()

        },

        "selected_pairs": len(selected),

        "selected_new_nodes":
            len(selected_nodes),

        "artifacts": {

            name: sha256_file(
                OUTPUT_DIR / name
            )

            for name in [

                "relation_selection.csv",

                "selected_relations.csv",

            ]
        },

        "relation_accepted": False,

        "graph_export_eligible": False,

        "database_modified": False,

    }

    with (
        OUTPUT_DIR / "manifest.json"
    ).open("w", encoding="utf-8") as f:

        json.dump(

            manifest,

            f,

            ensure_ascii=False,

            indent=2,
        )

    print("\n=== STEP 08_9_3 완료 ===")

    print("출력 경로:", OUTPUT_DIR)


if __name__ == "__main__":

    main()