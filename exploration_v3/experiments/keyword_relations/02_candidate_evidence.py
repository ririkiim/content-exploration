
import argparse
from collections import defaultdict
from pathlib import Path

import pandas as pd


# ============================================
# 1. 경로 설정
# ============================================

BASE = Path(__file__).resolve().parent
EXPERIMENTS = BASE.parent
V3 = EXPERIMENTS.parent

INPUT = BASE / "results/jina_candidate_features.csv"
OUTPUT = BASE / "results/jina_candidate_evidence.csv"
SUMMARY = BASE / "results/jina_evidence_summary.csv"

CONTEXT_PATH = (
    V3 / "staging/entity/07_1/07_1_keyword_contexts.csv"
)

QID_PATH = (
    V3 / "staging/poc_entity/08_qid_keyword_groups.csv"
)


# ============================================
# 2. 콘텐츠 맥락 매핑
# ============================================

def load_content_contexts(path):
    """
    term -> {canonical_content_id, ...}

    주의:
    07_1은 샘플링된 맥락 자료이므로,
    공동 출현이 확인되지 않았다는 사실을
    관계 부재의 근거로 사용하지 않는다.
    """

    df = pd.read_csv(
        path,
        encoding="utf-8-sig",
        usecols=[
            "term",
            "canonical_content_id",
        ],
        dtype=str,
    ).dropna()

    df = df.drop_duplicates()

    term_contents = defaultdict(set)

    for term, content_id in df.itertuples(
        index=False,
        name=None,
    ):
        term_contents[term].add(content_id)

    return dict(term_contents), len(df)


# ============================================
# 3. 기존 POC QID 그룹 매핑
# ============================================

def load_qid_groups(path):
    """
    term -> {qid, ...}

    기존 POC의 QID 그룹 소속 정보만 읽는다.
    이 정보만으로 SAME 관계를 확정하지 않는다.
    """

    df = pd.read_csv(
        path,
        encoding="utf-8-sig",
        usecols=[
            "qid",
            "terms",
            "multi_candidate_terms",
        ],
        dtype=str,
    )

    term_qids = defaultdict(set)
    ambiguous_qids = set()

    for row in df.itertuples(index=False):
        qid = row.qid

        if pd.isna(qid) or pd.isna(row.terms):
            continue

        terms = [
            term.strip()
            for term in row.terms.split("|")
            if term.strip()
        ]

        for term in terms:
            term_qids[term].add(qid)

        try:
            multi_count = int(
                float(row.multi_candidate_terms)
            )
        except (ValueError, TypeError):
            multi_count = 0

        if multi_count > 0:
            ambiguous_qids.add(qid)

    return dict(term_qids), ambiguous_qids, len(df)


# ============================================
# 4. 근거 결합
# ============================================

def enrich_candidates(
    df,
    term_contents,
    term_qids,
    ambiguous_qids,
):
    # 조회 성능을 위해 키워드 쌍별로 계산
    shared_content_counts = []
    shared_content_examples = []

    shared_qid_counts = []
    shared_qids = []
    ambiguous_group_flags = []

    query_context_available = []
    candidate_context_available = []

    query_qid_available = []
    candidate_qid_available = []

    for query, candidate in zip(
        df["query"],
        df["candidate"],
    ):
        # ------------------------------------
        # 콘텐츠 근거
        # ------------------------------------

        q_contents = term_contents.get(query)
        c_contents = term_contents.get(candidate)

        query_context_available.append(
            q_contents is not None
        )
        candidate_context_available.append(
            c_contents is not None
        )

        if q_contents is None or c_contents is None:
            shared_content_counts.append(pd.NA)
            shared_content_examples.append("")
        else:
            common = q_contents & c_contents

            shared_content_counts.append(len(common))
            shared_content_examples.append(
                "|".join(sorted(common)[:5])
            )

        # ------------------------------------
        # POC QID 그룹 근거
        # ------------------------------------

        q_qids = term_qids.get(query)
        c_qids = term_qids.get(candidate)

        query_qid_available.append(
            q_qids is not None
        )
        candidate_qid_available.append(
            c_qids is not None
        )

        if q_qids is None or c_qids is None:
            shared_qid_counts.append(pd.NA)
            shared_qids.append("")
            ambiguous_group_flags.append(pd.NA)
        else:
            common_qids = q_qids & c_qids

            shared_qid_counts.append(len(common_qids))
            shared_qids.append(
                "|".join(sorted(common_qids))
            )
            ambiguous_group_flags.append(
                bool(common_qids & ambiguous_qids)
            )

    result = df.copy()

    # ----------------------------------------
    # 콘텐츠 확인 범위
    # ----------------------------------------

    result["query_context_available"] = (
        query_context_available
    )
    result["candidate_context_available"] = (
        candidate_context_available
    )

    result["sampled_shared_content_count"] = pd.array(
        shared_content_counts,
        dtype="Int64",
    )
    result["sampled_shared_content_examples"] = (
        shared_content_examples
    )

    result["has_sampled_shared_content"] = (
        result["sampled_shared_content_count"]
        .gt(0)
        .astype("boolean")
    )

    # ----------------------------------------
    # 기존 QID 그룹 확인 범위
    # ----------------------------------------

    result["query_poc_qid_available"] = (
        query_qid_available
    )
    result["candidate_poc_qid_available"] = (
        candidate_qid_available
    )

    result["poc_shared_qid_count"] = pd.array(
        shared_qid_counts,
        dtype="Int64",
    )
    result["poc_shared_qids"] = shared_qids

    result["has_poc_shared_qid"] = (
        result["poc_shared_qid_count"]
        .gt(0)
        .astype("boolean")
    )

    result["poc_group_has_ambiguity"] = pd.array(
        ambiguous_group_flags,
        dtype="boolean",
    )

    # ----------------------------------------
    # 검토용 신호 결합
    # 자동 승인이나 관계 유형 확정이 아님
    # ----------------------------------------

    result["has_any_observed_evidence"] = (
        result["has_sampled_shared_content"]
        .fillna(False)
        | result["has_poc_shared_qid"].fillna(False)
    )

    result["is_cross_lingual_mutual"] = (
        result["is_cross_lingual"]
        & result["is_mutual"]
    )

    return result


