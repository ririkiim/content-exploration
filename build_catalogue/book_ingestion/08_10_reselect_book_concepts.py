import csv
import hashlib
import json
import os
import re
import unicodedata

from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from dotenv import load_dotenv


# =====================================================
# 01. 실행 설정
# =====================================================

BASE = Path(__file__).resolve().parent
ROOT = BASE.parents[1]

load_dotenv(ROOT / ".env")

DB_URL = os.environ["DATABASE_URL"]

RUN_ID = "20261128T012655035422Z"

JINA_DIR = (
    BASE / "results"
    / "08_8_jina_expansion"
    / RUN_ID
)

RELATION_DIR = (
    BASE / "results"
    / "08_9_relation_selection"
    / RUN_ID
)

OUTPUT_DIR = (
    BASE / "results"
    / "08_10_concept_selection_v2"
    / RUN_ID
)

RULE_VERSION = "book-concept-reselection-v2"

RELATION_POLICY = "book-relation-final-filter-v1"

ROLE_VERSION = "book-expansion-role-v1"

EXPANSION_VERSION = "book-expansion-decision-v1"

MAX_TOPICS = 10

BROAD_THRESHOLD = 0.05

BOOK_META = {
    "출판사",
    "수상",
    "문학상",
    "노벨문학상",
    "번역가",
    "번역",
    "집필",
    "마감",
    "박사",
    "진학",
    "이름",
}

PARTICLES = (
    "으로부터",
    "에서부터",
    "으로서",
    "으로써",
    "이자",
    "에게",
    "에서",
    "으로",
    "까지",
    "부터",
    "처럼",
    "보다",
    "이라",
    "이며",
    "이고",
    "을",
    "를",
    "이",
    "가",
    "은",
    "는",
    "에",
    "의",
)


# =====================================================
# 02. 공통 함수
# =====================================================

def normalize(text):

    text = unicodedata.normalize(
        "NFKC",
        str(text or ""),
    ).casefold()

    return re.sub(
        r"\s+",
        " ",
        text,
    ).strip()


def compact(text):

    return normalize(text).replace(" ", "")


def sha256_file(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for block in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            h.update(block)

    return h.hexdigest()


def read_csv(path):

    with path.open(
        encoding="utf-8",
        newline="",
    ) as f:

        return list(csv.DictReader(f))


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


def write_json(path, data):

    with path.open(
        "w",
        encoding="utf-8",
    ) as f:

        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
        )


# =====================================================
# 03. 08_8 및 08_9_3 결과 검증
# =====================================================

def load_inputs():

    relation_manifest = json.loads(
        (RELATION_DIR / "manifest.json")
        .read_text(encoding="utf-8")
    )

    assert relation_manifest["status"] == "COMPLETE"

    assert relation_manifest["run_id"] == RUN_ID

    assert (
        relation_manifest["rule_version"]
        == "book-relation-selection-v1"
    )

    for name, expected in (
        relation_manifest["artifacts"].items()
    ):

        assert (
            sha256_file(RELATION_DIR / name)
            == expected
        ), name

    relations = read_csv(
        RELATION_DIR / "selected_relations.csv"
    )

    assert len(relations) == 4551

    assert all(
        r["selection_decision"]
        == "SELECTED_PROVISIONAL"
        for r in relations
    )

    assert all(
        r["relation_accepted"] == "0"
        and r["graph_export_eligible"] == "0"
        for r in relations
    )

    pair_keys = {
        tuple(sorted((
            r["concept_a"],
            r["concept_b"],
        )))
        for r in relations
    }

    assert len(pair_keys) == len(relations)

    jina_manifest = json.loads(
        (JINA_DIR / "manifest.json")
        .read_text(encoding="utf-8")
    )

    assert jina_manifest["status"] == "COMPLETE"

    assert jina_manifest["run_id"] == RUN_ID

    assert (
        sha256_file(JINA_DIR / "nodes.jsonl")
        == jina_manifest["artifacts"]["nodes.jsonl"]
    )

    with (JINA_DIR / "nodes.jsonl").open(
        encoding="utf-8",
    ) as f:

        nodes = [
            json.loads(line)
            for line in f
            if line.strip()
        ]

    node_map = {
        n["node_id"]: n
        for n in nodes
    }

    assert len(nodes) == 37546
    assert len(node_map) == len(nodes)

    initial_supported = set()

    for relation in relations:

        for side in ("a", "b"):

            nid = relation[f"concept_{side}"]

            node = node_map[nid]

            assert (
                node["label"]
                == relation[f"label_{side}"]
            )

            if node["node_type"] == "BOOK_CANDIDATE":

                initial_supported.add(nid)

    assert len(initial_supported) == 3557

    print("08_8 입력 검증: PASS")
    print("08_9_3 입력 검증: PASS")

    return node_map, relations


# =====================================================
# 04. 도서 메타 및 구조적 위험
# =====================================================

def book_meta_risk(label):

    key = compact(label)

    return (
        key in BOOK_META
        or key.endswith("문학상")
    )


def publisher_risk(label, publishers):

    label = normalize(label)

    words = label.split()

    for i in range(1, len(words) + 1):

        prefix = " ".join(words[:i])

        if len(compact(prefix)) < 3:
            continue

        if prefix in publishers:
            return True

    return False


