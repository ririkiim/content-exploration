
import argparse
import os
from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row


ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT.parent.parent / ".env")

FANOUT_LIMIT = 3
RULE_VERSION = "wikidata_mapping_v1_dryrun"


def connect():
    dsn = os.getenv("DATABASE_URL") or os.getenv("PG_DSN")
    if not dsn:
        raise RuntimeError("DATABASE_URL 또는 PG_DSN이 없습니다.")
    return psycopg.connect(dsn, row_factory=dict_row)


def get_mapping_status(conn, requested):
    with conn.cursor() as cur:
        cur.execute("""
            SELECT mapping_status, COUNT(*) AS n
            FROM dictionary_v2.term_concept
            GROUP BY mapping_status
            ORDER BY n DESC
        """)
        statuses = cur.fetchall()

    print("\n[term_concept 매핑 상태]")
    for row in statuses:
        print(f"  {row['mapping_status']}: {row['n']:,}")

    if requested is not None:
        if requested not in {
            r["mapping_status"] for r in statuses
        }:
            raise ValueError(
                f"존재하지 않는 mapping_status: {requested}"
            )
        return requested

    if len(statuses) == 1:
        return statuses[0]["mapping_status"]

    raise RuntimeError(
        "mapping_status가 여러 종류입니다. "
        "유효한 상태를 확인한 뒤 "
        "--mapping-status 값으로 지정하세요."
    )


def load_rows(conn, mapping_status):
    sql = """
        SELECT
            s.source_term_id,
            s.source_term,
            s.term_id,
            c.concept_id,
            c.mapping_status,
            w.qid,
            w.match_source,
            w.match_method,
            w.search_rank,
            w.matched_text,
            w.wikidata_label,
            w.description,
            e.is_disambiguation
        FROM dictionary_v2.wikidata_search_candidate w
        JOIN dictionary_v2.wikidata_search_status s
          ON s.source_term_id = w.source_term_id
        JOIN dictionary_v2.term_concept c
          ON c.term_id = s.term_id
        LEFT JOIN dictionary_v2.wikidata_entity e
          ON e.qid = w.qid
        WHERE c.mapping_status IS NOT DISTINCT FROM %s
    """

    with conn.cursor() as cur:
        cur.execute(sql, (mapping_status,))
        return cur.fetchall()


