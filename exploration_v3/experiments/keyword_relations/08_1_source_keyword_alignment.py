
#!/usr/bin/env python3
"""08-1: 공통 작품에서 KMDb/TMDb 키워드 대응 통계 생성.

- 동일 content_id를 공유하는 두 출처만 비교
- 한글 KMDb → 영어 TMDb 대응을 우선 분석
- 관련성 후보 근거만 기록, SAME 자동 판정 없음
- DB/LLM/Wikidata 호출 없음
"""

import csv
import json
import re
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
V3 = HERE.parents[1]
SOURCE = V3 / "content_keyword_export.csv"
TERMS = HERE / "results/dictionary_terms.csv"
OUT = HERE / "results/08_source_alignment"

MIN_SUPPORT = 1


def norm(value):
    return " ".join(str(value or "").split())


def language(term):
    has_ko = bool(re.search(r"[가-힣]", term))
    has_en = bool(re.search(r"[A-Za-z]", term))
    if has_ko and not has_en:
        return "KO"
    if has_en and not has_ko:
        return "EN"
    return "MIXED_OTHER"


def read_csv(path, required):
    if not path.exists():
        raise FileNotFoundError(path)
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = set(required) - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path}: 누락 컬럼 {sorted(missing)}")
        return list(reader)


def write_csv(path, rows, fields):
    with path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=fields, extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)