def structural_risk(label, vocabulary):

    label = normalize(label)

    key = compact(label)

    # 하이픈으로 시작하는 잘린 표현

    if re.match(r"^[-–—]", label):

        return "LEADING_HYPHEN"

    # 숫자만 있는 표현

    if re.fullmatch(
        r"[\d\s.,:/-]+",
        label,
    ):

        return "NUMERIC_ONLY"

    # 11화, 3회, 제2편 등의 회차 표현

    if re.fullmatch(
        r"(?:제)?\d+(?:화|회|편|권|장|절|부|교시|쪽|페이지)",
        key,
    ):

        return "NUMBERED_UNIT"

    # q12, q8 등의 문항 번호

    if re.fullmatch(
        r"q\d+",
        key,
    ):

        return "QUESTION_NUMBER"

    # chapter12, part3 등

    if re.fullmatch(
        r"(?:chapter|part|section|volume|vol|lesson|unit)\d+",
        key,
    ):

        return "NUMBERED_ENGLISH_UNIT"

    # 공통국어1 등
    # 숫자를 제거한 한글 표현이 존재할 때만
    # 시리즈 번호 가능성 표시

    match = re.fullmatch(
        r"([가-힣]{2,})(\d+)",
        key,
    )

    if (
        match
        and match.group(1) in vocabulary
    ):

        return "POSSIBLE_SERIES_NUMBER"

    return None


# =====================================================
# 05. 조사 결합 표현 검사
#
# 조사 제거 결과를 자동 매핑하지 않는다.
# =====================================================

def particle_variant(label, vocabulary):

    key = compact(label)

    if not re.fullmatch(
        r"[가-힣]+",
        key,
    ):

        return None

    for suffix in PARTICLES:

        if not key.endswith(suffix):
            continue

        stem = key[:-len(suffix)]

        if len(stem) < 2:
            continue

        if stem in vocabulary:

            return {
                "stem": stem,
                "particle": suffix,
            }

    return None


# =====================================================
# 06. 전체 노드 위험 특징 생성
# =====================================================

def build_node_features(node_map, publishers):

    vocabulary = {
        compact(n["label"])
        for n in node_map.values()
    }

    normalized_groups = defaultdict(set)

    for node in node_map.values():

        normalized_groups[
            compact(node["label"])
        ].add(node["node_id"])

    features = {}

    for nid, node in node_map.items():

        label = node["label"]

        is_new = (
            node["node_type"]
            == "BOOK_CANDIDATE"
        )

        structural = None
        particle = None
        pub_risk = False

        if is_new:

            structural = structural_risk(
                label,
                vocabulary,
            )

            particle = particle_variant(
                label,
                vocabulary,
            )

            pub_risk = publisher_risk(
                label,
                publishers,
            )

        collision = (

            is_new

            and len(
                normalized_groups[compact(label)]
            ) > 1
        )

        long_phrase = (

            is_new

            and len(normalize(label).split()) >= 3
        )

        features[nid] = {

            "book_meta_risk":
                int(book_meta_risk(label)),

            "publisher_expression_risk":
                int(pub_risk),

            "structural_risk":
                int(structural is not None),

            "structural_risk_type":
                structural or "",

            "particle_variant_risk":
                int(particle is not None),

            "particle_base_candidate": (
                particle["stem"]
                if particle else ""
            ),

            "particle_suffix": (
                particle["particle"]
                if particle else ""
            ),

            "long_phrase_risk":
                int(long_phrase),

            "normalized_collision_risk":
                int(collision),
        }

    return features, vocabulary


def concept_risk_decision(feature):

    if feature["book_meta_risk"]:

        return "HOLD_BOOK_META"

    if feature["publisher_expression_risk"]:

        return "HOLD_PUBLISHER_EXPRESSION"

    if feature["structural_risk"]:

        return "HOLD_STRUCTURAL_RISK"

    if feature["particle_variant_risk"]:

        return "HOLD_PARTICLE_VARIANT"

    if feature["normalized_collision_risk"]:

        return "HOLD_NORMALIZED_COLLISION"

    return None


# =====================================================
# 07. 작품-개념 연결 근거 통합
# =====================================================

def add_link(
    links,
    content_id,
    node_id,
    keyword_id,
    weight,
    isbns,
    source,
):

    key = (content_id, node_id)

    if key not in links:

        links[key] = {

            "weight": None,
            "keyword_ids": set(),
            "isbns": set(),
            "sources": set(),
        }

    item = links[key]

    if weight is not None:

        weight = float(weight)

        if (
            item["weight"] is None
            or weight > item["weight"]
        ):

            item["weight"] = weight

    item["keyword_ids"].add(keyword_id)

    item["isbns"].update(isbns or [])

    item["sources"].add(source)


# =====================================================
# 08. DB 읽기 및 기존 개념 관계 구축
# =====================================================

