import csv
import hashlib
import json
import os
import re

from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import psycopg

from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[2]

load_dotenv(ROOT / ".env")

DB_URL = os.environ["DATABASE_URL"]

RUN_ID = "20261128T012655035422Z"

INPUT_DIR = (
    ROOT
    / "build_catalogue"
    / "book_ingestion"
    / "results"
    / "08_8_jina_expansion"
    / RUN_ID
)

OUTPUT_DIR = (
    ROOT
    / "build_catalogue"
    / "book_ingestion"
    / "results"
    / "08_9_relation_features"
    / RUN_ID
)

RULE_VERSION = "book-relation-features-v1"
ROLE_VERSION = "book-expansion-role-v1"
EXPANSION_VERSION = "book-expansion-decision-v1"

MIN_CO_WORKS = 2
MIN_DICE = 0.10
MIN_LIFT = 2.0

TOP_K = 30
STRONG_RANK = 3


# =====================================================
# 1. 입력 파일 검증
# =====================================================

def sha256_file(path):

    h = hashlib.sha256()

    with path.open("rb") as f:
        for block in iter(
            lambda: f.read(1024 * 1024),
            b""
        ):
            h.update(block)

    return h.hexdigest()


def load_inputs():

    manifest = json.loads(
        (INPUT_DIR / "manifest.json").read_text(
            encoding="utf-8"
        )
    )

    if manifest["status"] != "COMPLETE":
        raise ValueError("08_8 미완료")

    if manifest["run_id"] != RUN_ID:
        raise ValueError("RUN_ID 불일치")

    if manifest["top_k"] != TOP_K:
        raise ValueError("TOP_K 불일치")

    if manifest["role_rule_version"] != ROLE_VERSION:
        raise ValueError("역할 정책 불일치")

    for name in [
        "nodes.jsonl",
        "combined_neighbors.npz",
    ]:

        actual = sha256_file(INPUT_DIR / name)

        expected = manifest["artifacts"][name]

        if actual != expected:
            raise ValueError(
                f"파일 해시 불일치: {name}"
            )

    with (INPUT_DIR / "nodes.jsonl").open(
        encoding="utf-8"
    ) as f:

        nodes = [
            json.loads(line)
            for line in f
            if line.strip()
        ]

    with np.load(
        INPUT_DIR / "combined_neighbors.npz",
        allow_pickle=False,
    ) as data:

        node_ids = data["node_ids"].tolist()

        indices = data["neighbor_indices"]

        similarities = data["similarities"]

    expected_ids = [
        node["node_id"]
        for node in nodes
    ]

    if node_ids != expected_ids:
        raise ValueError("노드 순서 불일치")

    if len(node_ids) != len(set(node_ids)):
        raise ValueError("중복 노드")

    n = len(nodes)

    if n != manifest["total_nodes"]:
        raise ValueError("노드 수 불일치")

    if indices.shape != (n, TOP_K):
        raise ValueError("이웃 shape 오류")

    if similarities.shape != (n, TOP_K):
        raise ValueError("유사도 shape 오류")

    if not np.isfinite(similarities).all():
        raise ValueError("비정상 유사도")

    if (indices < 0).any() or (indices >= n).any():
        raise ValueError("이웃 인덱스 오류")

    if (
        indices == np.arange(n)[:, None]
    ).any():
        raise ValueError("자기 연결 발견")

    if (
        np.diff(
            np.sort(indices, axis=1),
            axis=1
        ) == 0
    ).any():
        raise ValueError("중복 이웃 발견")

    print("08_8 입력 검증: PASS")

    return nodes, indices, similarities


# =====================================================
# 2. 정제된 작품-개념 관계 읽기
# =====================================================

