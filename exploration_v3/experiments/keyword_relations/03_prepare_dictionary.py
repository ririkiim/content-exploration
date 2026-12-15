
import argparse
from pathlib import Path

import numpy as np
import pandas as pd


BASE = Path(__file__).resolve().parent
EXPERIMENTS = BASE.parent
RESULTS = BASE / "results"

KEYWORDS_PATH = EXPERIMENTS / "embedding_benchmark/all_keywords.csv"
CANDIDATES_PATH = RESULTS / "jina_candidate_features.csv"

TERMS_OUTPUT = RESULTS / "dictionary_terms.csv"
PAIRS_OUTPUT = RESULTS / "dictionary_relation_candidates.csv"

def normalize_match_key(value):
    return " ".join(str(value).split())

def load_terms(path):
    """19,442개 원본 키워드에 로컬 식별자를 부여한다."""

    df = pd.read_csv(
        path,
        encoding="utf-8-sig",
        dtype={"keyword": str},
        keep_default_na=False,
    )

    if df["keyword"].eq("").any():
        raise ValueError("빈 키워드가 있습니다.")

    if df["keyword"].duplicated().any():
        raise ValueError("중복 키워드가 있습니다.")

    terms = pd.DataFrame({
        "term_id": np.arange(1, len(df) + 1),
        "term": df["keyword"],
    })

    # 여기서 term_id는 로컬 사전용 임시 ID다.
    # PostgreSQL의 entity_id와는 다르다.

    terms["entity_id"] = pd.Series(
        pd.NA, index=terms.index, dtype="Int64"
    )

    terms["wikidata_qid"] = ""
    terms["mapping_status"] = "unresolved"

    return terms


def prepare_pairs(df, terms):
    """
    방향성 후보를 고유 키워드 쌍으로 정리한다.

    A -> B, B -> A의 순위와 점수를 각각 보존하며,
    없는 역방향 후보를 임의로 생성하지 않는다.
    """

    required = {
        "query",
        "candidate",
        "rank",
        "similarity",
        "is_cross_lingual",
        "has_lexical_overlap",
        "has_data_issue",
        "is_temporal_candidate",
    }

    missing = required - set(df.columns)

    if missing:
        raise ValueError(f"필수 컬럼 누락: {missing}")

    if df.duplicated(["query", "candidate"]).any():
        raise ValueError("중복된 방향성 후보가 있습니다.")

    term_to_id = dict(zip(
        terms["term"].map(normalize_match_key),
        terms["term_id"],
    ))

    if len(term_to_id) != len(terms):
        raise ValueError(
            "공백 정규화 후 서로 다른 키워드가 충돌합니다."
        )

    df["query_id"] = (
        df["query"].map(normalize_match_key).map(term_to_id)
    )

    df["candidate_id"] = (
        df["candidate"].map(normalize_match_key).map(term_to_id)
    )

    if df[["query_id", "candidate_id"]].isna().any().any():
        raise ValueError("사전에 존재하지 않는 키워드가 있습니다.")

    df["query_id"] = df["query_id"].astype(int)
    df["candidate_id"] = df["candidate_id"].astype(int)

    if (df["query_id"] == df["candidate_id"]).any():
        raise ValueError("자기 자신을 가리키는 후보가 있습니다.")

    # term_id 순서로 정규화된 고유 쌍 생성
    df["term_a_id"] = np.minimum(
        df["query_id"], df["candidate_id"]
    )
    df["term_b_id"] = np.maximum(
        df["query_id"], df["candidate_id"]
    )

    pair_keys = ["term_a_id", "term_b_id"]

    # A -> B 검색 결과
    forward = df[
        df["query_id"] == df["term_a_id"]
    ][
        pair_keys + ["rank", "similarity"]
    ].rename(columns={
        "rank": "rank_a_to_b",
        "similarity": "similarity_a_to_b",
    })

    # B -> A 검색 결과
    backward = df[
        df["query_id"] == df["term_b_id"]
    ][
        pair_keys + ["rank", "similarity"]
    ].rename(columns={
        "rank": "rank_b_to_a",
        "similarity": "similarity_b_to_a",
    })

    # 원본 방향성 후보의 모든 고유 쌍
    pairs = df[pair_keys].drop_duplicates()

    pairs = pairs.merge(
        forward,
        on=pair_keys,
        how="left",
        validate="one_to_one",
    )

    pairs = pairs.merge(
        backward,
        on=pair_keys,
        how="left",
        validate="one_to_one",
    )

    # 두 방향 모두 존재할 때만 상호 최근접
    pairs["is_mutual"] = (
        pairs["rank_a_to_b"].notna()
        & pairs["rank_b_to_a"].notna()
    )

    pairs["rank_a_to_b"] = (
        pairs["rank_a_to_b"].astype("Int64")
    )
    pairs["rank_b_to_a"] = (
        pairs["rank_b_to_a"].astype("Int64")
    )

    # 참고용 최대 유사도
    pairs["similarity_max"] = pairs[
        ["similarity_a_to_b", "similarity_b_to_a"]
    ].max(axis=1)

    # 양방향에 공통인 특성만 한 번 기록
    flag_columns = [
        "is_cross_lingual",
        "has_lexical_overlap",
        "has_data_issue",
        "is_temporal_candidate",
    ]

    flags = df[
        pair_keys + flag_columns
    ].groupby(
        pair_keys, as_index=False
    )[flag_columns].max()

    pairs = pairs.merge(
        flags,
        on=pair_keys,
        how="left",
        validate="one_to_one",
    )

    # ID를 원래 키워드 문자열로 복원
    id_to_term = dict(
        zip(terms["term_id"], terms["term"])
    )

    pairs["term_a"] = (
        pairs["term_a_id"].map(id_to_term)
    )
    pairs["term_b"] = (
        pairs["term_b_id"].map(id_to_term)
    )

    # 관계 유형은 아직 판단하지 않음
    pairs["proposed_relation_type"] = ""
    pairs["evidence_status"] = "unchecked"
    pairs["candidate_status"] = "pending"
    pairs["generation_method"] = "jina_v5_small_top10"

    pairs = pairs.sort_values(
        pair_keys
    ).reset_index(drop=True)

    pairs.insert(
        0,
        "pair_id",
        np.arange(1, len(pairs) + 1),
    )

    columns = [
        "pair_id",
        "term_a_id",
        "term_b_id",
        "term_a",
        "term_b",
        "rank_a_to_b",
        "rank_b_to_a",
        "similarity_a_to_b",
        "similarity_b_to_a",
        "similarity_max",
        "is_mutual",
        "is_cross_lingual",
        "has_lexical_overlap",
        "has_data_issue",
        "is_temporal_candidate",
        "proposed_relation_type",
        "evidence_status",
        "candidate_status",
        "generation_method",
    ]

    return pairs[columns]