def load_database(node_map):

    links = {}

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

            # 기존 개념 스냅샷 확인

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

            actual = {

                cid: (label, role)

                for cid, label, role in cur
            }

            expected = {

                nid: (
                    n["label"],
                    n["role_hint"],
                )

                for nid, n in node_map.items()

                if n["node_type"] == "EXISTING"
            }

            assert actual == expected

            # 전체 키워드 분석 모집단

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

            assert population == 19248

            # 이전 작품-개념 선정 결과

            cur.execute("""
                SELECT content_id, concept_id

                FROM
                    dictionary_v2.book_concept_selection_v2

                WHERE decision = 'SELECTED'

                  AND rule_version =
                      'book-concept-selection-v2'
            """)

            previous_selected = set(cur.fetchall())

            assert len(previous_selected) == 181904

            # 출판사 목록

            cur.execute("""
                SELECT DISTINCT b.publisher

                FROM public.book_edition b

                JOIN public.content c
                    USING (content_id)

                WHERE c.content_type = 'book'

                  AND c.merge_status = 'ACTIVE'

                  AND b.publisher IS NOT NULL
            """)

            publishers = {

                normalize(row[0])

                for row in cur

                if row[0]
            }

            # 전체 확장 후보

            cur.execute("""
                SELECT
                    keyword_normalized,
                    role_hint,
                    processing_queue,
                    retained_df,
                    retained_links,
                    candidate_concept_ids,
                    embedding_eligible

                FROM
                    dictionary_v2.book_term_expansion_role_v1

                WHERE role_rule_version = %s

                ORDER BY keyword_normalized COLLATE "C"
            """, (ROLE_VERSION,))

            role_rows = cur.fetchall()

            assert len(role_rows) == 128086

            # 임베딩 대상의 역할 및 DF 검증

            expected_new = {

                n["label"]: (
                    n["role_hint"],
                    n["retained_df"],
                )

                for n in node_map.values()

                if n["node_type"] == "BOOK_CANDIDATE"
            }

            actual_new = {

                row[0]: (
                    row[1],
                    int(row[3]),
                )

                for row in role_rows

                if row[6]
            }

            assert actual_new == expected_new

            # 기존 정확 매핑 관계
            # 08_6_3 후속 정제 결과 반영

            cur.execute("""
                SELECT
                    d.content_id,
                    d.concept_id,
                    l.keyword_id,
                    l.source_weight,
                    e.item->'source_isbns'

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

                  AND d.rule_version =
                      'book-concept-selection-v1'

                  AND c.content_type = 'book'

                  AND c.merge_status = 'ACTIVE'
            """, (EXPANSION_VERSION,))

            for cid, nid, kid, weight, isbns in cur:

                assert nid in node_map

                add_link(
                    links,
                    cid,
                    nid,
                    kid,
                    weight,
                    isbns,
                    "EXISTING_EXACT",
                )

            assert len(links) == 372106

            print(
                "기존 정제 작품-개념 관계:",
                len(links),
            )

            # P0 및 P1 신규 연결에 필요한 원본 근거
            # P2 등 보류 후보의 관계는 가져오지 않는다.

            cur.execute("""
                SELECT
                    l.content_id,
                    l.keyword_normalized,
                    l.keyword_id,
                    l.source_weight,
                    u.source_isbns

                FROM
                    dictionary_v2.book_keyword_expansion_decision_v1 l

                JOIN
                    dictionary_v2.book_unmatched_term_v1 u

                    ON u.keyword_id = l.keyword_id

                   AND u.content_id = l.content_id

                JOIN
                    dictionary_v2.book_term_expansion_role_v1 r

                    ON r.keyword_normalized =
                       l.keyword_normalized

                JOIN public.content c

                    ON c.content_id = l.content_id

                WHERE l.is_unmatched

                  AND l.decision = 'KEEP_CANDIDATE'

                  AND l.expansion_rule_version = %s

                  AND u.status = 'UNMATCHED'

                  AND u.rule_version =
                      'book-concept-selection-v1'

                  AND r.role_rule_version = %s

                  AND (
                      r.embedding_eligible IS TRUE

                      OR r.processing_queue =
                         'EXISTING_MAPPING_CANDIDATE'
                  )

                  AND c.content_type = 'book'

                  AND c.merge_status = 'ACTIVE'
            """, (
                EXPANSION_VERSION,
                ROLE_VERSION,
            ))

            extra_rows = cur.fetchall()

    print("DB 입력 검증: PASS")

    return {

        "population": population,

        "previous_selected":
            previous_selected,

        "publishers": publishers,

        "role_rows": role_rows,

        "links": links,

        "extra_rows": extra_rows,
    }


# =====================================================
# 09. P0 기존 개념 표기 매핑
#
# BROAD 재계산 전에 P0 반영
# =====================================================

def build_p0_mapping(role_rows, node_map):

    mapping = {}

    for (
        label,
        role,
        queue,
        retained_df,
        retained_links,
        candidate_ids,
        embedding_eligible,
    ) in role_rows:

        if queue != "EXISTING_MAPPING_CANDIDATE":

            continue

        ids = candidate_ids or []

        assert len(ids) == 1

        target = node_map[ids[0]]

        assert target["node_type"] == "EXISTING"

        assert target["role_hint"] == role

        if role != "TOPIC":
            continue

        if book_meta_risk(target["label"]):
            continue

        mapping[label] = (
            ids[0],
            int(retained_df),
        )

    return mapping


def apply_extra_links(
    links,
    extra_rows,
    mapping,
    source,
):

    matched_works = defaultdict(set)

    count = 0

    for cid, label, kid, weight, isbns in extra_rows:

        if label not in mapping:
            continue

        target_id, expected_df = mapping[label]

        add_link(
            links,
            cid,
            target_id,
            kid,
            weight,
            isbns,
            source,
        )

        matched_works[label].add(cid)

        count += 1

    for label, (_, expected_df) in mapping.items():

        actual = len(matched_works[label])

        assert actual == expected_df, (
            label,
            actual,
            expected_df,
        )

    return count


# =====================================================
# 10. 실제 도서 DF 및 BROAD 계산
# =====================================================

def calculate_df(links):

    return Counter(
        nid
        for _, nid in links
    )


def find_broad_concepts(df, population):

    return {

        nid

        for nid, count in df.items()

        if count / population >= BROAD_THRESHOLD
    }


# =====================================================
# 11. 합성어 기반 BROADER 후보
#
# narrower -> broader 방향만 기록
# 확정 계층 관계가 아니다.
# =====================================================