def load_book_associations(nodes):

    existing = {
        n["node_id"]: n
        for n in nodes
        if n["node_type"] == "EXISTING"
    }

    new = {
        n["label"]: n
        for n in nodes
        if n["node_type"] == "BOOK_CANDIDATE"
    }

    works = defaultdict(set)

    with psycopg.connect(DB_URL) as conn:

        with conn.cursor() as cur:

            cur.execute("""
                SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ
                    READ ONLY
            """)

            cur.execute("SELECT current_database()")

            if cur.fetchone()[0] != "content_exploration":
                raise RuntimeError("대상 DB 오류")

            # 기존 사전 스냅샷 확인

            cur.execute("""
                SELECT
                    c.concept_id,
                    c.concept_label,
                    r.search_role

                FROM dictionary_v2.concept c

                JOIN dictionary_v2.concept_role_v3 r
                    USING (concept_id)

                WHERE c.concept_status = 'SEED'
            """)

            current_existing = {
                cid: (label, role)
                for cid, label, role
                in cur.fetchall()
            }

            expected_existing = {
                cid: (
                    n["label"],
                    n["role_hint"]
                )
                for cid, n
                in existing.items()
            }

            if current_existing != expected_existing:
                raise ValueError(
                    "08_8 이후 기존 사전 변경 감지"
                )

            # 신규 후보 스냅샷 확인

            cur.execute("""
                SELECT
                    keyword_normalized,
                    role_hint,
                    retained_df

                FROM
                    dictionary_v2.book_term_expansion_role_v1

                WHERE embedding_eligible IS TRUE
                  AND role_rule_version = %s
            """, (ROLE_VERSION,))

            current_new = {
                label: (role, int(df))
                for label, role, df
                in cur.fetchall()
            }

            expected_new = {
                label: (
                    n["role_hint"],
                    n["retained_df"]
                )
                for label, n
                in new.items()
            }

            if current_new != expected_new:
                raise ValueError(
                    "08_8 이후 신규 후보 변경 감지"
                )

            # KDC 유무에 관계없이 전체 키워드 분석 모집단

            cur.execute("""
                SELECT COUNT(DISTINCT l.content_id)

                FROM
                    dictionary_v2.book_keyword_expansion_decision_v1 l

                JOIN public.content c
                    USING (content_id)

                WHERE l.expansion_rule_version = %s
                  AND c.content_type = 'book'
                  AND c.merge_status = 'ACTIVE'
            """, (EXPANSION_VERSION,))

            population = cur.fetchone()[0]

            # 기존 개념:
            # SELECTED 제한 없이 전체 매핑 근거에서
            # 08_6_3 KEEP_CANDIDATE 관계만 사용

            cur.execute("""
                SELECT DISTINCT
                    d.concept_id,
                    d.content_id

                FROM
                    dictionary_v2.book_concept_decision_v1 d

                CROSS JOIN LATERAL
                    jsonb_array_elements(d.evidence)
                    AS e(item)

                JOIN
                    dictionary_v2.book_keyword_expansion_decision_v1 l

                    ON l.keyword_id =
                       (e.item->>'keyword_id')::bigint

                   AND l.content_id = d.content_id

                JOIN public.content c

                    ON c.content_id = d.content_id

                WHERE l.decision = 'KEEP_CANDIDATE'

                  AND l.expansion_rule_version = %s

                  AND c.content_type = 'book'

                  AND c.merge_status = 'ACTIVE'
            """, (EXPANSION_VERSION,))

            for cid, content_id in cur:

                if cid not in existing:
                    raise ValueError(
                        f"기존 개념 입력 누락: {cid}"
                    )

                works[cid].add(content_id)

            # 신규 개념:
            # 임베딩 대상이며 정제 통과한 관계만 사용

            cur.execute("""
                SELECT DISTINCT
                    l.keyword_normalized,
                    l.content_id

                FROM
                    dictionary_v2.book_keyword_expansion_decision_v1 l

                JOIN
                    dictionary_v2.book_term_expansion_role_v1 r

                    USING (keyword_normalized)

                JOIN public.content c
                    USING (content_id)

                WHERE l.is_unmatched

                  AND l.decision = 'KEEP_CANDIDATE'

                  AND l.expansion_rule_version = %s

                  AND r.embedding_eligible IS TRUE

                  AND r.role_rule_version = %s

                  AND c.content_type = 'book'

                  AND c.merge_status = 'ACTIVE'
            """, (
                EXPANSION_VERSION,
                ROLE_VERSION,
            ))

            for label, content_id in cur:

                if label not in new:
                    raise ValueError(
                        f"신규 후보 입력 누락: {label}"
                    )

                cid = new[label]["node_id"]

                works[cid].add(content_id)

    if population <= 0:
        raise ValueError("도서 모집단 없음")

    for label, node in new.items():

        actual_df = len(
            works[node["node_id"]]
        )

        if actual_df != node["retained_df"]:

            raise ValueError(
                f"DF 불일치: {label} "
                f"{actual_df} != "
                f"{node['retained_df']}"
            )

    print("\n=== 공동 출현 입력 ===")

    print("도서 모집단:", population)

    print(
        "기존 개념 보유 도서 관계:",
        sum(
            len(works.get(cid, ()))
            for cid in existing
        )
    )

    print(
        "신규 개념 보유 도서 관계:",
        sum(
            len(works.get(n["node_id"], ()))
            for n in new.values()
        )
    )

    print("신규 DF 정합성: PASS")

    return works, population


