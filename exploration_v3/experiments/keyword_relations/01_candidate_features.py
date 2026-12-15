
import argparse
import re
import unicodedata
from pathlib import Path

import numpy as np
import pandas as pd


BASE = Path(__file__).resolve().parent
RESULTS = BASE / "results"

INPUT_PATH = RESULTS / "jina_candidates.csv"
OUTPUT_PATH = RESULTS / "jina_candidate_features.csv"
SUMMARY_PATH = RESULTS / "jina_candidate_summary.csv"


# --------------------------------------------
# 1. 문자열 정규화 및 언어 분류
# --------------------------------------------

def comparison_key(value):
    value = unicodedata.normalize(
        "NFKC", str(value)
    ).casefold()

    return re.sub(r"[\W_]+", "", value)


def detect_language(value):
    value = str(value)

    has_korean = bool(re.search(r"[가-힣ㄱ-ㅎㅏ-ㅣ]", value))
    has_latin = bool(re.search(r"[A-Za-z]", value))

    if has_korean and has_latin:
        return "mixed"
    if has_korean:
        return "ko"
    if has_latin:
        return "en"

    return "other"


# --------------------------------------------
# 2. 데이터 품질 관련 플래그
# --------------------------------------------

KNOWN_MALFORMED = {
    "실화바탕바탕",
    "옴니버스영화영화",
    "인형애니메이션메이션",
    "페이크다큐멘터리멘터리",
}

# 명확한 숫자·연도·날짜 형태만 감지
# 실제 역사적 사건 여부는 여기서 판단하지 않음
DATE_PATTERN = re.compile(
    r"^(?:"
    r"\d{4}"
    r"|\d{1,4}[./-]\d{1,2}"
    r"(?:[./-]\d{1,4})?"
    r")$"
)


def is_temporal_pattern(value):
    return bool(DATE_PATTERN.fullmatch(str(value).strip()))


def is_short_korean(value):
    value = str(value).strip()

    if detect_language(value) != "ko":
        return False

    normalized = comparison_key(value)

    return len(normalized) <= 2


def has_lexical_overlap(query, candidate):
    """
    정규화한 문자열의 포함 관계를 확인한다.
    의미 관계를 증명하지 않는 단순 형태적 신호다.
    """
    q = comparison_key(query)
    c = comparison_key(candidate)

    if not q or not c:
        return False

    return q in c or c in q


# --------------------------------------------
# 3. 원본 결과 검증
# --------------------------------------------

def validate_input(df):
    required = {
        "query",
        "candidate",
        "rank",
        "similarity",
    }

    missing = required - set(df.columns)

    if missing:
        raise ValueError(f"필수 컬럼 누락: {missing}")

    if df[list(required)].isna().any().any():
        raise ValueError("입력 데이터에 결측값이 있습니다.")

    if df.duplicated(["query", "candidate"]).any():
        raise ValueError("중복된 방향성 키워드 쌍이 있습니다.")

    if (df["query"] == df["candidate"]).any():
        raise ValueError("자기 자신을 후보로 포함한 행이 있습니다.")

    if (df["rank"] < 1).any():
        raise ValueError("rank는 1 이상이어야 합니다.")

    if not np.isfinite(df["similarity"].to_numpy()).all():
        raise ValueError("유사도에 비정상 값이 있습니다.")

    if df.duplicated(["query", "rank"]).any():
        raise ValueError("질의 내 rank 중복이 있습니다.")

    # 질의마다 1부터 연속된 순위를 가지는지 확인
    rank_check = df.groupby("query")["rank"].agg(
        ["count", "max", "min"]
    )

    invalid = rank_check[
        (rank_check["min"] != 1)
        | (rank_check["max"] != rank_check["count"])
    ]

    if not invalid.empty:
        raise ValueError("일부 질의의 순위가 연속적이지 않습니다.")


# --------------------------------------------
# 4. 후보 특성 추출
# --------------------------------------------