def hierarchy_candidate(a, b, vocabulary):

    label_a = normalize(a["label"])
    label_b = normalize(b["label"])

    # 한국어 합성어

    if (
        re.fullmatch(r"[가-힣 ]+", label_a)

        and re.fullmatch(r"[가-힣 ]+", label_b)
    ):

        nodes = sorted(
            (a, b),
            key=lambda n: len(compact(n["label"])),
        )

        broader, narrower = nodes

        head = compact(broader["label"])

        full = compact(narrower["label"])

        if len(full) <= len(head):
            return None

        if not full.endswith(head):
            return None

        modifier = full[:-len(head)]

        if (

            len(head) >= 2

            and len(modifier) >= 2

            and head in vocabulary

            and modifier in vocabulary
        ):

            return {

                "narrower_node_id":
                    narrower["node_id"],

                "broader_node_id":
                    broader["node_id"],

                "hierarchy_modifier":
                    modifier,

                "hierarchy_head":
                    head,

                "hierarchy_basis":
                    "HANGUL_COMPOUND_SUFFIX",
            }

    # 영어 합성어
    # 공백으로 구분되는 단어 단위만 허용

    if (
        re.fullmatch(
            r"[a-z]+(?: [a-z]+)*",
            label_a,
        )

        and re.fullmatch(
            r"[a-z]+(?: [a-z]+)*",
            label_b,
        )
    ):

        nodes = sorted(
            (a, b),
            key=lambda n: len(
                normalize(n["label"]).split()
            ),
        )

        broader, narrower = nodes

        head_words = normalize(
            broader["label"]
        ).split()

        full_words = normalize(
            narrower["label"]
        ).split()

        if len(full_words) <= len(head_words):

            return None

        if full_words[-len(head_words):] != head_words:

            return None

        modifier = "".join(
            full_words[:-len(head_words)]
        )

        head = "".join(head_words)

        if (

            len(head) >= 2

            and len(modifier) >= 2

            and head in vocabulary

            and modifier in vocabulary
        ):

            return {

                "narrower_node_id":
                    narrower["node_id"],

                "broader_node_id":
                    broader["node_id"],

                "hierarchy_modifier":
                    modifier,

                "hierarchy_head":
                    head,

                "hierarchy_basis":
                    "LATIN_WORD_SUFFIX",
            }

    return None


# =====================================================
# 12. 최종 의미 관계 위험 검사
#
# 08_9_3 선정 결과는 변경하지 않는다.
# =====================================================

def filter_relations(
    relations,
    node_map,
    features,
    broad,
    df,
    population,
):

    plans = []

    counts = Counter()

    supported = set()

    relation_degree = Counter()

    # 위험이 없는 주제 표현을 합성어 사전으로 사용

    hierarchy_vocabulary = {

        compact(node["label"])

        for nid, node in node_map.items()

        if node["role_hint"] in {
            "TOPIC",
            "UNKNOWN",
        }

        and concept_risk_decision(
            features[nid]
        ) is None
    }

    for source in relations:

        row = dict(source)

        aid = row["concept_a"]
        bid = row["concept_b"]

        a = node_map[aid]
        b = node_map[bid]

        fa = features[aid]
        fb = features[bid]

        risk_a = concept_risk_decision(fa)
        risk_b = concept_risk_decision(fb)

        broad_a = aid in broad
        broad_b = bid in broad

        long_phrase = bool(

            fa["long_phrase_risk"]

            or fb["long_phrase_risk"]
        )

        hierarchy = None

        if risk_a or risk_b:

            decision = risk_a or risk_b

        elif long_phrase:

            decision = "HOLD_RELATION_LONG_PHRASE"

        elif (

            a["role_hint"]
            not in {"TOPIC", "UNKNOWN"}

            or b["role_hint"]
            not in {"TOPIC", "UNKNOWN"}
        ):

            decision = "HOLD_ROLE"

        else:

            hierarchy = hierarchy_candidate(
                a,
                b,
                hierarchy_vocabulary,
            )

            if broad_a or broad_b:

                if hierarchy:

                    decision = (
                        "HOLD_BROAD_HIERARCHY_CANDIDATE"
                    )

                else:

                    decision = (
                        "HOLD_BROAD_GENERAL_RELATION"
                    )

            else:

                decision = (
                    "PASS_GENERAL_PROVISIONAL"
                )

        passed = (

            decision
            == "PASS_GENERAL_PROVISIONAL"
        )

        if passed:

            for node in (a, b):

                if (
                    node["node_type"]
                    == "BOOK_CANDIDATE"
                ):

                    nid = node["node_id"]

                    supported.add(nid)

                    relation_degree[nid] += 1

        row.update({

            "final_filter_decision":
                decision,

            "final_filter_rule_version":
                RELATION_POLICY,

            "endpoint_risk_a":
                risk_a or "",

            "endpoint_risk_b":
                risk_b or "",

            "book_df_ratio_a":
                df.get(aid, 0) / population,

            "book_df_ratio_b":
                df.get(bid, 0) / population,

            "broad_endpoint_a":
                int(broad_a),

            "broad_endpoint_b":
                int(broad_b),

            "relation_long_phrase_risk":
                int(long_phrase),

            "general_relation_pass":
                int(passed),

            "hierarchy_candidate":
                int(hierarchy is not None),

            "hierarchy_candidate_type": (
                "BROADER"
                if hierarchy else ""
            ),

            "narrower_node_id": "",

            "broader_node_id": "",

            "hierarchy_modifier": "",

            "hierarchy_head": "",

            "hierarchy_basis": "",

            "hierarchy_relation_status": (
                "PROVISIONAL"
                if hierarchy else ""
            ),

            "hierarchy_relation_accepted": 0,

            "hierarchy_graph_export_eligible": 0,

            "relation_accepted": 0,

            "graph_export_eligible": 0,
        })

        if hierarchy:

            row.update(hierarchy)

        plans.append(row)

        counts[decision] += 1

    assert len(plans) == len(relations)

    assert sum(counts.values()) == len(relations)

    print("\n=== 최종 의미 관계 위험 검사 ===")

    for name, count in counts.most_common():

        print(f"{name}: {count:,}")

    print(
        "BROADER 후보:",
        sum(r["hierarchy_candidate"] for r in plans),
    )

    return plans, supported, relation_degree, counts