# =====================================================
# 3. 방향성 후보를 고유 개념 쌍으로 변환
# =====================================================

def build_pairs(nodes, indices, similarities):

    pairs = {}

    counts = Counter()

    for i, source in enumerate(nodes):

        for pos in range(TOP_K):

            j = int(indices[i, pos])

            target = nodes[j]

            if (
                source["node_type"] == "EXISTING"
                and target["node_type"] == "EXISTING"
            ):
                continue

            a, b = sorted((i, j))

            key = (a, b)

            score = float(
                similarities[i, pos]
            )

            if key not in pairs:

                pairs[key] = [
                    None,
                    None,
                    score,
                ]

            item = pairs[key]

            direction = 0 if i == a else 1

            if item[direction] is not None:
                raise ValueError("방향성 후보 중복")

            item[direction] = pos + 1

            item[2] = max(
                item[2],
                score
            )

            counts["directed"] += 1

    expected_directed = sum(
        int(v[0] is not None)
        + int(v[1] is not None)
        for v in pairs.values()
    )

    if expected_directed != counts["directed"]:
        raise ValueError("방향성 근거 유실")

    print(
        "\n고유 신규 관련 후보:",
        len(pairs)
    )

    return pairs


# =====================================================
# 4. 문자 유형 및 표기 관계
# =====================================================

def script_type(label):

    hangul = bool(
        re.search(r"[가-힣]", label)
    )

    latin = bool(
        re.search(r"[A-Za-z]", label)
    )

    if hangul and latin:
        return "MIXED"

    if hangul:
        return "HANGUL"

    if latin:
        return "LATIN"

    return "OTHER"


def compact(label):

    return re.sub(
        r"\s+",
        "",
        label.casefold()
    )


def lexical_relation(a, b):

    a = compact(a)
    b = compact(b)

    if not a or not b:
        return "OTHER"

    if a == b:
        return "NORMALIZED_EXACT"

    if a in b or b in a:
        return "CONTAINMENT"

    if a[0] == b[0]:
        return "PREFIX_SHARED"

    if set(a) & set(b):
        return "CHAR_OVERLAP"

    return "NO_CHAR_OVERLAP"


def compound_hint(a, b, vocabulary):

    sa = script_type(a)
    sb = script_type(b)

    # 한글 합성어: 앞뒤 표현 모두
    # 사전에 있으며 각각 2글자 이상

    if sa == sb == "HANGUL":

        x, y = sorted(
            (compact(a), compact(b)),
            key=len
        )

        if not y.endswith(x):
            return False

        modifier = y[:-len(x)]

        return (
            len(x) >= 2
            and len(modifier) >= 2
            and modifier in vocabulary
            and x in vocabulary
        )

    # 영문은 단어 경계에서만 비교

    if sa == sb == "LATIN":

        x, y = sorted(
            (
                a.casefold().split(),
                b.casefold().split(),
            ),
            key=len,
        )

        if len(y) <= len(x):
            return False

        if y[-len(x):] != x:
            return False

        modifier = "".join(
            y[:-len(x)]
        )

        head = "".join(x)

        return (
            len(modifier) >= 2
            and len(head) >= 2
            and modifier in vocabulary
            and head in vocabulary
        )

    return False


# =====================================================
# 5. 관계별 근거 계산
# =====================================================