def analyze(rows):
    # 검색된 모든 QID: 다의어 위험 진단용
    all_qids = defaultdict(set)

    # 정확한 라벨로 매칭된 QID
    exact_label_qids = defaultdict(set)

    # QID로 모이는 서로 다른 원본 키워드
    qid_sources = defaultdict(set)

    # term이 여러 concept에 연결되는지
    term_concepts = defaultdict(set)

    # 최종 concept-QID 후보
    grouped = defaultdict(list)

    for r in rows:
        sid = r["source_term_id"]
        qid = r["qid"]
        cid = r["concept_id"]

        all_qids[sid].add(qid)
        term_concepts[sid].add(cid)
        grouped[(cid, qid)].append(r)

        exact_label = (
            r["match_source"] == "LABEL"
            and r["match_method"] == "RAW"
        )

        if exact_label:
            exact_label_qids[sid].add(qid)

        # 검색 결과에 나타났다는 이유만으로
        # fanout을 늘리지 않음.
        # 표현 자체가 일치한 매핑 후보만 계산.
        if (
            r["match_source"] in {"LABEL", "ALIAS"}
            and r["match_method"] == "RAW"
        ):
            qid_sources[qid].add(sid)

    results = []
    counters = Counter()

    for (cid, qid), evidence_rows in grouped.items():
        source_ids = {
            r["source_term_id"] for r in evidence_rows
        }

        sources = {
            r["match_source"] for r in evidence_rows
        }

        has_exact_label = any(
            r["match_source"] == "LABEL"
            and r["match_method"] == "RAW"
            for r in evidence_rows
        )

        fanout = len(qid_sources[qid])

        # 서로 다른 원본 키워드에서 도달한 경우
        # 가장 위험한 값을 보수적으로 사용
        max_qid_count = max(
            len(all_qids[sid]) for sid in source_ids
        )

        ambiguous_exact = any(
            len(exact_label_qids[sid]) > 1
            for sid in source_ids
            if qid in exact_label_qids[sid]
        )

        ambiguous_concept = any(
            len(term_concepts[sid]) > 1
            for sid in source_ids
        )

        flags = set()

        if not has_exact_label:
            flags.add("NO_EXACT_LABEL")

        if fanout > FANOUT_LIMIT:
            flags.add("HIGH_QID_FANOUT")

        if ambiguous_exact:
            flags.add("MULTIPLE_EXACT_QIDS")

        if ambiguous_concept:
            flags.add("MULTIPLE_CONCEPTS")

        entity_states = {
            r["is_disambiguation"]
            for r in evidence_rows
        }

        if True in entity_states:
            flags.add("DISAMBIGUATION")
        elif False not in entity_states:
            flags.add("DISAMBIGUATION_UNCHECKED")

        provisional = (
            has_exact_label
            and fanout <= FANOUT_LIMIT
            and not ambiguous_exact
            and not ambiguous_concept
            and True not in entity_states
        )

        confirmed_strong = (
            provisional
            and False in entity_states
        )

        # 실제 DB에 저장할 때 적용할 단계값.
        # P31 검증 전이라면 대부분 CANDIDATE.
        level = (
            "RULE_STRONG"
            if confirmed_strong
            else "CANDIDATE"
        )

        counters["total"] += 1
        counters[level] += 1

        if provisional:
            counters["provisional_strong"] += 1

        for flag in flags:
            counters[f"flag:{flag}"] += 1

        results.append({
            "concept_id": cid,
            "qid": qid,
            "verification_level": level,
            "provisional_strong": provisional,
            "qid_fanout": fanout,
            "term_qid_count": max_qid_count,
            "match_source": (
                "LABEL" if has_exact_label
                else "ALIAS" if "ALIAS" in sources
                else "OTHER"
            ),
            "risk_flags": sorted(flags),
            "terms": sorted({
                r["source_term"] for r in evidence_rows
            }),
        })

    return results, counters


def show_examples(results, title, predicate, limit=8):
    selected = [
        r for r in results
        if predicate(r)
    ]

    print(f"\n[{title}] {len(selected):,}개")

    for r in selected[:limit]:
        terms = ", ".join(r["terms"][:3])
        flags = ",".join(r["risk_flags"]) or "-"

        print(
            f"  {terms} -> {r['qid']}"
            f" | fanout={r['qid_fanout']}"
            f" | flags={flags}"
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mapping-status",
        default=None,
        help="term_concept에서 사용할 mapping_status",
    )
    args = parser.parse_args()

    with connect() as conn:
        conn.execute("SET TRANSACTION READ ONLY")

        mapping_status = get_mapping_status(
            conn, args.mapping_status
        )

        rows = load_rows(conn, mapping_status)

    print(f"\n규칙 버전: {RULE_VERSION}")
    print(f"선택된 매핑 상태: {mapping_status}")
    print(f"원본 조인 행: {len(rows):,}")

    results, counts = analyze(rows)

    print("\n=== Wikidata Concept Mapping DRY RUN ===")
    print(f"전체 concept-QID 후보: {counts['total']:,}")
    print(
        "잠정 강한 후보: "
        f"{counts['provisional_strong']:,}"
    )
    print(f"RULE_STRONG: {counts['RULE_STRONG']:,}")
    print(f"CANDIDATE: {counts['CANDIDATE']:,}")

    print("\n[위험 플래그]")
    for key, value in counts.most_common():
        if key.startswith("flag:"):
            print(f"  {key[5:]}: {value:,}")

    show_examples(
        results,
        "잠정 강한 후보 예시",
        lambda r: r["provisional_strong"],
    )

    show_examples(
        results,
        "QID 쏠림 사례",
        lambda r: "HIGH_QID_FANOUT" in r["risk_flags"],
    )

    show_examples(
        results,
        "정확 라벨 QID 중복 사례",
        lambda r: "MULTIPLE_EXACT_QIDS" in r["risk_flags"],
    )

    print("\nDRY RUN 완료: DB 변경 없음, API 호출 없음")


if __name__ == "__main__":
    main()