# ============================================
# 5. 집계
# ============================================

def create_summary(df):
    metrics = {
        "total_candidate_rows": len(df),
        "total_queries": df["query"].nunique(),

        "both_contexts_available_rows": int(
            (
                df["query_context_available"]
                & df["candidate_context_available"]
            ).sum()
        ),

        "sampled_shared_content_rows": int(
            df["has_sampled_shared_content"]
            .fillna(False)
            .sum()
        ),

        "both_poc_qids_available_rows": int(
            (
                df["query_poc_qid_available"]
                & df["candidate_poc_qid_available"]
            ).sum()
        ),

        "poc_shared_qid_rows": int(
            df["has_poc_shared_qid"]
            .fillna(False)
            .sum()
        ),

        "any_observed_evidence_rows": int(
            df["has_any_observed_evidence"].sum()
        ),

        "cross_lingual_mutual_rows": int(
            df["is_cross_lingual_mutual"].sum()
        ),

        "cross_lingual_mutual_with_evidence_rows": int(
            (
                df["is_cross_lingual_mutual"]
                & df["has_any_observed_evidence"]
            ).sum()
        ),
    }

    return pd.DataFrame(
        list(metrics.items()),
        columns=["metric", "value"],
    )


# ============================================
# 6. 실행
# ============================================

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", default=str(INPUT))
    parser.add_argument("--output", default=str(OUTPUT))
    args = parser.parse_args()

    print("[1/4] 기존 데이터 로딩")

    for path in [Path(args.input), CONTEXT_PATH, QID_PATH]:
        if not path.exists():
            raise FileNotFoundError(path)

    candidates = pd.read_csv(
        args.input,
        encoding="utf-8-sig",
        dtype={
            "query": str,
            "candidate": str,
        },
    )

    if candidates[["query", "candidate"]].isna().any().any():
        raise ValueError("키워드 쌍에 결측값이 있습니다.")

    if candidates.duplicated(["query", "candidate"]).any():
        raise ValueError("입력 후보에 중복 쌍이 있습니다.")

    print(f"Jina 후보: {len(candidates):,}건")

    print("[2/4] 콘텐츠 맥락 로딩")

    term_contents, content_rows = load_content_contexts(
        CONTEXT_PATH
    )

    print(f"콘텐츠 매핑 행: {content_rows:,}")
    print(f"콘텐츠 맥락 보유 키워드: {len(term_contents):,}")

    print("[3/4] POC QID 그룹 로딩")

    term_qids, ambiguous_qids, qid_rows = (
        load_qid_groups(QID_PATH)
    )

    print(f"QID 그룹 행: {qid_rows:,}")
    print(f"QID 그룹 소속 키워드: {len(term_qids):,}")

    print("[4/4] 후보별 근거 결합")

    result = enrich_candidates(
        candidates,
        term_contents,
        term_qids,
        ambiguous_qids,
    )

    if len(result) != len(candidates):
        raise ValueError("근거 결합 후 행 수가 달라졌습니다.")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    result.to_csv(
        output,
        index=False,
        encoding="utf-8-sig",
    )

    summary = create_summary(result)

    SUMMARY.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    summary.to_csv(
        SUMMARY,
        index=False,
        encoding="utf-8-sig",
    )

    print("\n===== 근거 결합 완료 =====")
    print(summary.to_string(index=False))
    print(f"\n상세: {output}")
    print(f"요약: {SUMMARY}")


if __name__ == "__main__":
    main()