def main():
    OUT.mkdir(parents=True, exist_ok=True)

    term_rows = read_csv(TERMS, {"term_id", "term"})
    keyword_rows = read_csv(
        SOURCE,
        {"content_id", "source_name", "keyword_normalized"},
    )

    term_by_key = {}
    for row in term_rows:
        k = norm(row["term"])
        if k in term_by_key:
            raise ValueError(f"정규화 키 충돌: {k!r}")
        term_by_key[k] = row

    # 동일 작품의 출처별 키워드 집합 구성
    works = defaultdict(lambda: {
        "KMDB": set(),
        "TMDB": set(),
    })

    source_counts = Counter()
    unmatched_terms = Counter()

    for row in keyword_rows:
        content_id = str(row["content_id"]).strip()
        src = str(row["source_name"]).strip().upper()
        term = norm(row["keyword_normalized"])

        source_counts[src] += 1

        if src not in ("KMDB", "TMDB"):
            continue
        if not content_id or not term:
            continue

        if term not in term_by_key:
            unmatched_terms[term] += 1
            continue

        works[content_id][src].add(term)

    # 양쪽 출처 모두 키워드가 있는 작품만 대상
    common = {
        cid: parts for cid, parts in works.items()
        if parts["KMDB"] and parts["TMDB"]
    }

    print("=== 출처 확인 ===")
    print("원본 출처별 행:", dict(source_counts))
    print("양쪽 키워드를 가진 공통 작품:", len(common))

    if not common:
        raise RuntimeError(
            "공통 content_id를 가진 KMDb/TMDb 작품이 없습니다. "
            "content_source_map을 이용한 ID 결합이 먼저 필요합니다. "
            "빈 결과를 저장하지 않습니다."
        )

    kmdb_df = Counter()
    tmdb_df = Counter()
    pair_count = Counter()

    common_work_count = len(common)
    ko_en_work_count = 0

    for parts in common.values():
        ko_terms = {
            t for t in parts["KMDB"]
            if language(t) == "KO"
        }
        en_terms = {
            t for t in parts["TMDB"]
            if language(t) == "EN"
        }

        if ko_terms and en_terms:
            ko_en_work_count += 1

        for t in ko_terms:
            kmdb_df[t] += 1

        for t in en_terms:
            tmdb_df[t] += 1

        for ko in ko_terms:
            for en in en_terms:
                pair_count[(ko, en)] += 1

    # 출처 간 동시 등장만으로 SAME을 확정하지 않는다.
    result = []

    for (ko, en), n in pair_count.items():
        if n < MIN_SUPPORT:
            continue

        n_ko = kmdb_df[ko]
        n_en = tmdb_df[en]

        p_en_given_ko = n / n_ko
        p_ko_given_en = n / n_en
        dice = 2 * n / (n_ko + n_en)

        # 흔한 키워드의 우연한 공동 등장과 구분할 보조값
        expected = n_ko * n_en / common_work_count
        lift = n / expected if expected else 0

        result.append({
            "kmdb_term": ko,
            "tmdb_term": en,
            "kmdb_term_id": term_by_key[ko]["term_id"],
            "tmdb_term_id": term_by_key[en]["term_id"],
            "cooccurrence": n,
            "kmdb_df_common": n_ko,
            "tmdb_df_common": n_en,
            "p_en_given_ko": round(p_en_given_ko, 6),
            "p_ko_given_en": round(p_ko_given_en, 6),
            "dice": round(dice, 6),
            "lift": round(lift, 6),
            "evidence_type": "CROSS_SOURCE_COOCCURRENCE",
            "relation_status": "CANDIDATE",
        })

    # 상호 대응 순위는 동일한 점수에 동일 순위를 부여
    # 안정적인 정렬을 위해 지원 수와 키워드를 보조 키로 사용
    result.sort(
        key=lambda x: (
            -x["cooccurrence"],
            -x["dice"],
            x["kmdb_term"],
            x["tmdb_term"],
        )
    )

    by_ko = defaultdict(list)
    by_en = defaultdict(list)

    for row in result:
        by_ko[row["kmdb_term"]].append(row)
        by_en[row["tmdb_term"]].append(row)

    def rank_group(rows, target_field):
        ordered = sorted(
            rows,
            key=lambda x: (
                -x["dice"],
                -x["cooccurrence"],
                x[target_field],
            ),
        )
        last_key = None
        rank = 0
        for i, row in enumerate(ordered, 1):
            score_key = (row["dice"], row["cooccurrence"])
            if score_key != last_key:
                rank = i
                last_key = score_key
            yield row, rank

    ko_ranks = {}
    en_ranks = {}

    for rows in by_ko.values():
        for row, rank in rank_group(rows, "tmdb_term"):
            ko_ranks[(row["kmdb_term"], row["tmdb_term"])] = rank

    for rows in by_en.values():
        for row, rank in rank_group(rows, "kmdb_term"):
            en_ranks[(row["kmdb_term"], row["tmdb_term"])] = rank

    for row in result:
        pair = (row["kmdb_term"], row["tmdb_term"])
        a = ko_ranks[pair]
        b = en_ranks[pair]

        row["kmdb_rank"] = a
        row["tmdb_rank"] = b
        row["mutual_rank1"] = int(a == 1 and b == 1)

    fields = [
        "kmdb_term", "tmdb_term",
        "kmdb_term_id", "tmdb_term_id",
        "cooccurrence",
        "kmdb_df_common", "tmdb_df_common",
        "p_en_given_ko", "p_ko_given_en",
        "dice", "lift",
        "kmdb_rank", "tmdb_rank", "mutual_rank1",
        "evidence_type", "relation_status",
    ]

    write_csv(
        OUT / "08_1_cross_source_pairs.csv",
        result, fields,
    )

    # 탐색에 쓸 만한 후보를 살펴보기 위한 진단용 목록.
    # 자동 승인 기준이 아니다.
    shortlist = [
        row for row in result
        if row["cooccurrence"] >= 3
        and row["mutual_rank1"] == 1
    ]
    shortlist.sort(
        key=lambda x: (
            -x["cooccurrence"], -x["dice"]
        )
    )

    write_csv(
        OUT / "08_1_mutual_alignment_candidates.csv",
        shortlist, fields,
    )

    report = {
        "raw_keyword_rows": len(keyword_rows),
        "distinct_content_ids_with_keywords": len(works),
        "common_content_ids_with_both_sources": len(common),
        "common_works_with_ko_and_en": ko_en_work_count,
        "cross_source_pair_count": len(result),
        "mutual_rank1_pairs": sum(
            x["mutual_rank1"] for x in result
        ),
        "mutual_rank1_support3_pairs": len(shortlist),
        "unmatched_dictionary_terms": len(unmatched_terms),
        "database_modified": False,
        "auto_approved_relations": 0,
    }

    with (OUT / "08_1_report.json").open(
        "w", encoding="utf-8"
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print("\n=== 08-1 완료 ===")
    print(json.dumps(report, ensure_ascii=False, indent=2))

    print("\n상위 대응 후보 20쌍:")
    for row in shortlist[:20]:
        print(
            f"{row['kmdb_term']:18} ↔ "
            f"{row['tmdb_term']:22} "
            f"공동 {row['cooccurrence']:3} "
            f"Dice={row['dice']:.3f}"
        )


if __name__ == "__main__":
    main()