def build_feature(
    a,
    b,
    ranks,
    works,
    population,
    vocabulary,
):

    rank_ab, rank_ba, similarity = ranks

    wa = works.get(
        a["node_id"],
        set()
    )

    wb = works.get(
        b["node_id"],
        set()
    )

    df_a = len(wa)
    df_b = len(wb)

    # 전체 작품 쌍을 생성하지 않고
    # 임베딩 후보 관계에 대해서만 교집합 계산

    co = len(wa & wb)

    dice = (
        2 * co / (df_a + df_b)
        if df_a + df_b > 0
        else None
    )

    lift = (
        co * population / (df_a * df_b)
        if df_a > 0 and df_b > 0
        else None
    )

    has_co = co >= MIN_CO_WORKS

    strong_co = (
        has_co
        and dice is not None
        and lift is not None
        and dice >= MIN_DICE
        and lift >= MIN_LIFT
    )

    mutual = (
        rank_ab is not None
        and rank_ba is not None
    )

    good_rank = min(
        r for r in (rank_ab, rank_ba)
        if r is not None
    )

    mutual_rank = (
        max(rank_ab, rank_ba)
        if mutual
        else None
    )

    mutual_top3 = (
        mutual
        and mutual_rank <= STRONG_RANK
    )

    lang_a = script_type(a["label"])
    lang_b = script_type(b["label"])

    cross_script = (
        {lang_a, lang_b}
        == {"HANGUL", "LATIN"}
    )

    lexical = lexical_relation(
        a["label"],
        b["label"]
    )

    compound = compound_hint(
        a["label"],
        b["label"],
        vocabulary,
    )

    general_role_candidate = (
        a["role_hint"] in {
            "TOPIC", "UNKNOWN"
        }
        and b["role_hint"] in {
            "TOPIC", "UNKNOWN"
        }
    )

    scope = (
        "OLD_NEW"
        if a["node_type"] != b["node_type"]
        else "NEW_NEW"
    )

    # CE 입력 근거.
    # 하나의 관계가 여러 근거를 가질 수 있음.

    reasons = []

    if has_co:
        reasons.append("CO_OCCURRENCE")

    if cross_script and mutual:
        reasons.append("CROSS_SCRIPT_MUTUAL")

    if cross_script and good_rank <= 3:
        reasons.append("CROSS_SCRIPT_TOP3")

    if mutual_top3:
        reasons.append("MUTUAL_TOP3")

    ce_eligible = (
        general_role_candidate
        and bool(reasons)
    )

    return {

        "concept_a": a["node_id"],
        "concept_b": b["node_id"],

        "label_a": a["label"],
        "label_b": b["label"],

        "role_a": a["role_hint"],
        "role_b": b["role_hint"],

        "node_type_a": a["node_type"],
        "node_type_b": b["node_type"],

        "pair_scope": scope,

        "rank_ab": rank_ab,
        "rank_ba": rank_ba,

        "good_rank": good_rank,
        "mutual_rank": mutual_rank,

        "max_similarity": similarity,

        "mutual": int(mutual),

        "mutual_top3": int(mutual_top3),

        "script_a": lang_a,
        "script_b": lang_b,

        "cross_script": int(cross_script),

        "lexical_relation": lexical,

        "compound_hint": int(compound),

        "lexical_short_term_risk": int(
            bool(a["lexical_short_term_risk"])
            or bool(b["lexical_short_term_risk"])
        ),

        "book_df_a": df_a,
        "book_df_b": df_b,

        "book_population": population,

        "co_occurrence_works": co,

        "dice": dice,
        "lift": lift,

        "has_co_occurrence": int(has_co),

        "strong_co_occurrence": int(strong_co),

        "general_role_candidate": int(
            general_role_candidate
        ),

        "ce_eligible": int(ce_eligible),

        "ce_reasons": "|".join(reasons),

        "relation_status": "PROPOSED",

        "relation_accepted": 0,

        "graph_export_eligible": 0,

        "rule_version": RULE_VERSION,
    }


# =====================================================
# 6. 전체 실행
# =====================================================

