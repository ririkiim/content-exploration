
import argparse
import csv
import re
from collections import Counter, defaultdict
from pathlib import Path


HERE = Path(__file__).resolve().parent
V3 = HERE.parent.parent

TERMS = HERE / "results/dictionary_terms.csv"
PAIRS = HERE / "results/dictionary_relation_candidates.csv"
WIKIDATA = V3 / "staging/entity/06_2/06_2_ranked_candidates.csv"
OUTPUT = HERE / "results"


def read_csv(path, required):
    if not path.is_file():
        raise FileNotFoundError(path)

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        columns = reader.fieldnames or []

        missing = set(required) - set(columns)
        if missing:
            raise ValueError(
                f"{path}: 필수 컬럼 누락 {sorted(missing)}"
            )

        return list(reader), columns


def write_csv(path, rows, columns):
    path.parent.mkdir(parents=True, exist_ok=True)

    with path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=columns,
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(rows)


def match_key(value):
    # NBSP 등 특수 공백을 매칭 용도로만 정리
    return " ".join(value.split())


def is_single_hangul(value):
    # 한글 완성형 한 글자만 대상
    return bool(re.fullmatch(r"[가-힣]", match_key(value)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--terms", type=Path, default=TERMS)
    parser.add_argument("--pairs", type=Path, default=PAIRS)
    parser.add_argument("--wikidata", type=Path, default=WIKIDATA)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT)
    args = parser.parse_args()

    print("[1/5] 키워드 사전 로딩")

    terms, term_columns = read_csv(
        args.terms, {"term_id", "term"}
    )

    term_by_key = {}
    term_by_id = {}

    for row in terms:
        key = match_key(row["term"])
        term_id = row["term_id"]

        if key in term_by_key:
            raise ValueError(f"정규화 키 충돌: {key!r}")
        if term_id in term_by_id:
            raise ValueError(f"term_id 중복: {term_id}")

        term_by_key[key] = row
        term_by_id[term_id] = row

    print("[2/5] 기존 Wikidata 후보 로딩")

    wikidata, wiki_columns = read_csv(
        args.wikidata, {"term", "qid"}
    )

    candidates_by_term = defaultdict(set)
    wiki_rows = []
    unmatched = Counter()

    for row in wikidata:
        key = match_key(row["term"])
        qid = row["qid"].strip()

        if not key or not qid:
            continue

        term = term_by_key.get(key)

        if term is None:
            unmatched[key] += 1
            continue

        term_id = term["term_id"]
        candidates_by_term[term_id].add(qid)

        item = row.copy()
        item.update({
            "term_id": term_id,
            "dictionary_term": term["term"],
            "review_route": (
                "SINGLE_CHAR_CONTEXT_LLM"
                if is_single_hangul(term["term"])
                else "WIKIDATA_EMBEDDING"
            ),
            "qid_format_valid": bool(
                re.fullmatch(r"Q[1-9][0-9]*", qid)
            ),
            "mapping_status": "unverified",
            "mapping_decision": "",
        })

        wiki_rows.append(item)

    print("[3/5] 키워드별 처리 경로 지정")

    term_rows = []

    for row in terms:
        item = row.copy()
        term_id = row["term_id"]
        single = is_single_hangul(row["term"])

        qids = candidates_by_term.get(term_id, set())

        item.update({
            "is_single_hangul": single,
            "review_route": (
                "SINGLE_CHAR_CONTEXT_LLM"
                if single
                else "WIKIDATA_EMBEDDING"
            ),
            "wikidata_candidate_count": len(qids),
            "has_wikidata_candidate": bool(qids),
            "needs_context_review": single,
        })

        term_rows.append(item)

    print("[4/5] Jina 후보 처리 경로 지정")

    pairs, pair_columns = read_csv(
        args.pairs,
        {"term_a_id", "term_b_id"},
    )

    pair_rows = []
    excluded_count = 0

    for row in pairs:
        a = term_by_id.get(row["term_a_id"])
        b = term_by_id.get(row["term_b_id"])

        if a is None or b is None:
            raise ValueError(
                "사전에 존재하지 않는 term_id가 있습니다."
            )

        involves_single = (
            is_single_hangul(a["term"])
            or is_single_hangul(b["term"])
        )

        item = row.copy()
        item.update({
            "involves_single_hangul": involves_single,
            "embedding_relation_eligible": not involves_single,
            "review_route": (
                "SINGLE_CHAR_SEPARATE"
                if involves_single
                else "GENERAL_CANDIDATE"
            ),
        })

        pair_rows.append(item)

        if involves_single:
            excluded_count += 1

    print("[5/5] 결과 저장")

    out = args.output_dir

    write_csv(
        out / "04_dictionary_term_routes.csv",
        term_rows,
        term_columns + [
            "is_single_hangul",
            "review_route",
            "wikidata_candidate_count",
            "has_wikidata_candidate",
            "needs_context_review",
        ],
    )

    write_csv(
        out / "04_wikidata_candidate_inventory.csv",
        wiki_rows,
        wiki_columns + [
            "term_id",
            "dictionary_term",
            "review_route",
            "qid_format_valid",
            "mapping_status",
            "mapping_decision",
        ],
    )

    write_csv(
        out / "04_relation_candidates_routed.csv",
        pair_rows,
        pair_columns + [
            "involves_single_hangul",
            "embedding_relation_eligible",
            "review_route",
        ],
    )

    single_terms = sum(
        row["is_single_hangul"] for row in term_rows
    )

    terms_with_qid = sum(
        row["has_wikidata_candidate"] for row in term_rows
    )

    print("\n===== 04 완료 =====")
    print("전체 키워드:", len(term_rows))
    print("한글 한 글자:", single_terms)
    print("QID 후보 보유 키워드:", terms_with_qid)
    print(
        "QID 후보 없는 키워드:",
        len(term_rows) - terms_with_qid,
    )
    print("Wikidata 후보 행:", len(wiki_rows))
    print("사전에 없는 Wikidata 후보 행:", sum(unmatched.values()))
    print("전체 Jina 고유 쌍:", len(pair_rows))
    print("한 글자 포함 쌍:", excluded_count)
    print(
        "일반 후보로 유지:",
        len(pair_rows) - excluded_count,
    )
    print("결과 경로:", out.resolve())

    if unmatched:
        print("\n매칭 실패 키워드 예시:")
        for key, count in unmatched.most_common(10):
            print(repr(key), count)


if __name__ == "__main__":
    main()