def create_features(df):
    result = df.copy()

    print("[1/5] 언어 분류")

    terms = pd.unique(
        pd.concat(
            [result["query"], result["candidate"]],
            ignore_index=True,
        )
    )

    language_map = {
        term: detect_language(term)
        for term in terms
    }

    result["query_language"] = (
        result["query"].map(language_map)
    )
    result["candidate_language"] = (
        result["candidate"].map(language_map)
    )

    # ko <-> en만 확실한 교차언어로 인정
    result["is_cross_lingual"] = (
        (
            (result["query_language"] == "ko")
            & (result["candidate_language"] == "en")
        )
        | (
            (result["query_language"] == "en")
            & (result["candidate_language"] == "ko")
        )
    )

    print("[2/5] 후보 유입 빈도 계산")

    indegree = result["candidate"].value_counts()

    result["candidate_indegree"] = (
        result["candidate"].map(indegree).astype(int)
    )

    print("[3/5] 상호 최근접 계산")

    reverse = result[
        ["query", "candidate", "rank", "similarity"]
    ].rename(
        columns={
            "query": "candidate",
            "candidate": "query",
            "rank": "reverse_rank",
            "similarity": "reverse_similarity",
        }
    )

    result = result.merge(
        reverse,
        on=["query", "candidate"],
        how="left",
        validate="one_to_one",
    )

    result["is_mutual"] = result["reverse_rank"].notna()

    result["reverse_rank"] = (
        result["reverse_rank"].astype("Int64")
    )

    print("[4/5] 표현·데이터 품질 플래그")

    result["is_short_query"] = (
        result["query"].map(is_short_korean)
    )

    result["has_lexical_overlap"] = [
        has_lexical_overlap(q, c)
        for q, c in zip(
            result["query"],
            result["candidate"],
        )
    ]

    result["has_data_issue"] = (
        result["query"].isin(KNOWN_MALFORMED)
        | result["candidate"].isin(KNOWN_MALFORMED)
    )

    result["is_temporal_candidate"] = (
        result["query"].map(is_temporal_pattern)
        | result["candidate"].map(is_temporal_pattern)
    )

    print("[5/5] 후보 정렬")

    result = result.sort_values(
        ["query", "rank"],
        kind="stable",
    ).reset_index(drop=True)

    return result


# --------------------------------------------
# 5. 집계 결과
# --------------------------------------------

def create_summary(df):
    indegree = df["candidate"].value_counts()

    keywords = set(df["query"])
    appeared = set(df["candidate"])

    never_retrieved = len(keywords - appeared)

    mutual_rows = int(df["is_mutual"].sum())
    cross_rows = int(df["is_cross_lingual"].sum())

    summary = [
        ("total_queries", df["query"].nunique()),
        ("total_candidates", len(df)),
        ("mutual_directed_rows", mutual_rows),
        ("mutual_unique_pairs", mutual_rows // 2),
        ("mutual_directed_ratio", mutual_rows / len(df)),
        ("cross_lingual_rows", cross_rows),
        ("cross_lingual_ratio", cross_rows / len(df)),
        (
            "cross_lingual_mutual_directed_rows",
            int(
                (
                    df["is_cross_lingual"]
                    & df["is_mutual"]
                ).sum()
            ),
        ),
        (
            "short_query_rows",
            int(df["is_short_query"].sum()),
        ),
        (
            "lexical_overlap_rows",
            int(df["has_lexical_overlap"].sum()),
        ),
        (
            "known_data_issue_rows",
            int(df["has_data_issue"].sum()),
        ),
        (
            "temporal_pattern_rows",
            int(df["is_temporal_candidate"].sum()),
        ),
        ("never_retrieved_keywords", never_retrieved),
        ("max_candidate_indegree", int(indegree.max())),
        (
            "median_candidate_indegree_among_retrieved",
            float(indegree.median()),
        ),
    ]

    return pd.DataFrame(
        summary,
        columns=["metric", "value"],
    )


# --------------------------------------------
# 6. 실행
# --------------------------------------------

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--input",
        default=str(INPUT_PATH),
    )
    parser.add_argument(
        "--output",
        default=str(OUTPUT_PATH),
    )

    args = parser.parse_args()

    df = pd.read_csv(
        args.input,
        encoding="utf-8-sig",
        dtype={
            "query": str,
            "candidate": str,
            "rank": int,
            "similarity": float,
        },
    )

    validate_input(df)

    print(f"입력 후보: {len(df):,}건")
    print(f"질의 수: {df['query'].nunique():,}개")

    result = create_features(df)

    if len(result) != len(df):
        raise ValueError("특성 생성 중 행 수가 변경됐습니다.")

    summary = create_summary(result)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    result.to_csv(
        output,
        index=False,
        encoding="utf-8-sig",
    )

    SUMMARY_PATH.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    summary.to_csv(
        SUMMARY_PATH,
        index=False,
        encoding="utf-8-sig",
    )

    print("\n===== 특성 추출 완료 =====")
    print(summary.to_string(index=False))

    print("\n===== 유입 빈도 상위 10개 =====")
    print(
        result["candidate"]
        .value_counts()
        .head(10)
        .to_string()
    )

    print(f"\n상세 결과: {output}")
    print(f"요약 결과: {SUMMARY_PATH}")


if __name__ == "__main__":
    main()