def main():

    nodes, indices, similarities = load_inputs()

    works, population = load_book_associations(
        nodes
    )

    pairs = build_pairs(
        nodes,
        indices,
        similarities
    )

    vocabulary = {
        compact(n["label"])
        for n in nodes
    }

    OUTPUT_DIR.mkdir(
        parents=True,
        exist_ok=False
    )

    counts = Counter()

    by_scope = defaultdict(Counter)

    ce_reasons = Counter()

    example_rows = []

    examples = {
        "전체주의",
        "공진화",
        "스토아",
        "스토아철학",
        "인지혁명",
        "농업혁명",
        "과학혁명",
        "양자컴퓨터",
        "자유무역",
    }

    all_path = (
        OUTPUT_DIR
        / "relation_features.csv"
    )

    ce_path = (
        OUTPUT_DIR
        / "cross_encoder_candidates.csv"
    )

    with (
        all_path.open(
            "w",
            encoding="utf-8",
            newline=""
        ) as all_file,

        ce_path.open(
            "w",
            encoding="utf-8",
            newline=""
        ) as ce_file,
    ):

        all_writer = None
        ce_writer = None

        for no, ((i, j), ranks) in enumerate(
            pairs.items(),
            start=1
        ):

            row = build_feature(

                nodes[i],
                nodes[j],

                ranks,

                works,
                population,

                vocabulary,
            )

            if all_writer is None:

                columns = list(row)

                all_writer = csv.DictWriter(
                    all_file,
                    fieldnames=columns,
                )

                ce_writer = csv.DictWriter(
                    ce_file,
                    fieldnames=columns,
                )

                all_writer.writeheader()
                ce_writer.writeheader()

            all_writer.writerow(row)

            counts["all_pairs"] += 1

            scope = by_scope[
                row["pair_scope"]
            ]

            scope["all_pairs"] += 1

            for name in [
                "mutual",
                "mutual_top3",
                "has_co_occurrence",
                "strong_co_occurrence",
                "compound_hint",
                "cross_script",
                "general_role_candidate",
                "ce_eligible",
            ]:

                counts[name] += row[name]
                scope[name] += row[name]

            if row["ce_eligible"]:

                ce_writer.writerow(row)

                for reason in row[
                    "ce_reasons"
                ].split("|"):

                    ce_reasons[reason] += 1

            if (
                row["label_a"] in examples
                or row["label_b"] in examples
            ):
                example_rows.append(row)

            if no % 100000 == 0:
                print(
                    f"관계 특징: "
                    f"{no:,}/{len(pairs):,}",
                    flush=True,
                )

    if counts["all_pairs"] != len(pairs):
        raise ValueError("후보 유실")

    print("\n=== 전체 관계 특징 ===")

    for key, value in counts.items():
        print(f"{key}: {value:,}")

    print("\n=== 관계 범위별 통계 ===")

    for name, values in sorted(
        by_scope.items()
    ):

        print(name)

        for key, value in values.items():
            print(f"  {key}: {value:,}")

    print("\n=== CE 후보 선정 근거 ===")

    for key, value in ce_reasons.items():
        print(f"{key}: {value:,}")

    print("\n=== 대표 개념 관계 ===")

    for label in sorted(examples):

        rows = [

            r for r in example_rows

            if label in {
                r["label_a"],
                r["label_b"],
            }
        ]

        rows.sort(
            key=lambda r: (
                -r["co_occurrence_works"],
                r["good_rank"],
                -r["max_similarity"],
            )
        )

        print(f"\n[{label}]")

        for r in rows[:10]:

            other = (
                r["label_b"]
                if r["label_a"] == label
                else r["label_a"]
            )

            print(

                f"{other:20s} | "

                f"sim={r['max_similarity']:.4f} | "

                f"rank={r['rank_ab']}/"
                f"{r['rank_ba']} | "

                f"co={r['co_occurrence_works']} | "

                f"CE={r['ce_eligible']} | "

                f"{r['ce_reasons']}"
            )

    manifest = {

        "run_id": RUN_ID,

        "status": "COMPLETE",

        "rule_version": RULE_VERSION,

        "book_population": population,

        "policy": {

            "min_co_works": MIN_CO_WORKS,

            "min_dice": MIN_DICE,

            "min_lift": MIN_LIFT,

            "top_k": TOP_K,

            "strong_rank": STRONG_RANK,

        },

        "counts": dict(counts),

        "scope_counts": {
            key: dict(value)
            for key, value
            in by_scope.items()
        },

        "ce_reason_counts": dict(ce_reasons),

        "input_artifacts": {

            name: sha256_file(
                INPUT_DIR / name
            )

            for name in [
                "manifest.json",
                "nodes.jsonl",
                "combined_neighbors.npz",
            ]
        },

        "artifacts": {

            name: sha256_file(
                OUTPUT_DIR / name
            )

            for name in [
                "relation_features.csv",
                "cross_encoder_candidates.csv",
            ]
        },

        "relation_accepted": False,

        "database_modified": False,
    }

    with (
        OUTPUT_DIR / "manifest.json"
    ).open(
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            manifest,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print("\n=== STEP 08_9_1 완료 ===")

    print("전체 후보:", counts["all_pairs"])

    print("CE 평가 대상:", counts["ce_eligible"])

    print("출력 경로:", OUTPUT_DIR)


if __name__ == "__main__":

    main()