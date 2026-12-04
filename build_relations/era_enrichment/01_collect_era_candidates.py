"""시대 개념 후보 추출 및 기존 Wikidata 캐시 대조.

- DB 읽기 전용
- Wikidata API 호출 없음
- 기존 사전 변경 없음
- QID 자동 확정 없음
"""

import csv
import json
import os
import re

from pathlib import Path
from collections import defaultdict, Counter

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv


# ==========================================
# 01. 경로 및 환경 설정
# ==========================================

ROOT = Path(__file__).resolve().parents[2]

load_dotenv(ROOT / ".env")

OUT = ROOT / "data/enrichment/era_enrichment"

CACHE_DIR = (
    ROOT
    / "exploration_v3/experiments"
    / "keyword_relations/results/wikidata_full"
)

CACHE_FILE = CACHE_DIR / "search_cache.jsonl"
STATUS_FILE = CACHE_DIR / "search_status.csv"
CANDIDATES_FILE = CACHE_DIR / "search_candidates.csv"

OUT.mkdir(parents=True, exist_ok=True)


# ==========================================
# 02. 시대 후보 탐색 규칙
# ==========================================

NUMERIC_PATTERN = re.compile(
    r"(?:"
    r"\d{1,4}년(?:대)?"
    r"|\d{1,2}세기"
    r"|\d{3,4}s"
    r"|\d{1,2}(?:st|nd|rd|th)\s+century"
    r"|(?:bc|bce|ad|ce)\s*\d+"
    r"|\d+\s*(?:bc|bce|ad|ce)"
    r"|기원전\s*\d+년?"
    r")",
    re.I,
)

NAMED_PATTERN = re.compile(
    r"고조선|고구려|백제|신라|발해|"
    r"가야|삼국|남북국|고려|조선|"
    r"대한제국|일제|이조시대|"
    r"춘추|전국시대|"
    r"진나라|한나라|당나라|송나라|"
    r"원나라|명나라|청나라|"
    r"에도|메이지|다이쇼|쇼와|"
    r"헤이안|가마쿠라|무로마치|"
    r"왕조|제국|"
    r"고대|중세|근세|근대|현대|"
    r"선사|구석기|신석기|청동기|철기|"
    r"르네상스|빅토리아|엘리자베스시대|"
    r"냉전|산업혁명|대공황|"
    r"세계대전|한국전쟁|"
    r"시대|세기|"
    r"\bsilla\b|\bgoguryeo\b|"
    r"\bbaekje\b|\bgoryeo\b|"
    r"\bjoseon\b|\bbalhae\b|"
    r"\bdynasty\b|\bempire\b|"
    r"\bmedieval\b|\bancient\b|"
    r"\brenaissance\b|\bvictorian\b|"
    r"\bedo\b|\bmeiji\b|\bshogunate\b|"
    r"\boccupation\b|"
    r"\bbronze age\b|\biron age\b|"
    r"\bstone age\b|\bice age\b|"
    r"\bcold war\b|\bworld war\b|"
    r"\bperiod\b|\bera\b",
    re.I,
)

WD_DESCRIPTION_PATTERN = re.compile(
    r"historical period|historical era|"
    r"historical state|historical country|"
    r"former country|former state|"
    r"ancient kingdom|former kingdom|"
    r"chinese dynasty|korean dynasty|"
    r"일본의 시대|중국의 왕조|"
    r"역사적 시대|역사적 국가",
    re.I,
)


def normalize(value):
    return " ".join(
        str(value or "").casefold().split()
    )


# ==========================================
# 03. DB 개념 및 원본 term 조회
# ==========================================