# =====================================================
# 13. 신규 개념 채택 결정
# =====================================================

def decide_concepts(
    role_rows,
    node_map,
    features,
    supported,
    relation_degree,
    p0_mapping,
):

    new_nodes = {

        n["label"]: n

        for n in node_map.values()

        if n["node_type"] == "BOOK_CANDIDATE"
    }

    decisions = []

    new_mapping = {}

    counts = Counter()

    for (
        label,
        role,
        queue,
        retained_df,
        retained_links,
        candidate_ids,
        embedding_eligible,
    ) in role_rows:

        node = new_nodes.get(label)

        nid = node["node_id"] if node else None

        selected = False

        target_id = None

        relation_supported = (
            nid in supported
        )

        feature = (

            features[nid]

            if nid else {

                "book_meta_risk":
                    int(book_meta_risk(label)),

                "publisher_expression_risk": 0,

                "structural_risk": 0,

                "structural_risk_type": "",

                "particle_variant_risk": 0,

                "particle_base_candidate": "",

                "particle_suffix": "",

                "long_phrase_risk": 0,

                "normalized_collision_risk": 0,
            }
        )

        if embedding_eligible:

            assert node is not None

            assert node["role_hint"] == role

            assert (
                node["retained_df"]
                == retained_df
            )

            risk = concept_risk_decision(feature)

            if risk:

                decision = risk

            elif relation_supported:

                decision = (
                    "SELECTED_RELATION_SUPPORTED"
                )

                selected = True

                target_id = nid

            elif role == "TOPIC":

                decision = "SELECTED_KDC_TOPIC"

                selected = True

                target_id = nid

            else:

                decision = (
                    "HOLD_INSUFFICIENT_EVIDENCE"
                )

            if selected:

                new_mapping[label] = (
                    target_id,
                    int(retained_df),
                )

        elif label in p0_mapping:

            decision = "SELECTED_EXISTING_MAPPING"

            selected = True

            target_id = p0_mapping[label][0]

        elif queue == "EXISTING_MAPPING_CANDIDATE":

            decision = "HOLD_NON_GENERAL_MAPPING"

        else:

            decision = queue

        counts[decision] += 1

        decisions.append({

            "keyword_normalized":
                label,

            "original_role_hint":
                role,

            "processing_queue":
                queue,

            "retained_df":
                int(retained_df),

            "retained_links":
                int(retained_links),

            "candidate_node_id":
                nid,

            "target_node_id":
                target_id,

            "selected_relation_degree":
                relation_degree.get(nid, 0),

            "relation_supported":
                int(relation_supported),

            **feature,

            "concept_decision":
                decision,

            "selected_for_next_stage":
                int(selected),

            "effective_role": (
                "TOPIC" if selected else ""
            ),

            "role_status":
                "PROVISIONAL",

            "selected_work_links":
                0,

            "service_eligible":
                0,

            "rule_version":
                RULE_VERSION,
        })

    assert len(decisions) == 128086

    print("\n=== 신규 개념 채택 결정 ===")

    for name, count in counts.most_common():

        print(f"{name}: {count:,}")

    return decisions, new_mapping, counts


# =====================================================
# 14. 작품별 개념 Top-10 재선별
# =====================================================

def rank_book_concepts(
    links,
    node_map,
    population,
):

    df = calculate_df(links)

    by_work = defaultdict(list)

    for (cid, nid), evidence in links.items():

        by_work[cid].append(
            (nid, evidence)
        )

    rows = []

    selected_keys = set()

    counts = Counter()

    for cid in sorted(by_work):

        eligible = []

        held = []

        for nid, evidence in by_work[cid]:

            node = node_map[nid]

            role = (

                node["role_hint"]

                if node["node_type"] == "EXISTING"

                else "TOPIC"
            )

            ratio = df[nid] / population

            if role != "TOPIC":

                decision = "HOLD_ROLE"

            elif book_meta_risk(node["label"]):

                decision = "HOLD_BOOK_META"

            elif ratio >= BROAD_THRESHOLD:

                decision = "HOLD_BROAD"

            else:

                decision = "TOPIC_CANDIDATE"

            row = {

                "content_id":
                    cid,

                "node_id":
                    nid,

                "concept_label":
                    node["label"],

                "node_type":
                    node["node_type"],

                "original_role_hint":
                    node["role_hint"],

                "effective_role":
                    role,

                "source_weight":
                    evidence["weight"],

                "isbn_count":
                    len(evidence["isbns"]),

                "keyword_count":
                    len(evidence["keyword_ids"]),

                "document_frequency":
                    df[nid],

                "df_ratio":
                    ratio,

                "topic_rank":
                    None,

                "decision":
                    decision,

                "keyword_ids":
                    json.dumps(
                        sorted(evidence["keyword_ids"])
                    ),

                "source_isbns":
                    json.dumps(
                        sorted(evidence["isbns"])
                    ),

                "sources":
                    "|".join(
                        sorted(evidence["sources"])
                    ),

                "relation_status":
                    "PROVISIONAL",

                "selected_for_next_stage":
                    0,

                "graph_export_eligible":
                    0,

                "rule_version":
                    RULE_VERSION,
            }

            if decision == "TOPIC_CANDIDATE":

                eligible.append(row)

            else:

                held.append(row)

        # 기존 08_3 순위 정책 유지

        eligible.sort(

            key=lambda r: (

                r["source_weight"] is None,

                -(r["source_weight"] or 0),

                -r["isbn_count"],

                r["document_frequency"],

                r["node_id"],
            )
        )

        for rank, row in enumerate(
            eligible,
            start=1,
        ):

            row["topic_rank"] = rank

            if rank <= MAX_TOPICS:

                row["decision"] = "SELECTED"

                row["selected_for_next_stage"] = 1

                selected_keys.add((
                    row["content_id"],
                    row["node_id"],
                ))

            else:

                row["decision"] = "HOLD_RANK"

        held.sort(
            key=lambda r: r["node_id"]
        )

        for row in eligible + held:

            counts[row["decision"]] += 1

            rows.append(row)

    assert len(rows) == len(links)

    selected_counts = Counter(

        cid for cid, _ in selected_keys
    )

    assert all(

        count <= MAX_TOPICS

        for count in selected_counts.values()
    )

    assert counts["SELECTED"] == len(selected_keys)

    print("\n=== 작품-개념 재선별 ===")

    for name, count in counts.most_common():

        print(f"{name}: {count:,}")

    return rows, selected_keys, counts, df