def validate_outputs(terms, pairs, original_rows):
    if terms["term_id"].duplicated().any():
        raise ValueError("term_id가 중복됐습니다.")

    if pairs.duplicated(
        ["term_a_id", "term_b_id"]
    ).any():
        raise ValueError("고유 후보 쌍이 중복됐습니다.")

    if (pairs["term_a_id"] >= pairs["term_b_id"]).any():
        raise ValueError("키워드 쌍의 ID 순서가 잘못됐습니다.")

    forward_count = pairs["rank_a_to_b"].notna().sum()
    backward_count = pairs["rank_b_to_a"].notna().sum()

    if forward_count + backward_count != original_rows:
        raise ValueError(
            "원본 방향성 검색 결과가 보존되지 않았습니다."
        )

    mutual_count = int(pairs["is_mutual"].sum())

    if mutual_count * 2 > original_rows:
        raise ValueError("상호 최근접 집계가 잘못됐습니다.")


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--keywords", default=str(KEYWORDS_PATH)
    )
    parser.add_argument(
        "--candidates", default=str(CANDIDATES_PATH)
    )

    args = parser.parse_args()

    print("[1/4] 키워드 사전 생성")
    terms = load_terms(args.keywords)

    print("[2/4] Jina 후보 불러오기")
    df = pd.read_csv(
        args.candidates,
        encoding="utf-8-sig",
        dtype={"query": str, "candidate": str},
        keep_default_na=False,
    )

    print("[3/4] 방향성 후보 쌍 정리")
    pairs = prepare_pairs(df, terms)

    print("[4/4] 검증 및 저장")
    validate_outputs(terms, pairs, len(df))

    RESULTS.mkdir(parents=True, exist_ok=True)

    terms.to_csv(
        TERMS_OUTPUT,
        index=False,
        encoding="utf-8-sig",
    )

    pairs.to_csv(
        PAIRS_OUTPUT,
        index=False,
        encoding="utf-8-sig",
    )

    print("\n===== 사전 기본 데이터 생성 완료 =====")
    print(f"키워드: {len(terms):,}개")
    print(f"원본 방향성 후보: {len(df):,}건")
    print(f"고유 후보 쌍: {len(pairs):,}개")
    print(
        f"상호 최근접 쌍: "
        f"{int(pairs['is_mutual'].sum()):,}개"
    )
    print(f"\n키워드 목록: {TERMS_OUTPUT}")
    print(f"관계 후보 목록: {PAIRS_OUTPUT}")


if __name__ == "__main__":
    main()