def load_concepts():

    database_url = os.environ.get("DATABASE_URL")

    if not database_url:
        raise ValueError("DATABASE_URL 없음")

    with psycopg.connect(
        database_url,
        row_factory=dict_row,
    ) as conn:

        conn.read_only = True

        with conn.cursor() as cur:

            cur.execute("""
                WITH content_counts AS (
                    SELECT
                        concept_id,
                        COUNT(DISTINCT content_id)
                            AS content_count
                    FROM dictionary_v2.content_concept_v1
                    GROUP BY concept_id
                ),
                term_lists AS (
                    SELECT
                        tc.concept_id,
                        array_agg(
                            DISTINCT t.normalized_term
                            ORDER BY t.normalized_term
                        ) AS terms
                    FROM dictionary_v2.term_concept tc
                    JOIN dictionary_v2.term t
                        USING (term_id)
                    GROUP BY tc.concept_id
                )
                SELECT
                    c.concept_id,
                    c.concept_label,
                    c.concept_type,
                    r.search_role,
                    COALESCE(
                        cc.content_count, 0
                    ) AS content_count,
                    COALESCE(
                        tl.terms, ARRAY[]::text[]
                    ) AS terms
                FROM dictionary_v2.concept c
                JOIN dictionary_v2.concept_role_v2 r
                    USING (concept_id)
                LEFT JOIN content_counts cc
                    USING (concept_id)
                LEFT JOIN term_lists tl
                    USING (concept_id)
                ORDER BY
                    content_count DESC,
                    c.concept_label
            """)

            return cur.fetchall()


# ==========================================
# 04. 기존 Wikidata 검색 결과 로드
# ==========================================

def load_wikidata_cache():

    cache = defaultdict(dict)
    completed_terms = set()

    # 기존 스냅샷: 예전 캐시에서 재사용된
    # 검색 결과까지 포함할 수 있음.

    if STATUS_FILE.exists():

        with STATUS_FILE.open(
            encoding="utf-8-sig",
            newline="",
        ) as f:

            for row in csv.DictReader(f):

                if row["status"] in {
                    "SUCCESS", "NO_RESULTS"
                }:
                    completed_terms.add(
                        normalize(row["term"])
                    )

    if CANDIDATES_FILE.exists():

        with CANDIDATES_FILE.open(
            encoding="utf-8-sig",
            newline="",
        ) as f:

            for row in csv.DictReader(f):

                term = normalize(row["term"])
                qid = row.get("qid")

                if not qid:
                    continue

                cache[term][qid] = {
                    "qid": qid,
                    "label": row.get("label", ""),
                    "description": row.get(
                        "description", ""
                    ),
                    "matched_text": row.get(
                        "matched_text", ""
                    ),
                    "source": "search_candidates_csv",
                }

    # 최신 JSONL 캐시를 추가로 읽는다.
    # 실행 중인 수집기의 캐시는 수정하지 않는다.

    if CACHE_FILE.exists():

        with CACHE_FILE.open(
            encoding="utf-8",
        ) as f:

            for line in f:

                try:
                    record = json.loads(line)

                except json.JSONDecodeError:
                    print("[WARN] JSONL 불완전 행 건너뜀")
                    continue

                if record.get("status") != "success":
                    continue

                term = normalize(record.get("term"))

                completed_terms.add(term)

                for item in record.get("results", []):

                    qid = item.get("id")

                    if not qid:
                        continue

                    cache[term][qid] = {
                        "qid": qid,
                        "label": item.get("label", ""),
                        "description": item.get(
                            "description", ""
                        ),
                        "matched_text": (
                            item.get("match") or {}
                        ).get("text", ""),
                        "source": "search_cache_jsonl",
                    }

    if not completed_terms:
        raise ValueError(
            "기존 Wikidata 캐시를 읽지 못함"
        )

    return cache, completed_terms


# ==========================================
# 05. 시대 후보 추출
# ==========================================