# =====================================================
# 15. 최종 의미 관계 통합 계획
# =====================================================

def finalize_relations(
    plans,
    active_new_nodes,
    node_map,
    broad,
):

    counts = Counter()

    general_relations = []

    hierarchy_relations = []

    for row in plans:

        aid = row["concept_a"]
        bid = row["concept_b"]

        endpoint_ok = all(

            node_map[nid]["node_type"] == "EXISTING"

            or nid in active_new_nodes

            for nid in (aid, bid)
        )

        broad_endpoint = (
            aid in broad or bid in broad
        )

        if not row["general_relation_pass"]:

            decision = row["final_filter_decision"]

        elif broad_endpoint:

            decision = "HOLD_BROAD_GENERAL_RELATION"

        elif not endpoint_ok:

            decision = "HOLD_INACTIVE_ENDPOINT"

        else:

            decision = "SELECTED_FOR_INTEGRATION"

        selected = (

            decision
            == "SELECTED_FOR_INTEGRATION"
        )

        row.update({

            "integration_decision":
                decision,

            "selected_for_integration":
                int(selected),

            "general_traversal_candidate":
                int(selected),

            "hierarchy_endpoints_active":
                int(
                    row["hierarchy_candidate"]
                    and endpoint_ok
                ),

            "relation_accepted": 0,

            "graph_export_eligible": 0,
        })

        counts[decision] += 1

        if selected:

            assert not broad_endpoint

            assert endpoint_ok

            row["proposed_relation_type"] = (
                "RELATED_CO_TOPIC"
            )

            general_relations.append(row)

        if row["hierarchy_candidate"]:

            # 별도 후보 파일
            # 일반 탐색용 관계 파일과 구분

            hierarchy_relations.append(row)

    assert len(plans) == 4551

    assert sum(counts.values()) == len(plans)

    print("\n=== 의미 관계 통합 결정 ===")

    for name, count in counts.most_common():

        print(f"{name}: {count:,}")

    return (
        general_relations,
        hierarchy_relations,
        counts,
    )


# =====================================================
# 16. 허브 통계
# =====================================================

def print_hubs(
    title,
    relations,
    node_map,
    df,
    population,
    features,
    broad,
):

    degree = Counter()

    for row in relations:

        degree[row["concept_a"]] += 1

        degree[row["concept_b"]] += 1

    print(f"\n=== {title} ===")

    output = []

    for nid, count in sorted(

        degree.items(),

        key=lambda item: (
            -item[1],
            item[0],
        ),
    )[:25]:

        node = node_map[nid]

        row = {

            "node_id":
                nid,

            "label":
                node["label"],

            "node_type":
                node["node_type"],

            "degree":
                count,

            "book_df":
                df.get(nid, 0),

            "book_df_ratio":
                df.get(nid, 0) / population,

            "broad":
                int(nid in broad),

            **features[nid],
        }

        output.append(row)

        print(

            f"{node['label']:24s} | "

            f"degree={count:3d} | "

            f"df={df.get(nid, 0):5d} | "

            f"broad={int(nid in broad)} | "

            f"risk={concept_risk_decision(features[nid])}"
        )

    return output


# =====================================================
# 17. 대표 관계 및 대표 개념 확인
# =====================================================

def print_examples(plans, book_rows):

    probes = [

        ("전체주의", "독재"),

        ("스토아철학", "철학"),

        ("양자컴퓨터", "양자역학"),

        ("양자컴퓨터", "양자"),

        ("자유무역", "무역"),

        ("과학혁명", "과학"),

        ("스토아", "스토아학파"),

        ("공진화", "공진"),
    ]

    lookup = {

        frozenset((
            r["label_a"],
            r["label_b"],
        )): r

        for r in plans
    }

    print("\n=== 대표 의미 관계 최종 확인 ===")

    for a, b in probes:

        row = lookup.get(
            frozenset((a, b))
        )

        if row is None:

            print(
                f"{a} ↔ {b} | "
                "08_9_3 미선정"
            )

            continue

        print(

            f"{a} ↔ {b} | "

            f"{row['integration_decision']} | "

            f"hierarchy={row['hierarchy_candidate']} | "

            f"broad={row['broad_endpoint_a']}/"
            f"{row['broad_endpoint_b']}"
        )

    examples = {

        "전체주의",
        "스토아",
        "스토아학파",
        "스토아철학",
        "농업혁명",
        "과학혁명",
        "인지혁명",
        "양자컴퓨터",
        "공진화",
        "자유무역",
        "11화",
        "동인문학상",
    }

    totals = Counter()

    selected = Counter()

    for row in book_rows:

        label = row["concept_label"]

        if label not in examples:
            continue

        if row["node_type"] != "BOOK_CANDIDATE":
            continue

        totals[label] += 1

        selected[label] += (
            row["selected_for_next_stage"]
        )

    print("\n=== 대표 신규 개념 작품 연결 ===")

    for label in sorted(examples):

        print(

            f"{label}: "

            f"후보={totals[label]} | "

            f"선정={selected[label]}"
        )