def collect_candidates(
    concepts,
    cache,
    completed_terms,
):

    candidates = []
    qid_rows = []

    for row in concepts:

        cid = row["concept_id"]
        label = row["concept_label"]

        terms = sorted(
            set([label] + list(row["terms"]))
        )

        reasons = set()

        if row["search_role"] == "SETTING":
            reasons.add("EXISTING_SETTING")

        for term in terms:

            if NUMERIC_PATTERN.fullmatch(
                term.strip()
            ):
                reasons.add("NUMERIC_PATTERN")

            if NAMED_PATTERN.search(term):
                reasons.add("NAMED_PATTERN")

        matched_qids = {}

        cached_terms = [
            t for t in terms
            if normalize(t) in completed_terms
        ]

        for term in terms:

            for qid, item in cache.get(
                normalize(term), {}
            ).items():

                record = matched_qids.setdefault(
                    qid,
                    {
                        **item,
                        "matched_terms": set(),
                        "historical_hint": False,
                    },
                )

                record["matched_terms"].add(term)

                description = item.get(
                    "description", ""
                )

                if WD_DESCRIPTION_PATTERN.search(
                    description
                ):
                    reasons.add(
                        "WIKIDATA_DESCRIPTION_HINT"
                    )

                    record["historical_hint"] = True

        if not reasons:
            continue

        if matched_qids:
            cache_status = "HAS_QID_CANDIDATES"

        elif len(cached_terms) == len(terms):
            cache_status = "NO_RESULTS"

        elif cached_terms:
            cache_status = "PARTIAL"

        else:
            cache_status = "NOT_SEARCHED"

        candidates.append({
            "concept_id": cid,
            "concept_label": label,
            "concept_type": row["concept_type"],
            "search_role": row["search_role"],
            "content_count": row["content_count"],
            "candidate_reasons": "|".join(
                sorted(reasons)
            ),
            "terms": " | ".join(terms),
            "cached_term_count": len(cached_terms),
            "qid_candidate_count": len(matched_qids),
            "cache_status": cache_status,
            "selected_qid": "",
            "era_kind": "",
            "review_status": "PENDING",
            "review_note": "",
        })

        for qid, item in matched_qids.items():

            qid_rows.append({
                "concept_id": cid,
                "concept_label": label,
                "content_count": row["content_count"],
                "qid": qid,
                "label": item["label"],
                "description": item["description"],
                "matched_terms": " | ".join(
                    sorted(item["matched_terms"])
                ),
                "matched_text": item["matched_text"],
                "historical_hint": (
                    item["historical_hint"]
                ),
                "cache_source": item["source"],
            })

    return candidates, qid_rows


# ==========================================
# 06. 결과 저장
# ==========================================

def save_csv(path, rows):

    if not rows:
        raise ValueError(f"저장할 데이터 없음: {path}")

    if path.exists():
        raise FileExistsError(
            f"기존 결과 파일 존재: {path}"
        )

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


def main():

    concepts = load_concepts()

    cache, completed_terms = (
        load_wikidata_cache()
    )

    candidates, qids = collect_candidates(
        concepts,
        cache,
        completed_terms,
    )

    report = {
        "total_concepts": len(concepts),
        "cached_terms": len(completed_terms),
        "era_candidates": len(candidates),
        "qid_candidate_rows": len(qids),
        "unique_qids": len({
            row["qid"] for row in qids
        }),
        "candidate_roles": dict(Counter(
            row["search_role"]
            for row in candidates
        )),
        "cache_status": dict(Counter(
            row["cache_status"]
            for row in candidates
        )),
        "numeric_candidates": sum(
            "NUMERIC_PATTERN" in
            row["candidate_reasons"]
            for row in candidates
        ),
        "contents_3_or_more": sum(
            row["content_count"] >= 3
            for row in candidates
        ),
        "contents_below_3": sum(
            row["content_count"] < 3
            for row in candidates
        ),
    }

    paths = [
        OUT / "01_era_candidates.csv",
        OUT / "01_era_qid_candidates.csv",
        OUT / "01_candidate_report.json",
    ]

    if any(p.exists() for p in paths):
        raise FileExistsError(
            "기존 H01 결과가 존재함"
        )

    save_csv(paths[0], candidates)

    if qids:
        save_csv(paths[1], qids)

    paths[2].write_text(
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print("\n=== 시대 후보 추출 결과 ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== 작품 수 상위 30개 후보 ===")

    for row in candidates[:30]:

        print(
            row["concept_label"],
            "| 작품 수:", row["content_count"],
            "| 역할:", row["search_role"],
            "| 캐시:", row["cache_status"],
            "| QID 후보:", row["qid_candidate_count"],
        )

    print("\n저장 위치:", OUT)
    print("DB 변경 없음 / API 호출 없음")


if __name__ == "__main__":
    main()