# =====================================================
# 18. 전체 실행
# =====================================================

def main():

    if OUTPUT_DIR.exists():

        raise RuntimeError(
            f"결과 폴더 존재: {OUTPUT_DIR}"
        )

    node_map, original_relations = load_inputs()

    db = load_database(node_map)

    population = db["population"]

    links = db["links"]

    features, vocabulary = build_node_features(

        node_map,

        db["publishers"],
    )

    # -------------------------------------------------
    # A. P0 매핑 반영
    # -------------------------------------------------

    p0_mapping = build_p0_mapping(

        db["role_rows"],

        node_map,
    )

    p0_links = apply_extra_links(

        links,

        db["extra_rows"],

        p0_mapping,

        "P0_EXISTING_MAPPING",
    )

    print("\n=== P0 매핑 ===")

    print("P0 개념:", len(p0_mapping))

    print("P0 키워드 연결 근거:", p0_links)

    # -------------------------------------------------
    # B. 기존 개념 BROAD 계산
    # -------------------------------------------------

    df = calculate_df(links)

    broad = find_broad_concepts(
        df,
        population,
    )

    print("\n=== BROAD 개념 ===")

    print("BROAD 개념 수:", len(broad))

    for nid in sorted(

        broad,

        key=lambda nid: (
            -df[nid],
            nid,
        ),

    )[:25]:

        print(

            f"{node_map[nid]['label']:20s} | "

            f"df={df[nid]} | "

            f"ratio={df[nid] / population:.4f}"
        )

    # -------------------------------------------------
    # C. 신규 의미 관계 최종 위험 검사
    # -------------------------------------------------

    (
        relation_plans,
        supported,
        relation_degree,
        relation_filter_counts,
    ) = filter_relations(

        original_relations,

        node_map,

        features,

        broad,

        df,

        population,
    )

    # -------------------------------------------------
    # D. 신규 개념 채택
    # -------------------------------------------------

    (
        concept_decisions,
        new_mapping,
        concept_counts,
    ) = decide_concepts(

        db["role_rows"],

        node_map,

        features,

        supported,

        relation_degree,

        p0_mapping,
    )

    # -------------------------------------------------
    # E. 신규 작품-개념 연결 반영
    # -------------------------------------------------

    new_links = apply_extra_links(

        links,

        db["extra_rows"],

        new_mapping,

        "NEW_BOOK_CONCEPT",
    )

    print("\n=== 통합 작품-개념 후보 ===")

    print("신규 개념:", len(new_mapping))

    print("신규 키워드 연결 근거:", new_links)

    print("통합 고유 관계:", len(links))

    # -------------------------------------------------
    # F. 작품별 개념 재선별
    # -------------------------------------------------

    (
        book_rows,
        selected_keys,
        link_counts,
        final_df,
    ) = rank_book_concepts(

        links,

        node_map,

        population,
    )

    final_broad = find_broad_concepts(

        final_df,

        population,
    )

    # 신규 후보 DF는 100 이하이므로
    # P0 반영 이후 BROAD 집합과 동일해야 함

    assert broad == final_broad

    selected_book_rows = [

        row

        for row in book_rows

        if row["selected_for_next_stage"]
    ]

    selected_node_counts = Counter(

        nid

        for _, nid in selected_keys
    )

    active_new_nodes = {

        nid

        for nid in selected_node_counts

        if node_map[nid]["node_type"]
        == "BOOK_CANDIDATE"
    }

    for row in concept_decisions:

        target = row["target_node_id"]

        row["selected_work_links"] = (

            selected_node_counts.get(target, 0)

            if target else 0
        )

    # -------------------------------------------------
    # G. 의미 관계 최종 통합 계획
    # -------------------------------------------------

    (
        general_relations,
        hierarchy_relations,
        relation_counts,
    ) = finalize_relations(

        relation_plans,

        active_new_nodes,

        node_map,

        final_broad,
    )

    # -------------------------------------------------
    # H. 최종 정합성 검증
    # -------------------------------------------------

    assert all(

        row["node_id"] not in final_broad

        for row in selected_book_rows
    )

    assert all(

        row["concept_a"] not in final_broad

        and row["concept_b"] not in final_broad

        for row in general_relations
    )

    assert all(

        concept_risk_decision(
            features[row["concept_a"]]
        ) is None

        and concept_risk_decision(
            features[row["concept_b"]]
        ) is None

        for row in general_relations
    )

    assert all(

        row["relation_accepted"] == 0

        and row["graph_export_eligible"] == 0

        for row in relation_plans
    )

    assert all(

        row["hierarchy_relation_accepted"] == 0

        and row["hierarchy_graph_export_eligible"] == 0

        for row in hierarchy_relations
    )

    print("\nBROAD 일반 탐색 차단: PASS")

    print("관계 위험 검증: PASS")

    print("실제 그래프 노출 없음: PASS")

    # -------------------------------------------------
    # I. 허브 및 대표 사례 출력
    # -------------------------------------------------

    hubs_before = print_hubs(

        "08_9_3 선정 관계 허브 TOP25",

        original_relations,

        node_map,

        final_df,

        population,

        features,

        final_broad,
    )

    hubs_after = print_hubs(

        "최종 일반 의미 관계 허브 TOP25",

        general_relations,

        node_map,

        final_df,

        population,

        features,

        final_broad,
    )

    print_examples(

        relation_plans,

        book_rows,
    )

    # -------------------------------------------------
    # J. 최종 요약
    # -------------------------------------------------

    previous = db["previous_selected"]

    selected_works = {

        cid for cid, _ in selected_keys
    }

    summary = {

        "previous_selected":
            len(previous),

        "retained_previous":
            len(previous & selected_keys),

        "removed_previous":
            len(previous - selected_keys),

        "added_links":
            len(selected_keys - previous),

        "final_selected_links":
            len(selected_keys),

        "existing_concept_links":

            sum(
                r["node_type"] == "EXISTING"
                for r in selected_book_rows
            ),

        "new_concept_links":

            sum(
                r["node_type"] == "BOOK_CANDIDATE"
                for r in selected_book_rows
            ),

        "selected_works":
            len(selected_works),

        "works_without_selected_concept":
            population - len(selected_works),

        "p0_selected_terms":
            len(p0_mapping),

        "new_concept_candidates_selected":
            len(new_mapping),

        "active_new_concepts":
            len(active_new_nodes),

        "broad_concepts":
            len(final_broad),

        "original_selected_relations":
            len(original_relations),

        "relations_for_integration":
            len(general_relations),

        "hierarchy_candidates":
            len(hierarchy_relations),

        "hierarchy_candidates_active_endpoints":

            sum(
                r["hierarchy_endpoints_active"]
                for r in hierarchy_relations
            ),

        "broad_hierarchy_candidates":

            sum(
                bool(
                    r["broad_endpoint_a"]
                    or r["broad_endpoint_b"]
                )
                for r in hierarchy_relations
            ),

        "selected_relations_ce_negative":

            sum(
                float(r["ce_score_mean"]) < 0
                for r in general_relations
            ),
    }

    print("\n=== 최종 도서 통합 계획 ===")

    for name, value in summary.items():

        print(f"{name}: {value:,}")

    # -------------------------------------------------
    # K. 결과 파일 저장
    # -------------------------------------------------

    OUTPUT_DIR.mkdir(

        parents=True,

        exist_ok=False,
    )

    relation_fields = list(relation_plans[0])

    book_fields = list(book_rows[0])

    concept_fields = list(concept_decisions[0])

    files = {

        "concept_decisions.csv": (
            concept_decisions,
            concept_fields,
        ),

        "book_concept_decisions.csv": (
            book_rows,
            book_fields,
        ),

        "selected_book_concepts.csv": (
            selected_book_rows,
            book_fields,
        ),

        "relation_integration_plan.csv": (
            relation_plans,
            relation_fields,
        ),

        "relations_for_integration.csv": (
            general_relations,
            relation_fields,
        ),

        "hierarchy_candidates.csv": (
            hierarchy_relations,
            relation_fields,
        ),
    }

    for name, (records, fields) in files.items():

        write_csv(

            OUTPUT_DIR / name,

            records,

            fields,
        )

    hub_report = {

        "before": hubs_before,

        "after": hubs_after,
    }

    write_json(

        OUTPUT_DIR / "hub_report.json",

        hub_report,
    )

    broad_report = [

        {

            "node_id": nid,

            "label":
                node_map[nid]["label"],

            "book_df":
                final_df[nid],

            "df_ratio":
                final_df[nid] / population,
        }

        for nid in sorted(final_broad)
    ]

    write_json(

        OUTPUT_DIR / "broad_concepts.json",

        broad_report,
    )

    artifact_names = [

        *files.keys(),

        "hub_report.json",

        "broad_concepts.json",
    ]

    manifest = {

        "run_id":
            RUN_ID,

        "status":
            "COMPLETE",

        "rule_version":
            RULE_VERSION,

        "relation_policy":
            RELATION_POLICY,

        "book_population":
            population,

        "policy": {

            "max_topics":
                MAX_TOPICS,

            "broad_threshold":
                BROAD_THRESHOLD,

            "new_concept_support":
                "FILTERED_RELATION_OR_KDC_TOPIC",

            "normalized_collision":
                "HOLD",

            "numbered_expression":
                "HOLD_STRUCTURAL_RISK",

            "particle_variant":
                "HOLD_NOT_AUTO_MAPPED",

            "publisher_expression":
                "EXACT_OR_WORD_PREFIX_MIN3",

            "literary_award_expression":
                "HOLD_BOOK_META",

            "long_phrase_relation":
                "HOLD",

            "long_phrase_concept":
                "NOT_AUTOMATICALLY_EXCLUDED",

            "broad_general_relation":
                "HOLD",

            "hierarchy_relation":
                "PROVISIONAL_CANDIDATE_ONLY",

            "hierarchy_graph_export":
                False,

            "ce_hard_threshold":
                None,

            "new_roles":
                "PROVISIONAL",
        },

        "concept_decision_counts":

            dict(concept_counts),

        "book_link_decision_counts":

            dict(link_counts),

        "relation_filter_counts":

            dict(relation_filter_counts),

        "relation_integration_counts":

            dict(relation_counts),

        "summary":
            summary,

        "input_manifest_sha256":

            sha256_file(
                RELATION_DIR / "manifest.json"
            ),

        "input_nodes_sha256":

            sha256_file(
                JINA_DIR / "nodes.jsonl"
            ),

        "artifacts": {

            name: sha256_file(
                OUTPUT_DIR / name
            )

            for name in artifact_names
        },

        "database_modified":
            False,

        "graph_export_eligible":
            False,
    }

    write_json(

        OUTPUT_DIR / "manifest.json",

        manifest,
    )

    print("\n=== STEP 08_10 완료 ===")

    print("출력 경로:", OUTPUT_DIR)


if __name__ == "__main__":

    main()