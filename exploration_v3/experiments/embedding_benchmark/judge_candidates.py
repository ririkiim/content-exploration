
import argparse
import json
import os
import random
from datetime import datetime
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from openai import OpenAI


# ============================================
# 경로 및 설정
# ============================================

BASE = Path(__file__).resolve().parent
ROOT = Path(__file__).resolve().parents[3]
RESULTS = BASE / "results"
PROGRESS_DIR = RESULTS / "judge_progress"

INPUT_PATH = RESULTS / "judge_input.csv"
OUTPUT_PATH = RESULTS / "judge_results.csv"

DEFAULT_MODEL = "gpt-5.6"
PROMPT_VERSION = "keyword_judge_v1.2"
SEED = 42

VALID_LABELS = {
    "SAME",
    "SIMILAR",
    "RELATED",
    "UNRELATED",
    "AMBIGUOUS",
}


# ============================================
# 한국어 판정 프롬프트
# ============================================


SYSTEM_PROMPT = """
당신은 영화·드라마·도서에 부여된 키워드(콘텐츠 태그)의
의미적 관계를 평가하는 판정자입니다.

[목적]
기준 키워드(query)와 후보 키워드(candidate)의 관계를
다섯 레이블 중 하나로 분류하세요.

완전히 같은 의미뿐 아니라 유사한 개념, 상하위 관계,
역할·대상·주제 관계도 폭넓게 인정합니다.

단, 관계를 넓게 인정하는 것과 근거 없이 관계를
만들어 내는 것은 다릅니다.

[판정 기준]

SAME
- 실질적으로 같은 개념
- 동의어, 번역어, 명확한 표기 변형
- 표현은 달라도 같은 대상을 가리키는 경우

SIMILAR
- 동일하지 않지만 의미나 성격이 상당히 유사한 개념
- 같은 종류에 속하는 서로 다른 행위·역할·상황
- 의미적 공통점이 핵심적인 경우
- 완전히 바꿔 쓸 수 있을 필요는 없음

RELATED
- SAME이나 SIMILAR는 아니지만 구체적인 의미 관계가 있는 경우
- 상위·하위 개념, 역할, 대상, 배경, 원인·결과,
  직접적인 주제 연관 등을 포함
- 관계가 비교적 넓더라도 설명 가능하면 인정
- 단순히 아주 넓은 분야를 공유하는 것만으로는 부족함

UNRELATED
- 설명 가능한 의미적 관계가 없는 경우
- 철자, 발음, 부분 문자열만 유사한 경우
- 피상적이거나 우연한 연상에 불과한 경우

AMBIGUOUS
- 여러 해석이 가능하며 추가 맥락 없이는
  의미 관계를 합리적으로 결정하기 어려운 경우
- 한 해석에서는 관계가 성립할 수 있지만
  그 해석 자체가 불확실한 경우
- 어떤 합리적 해석에서도 관계가 없다면 UNRELATED

[판정 순서]

1. 두 표현이 실질적으로 같은 개념이면 SAME.
2. 서로 다른 개념이지만 의미·성격이 상당히 유사하면 SIMILAR.
3. 동일하거나 유사하지는 않지만 구체적인 의미 관계가
   설명된다면 RELATED.
4. 의미 있는 관계가 없다면 UNRELATED.
5. 해석 자체의 불확실성 때문에 위 판단을
   합리적으로 내릴 수 없다면 AMBIGUOUS.

[일관성 원칙]

- 같은 유형의 의미 관계에는 동일한 레이블을 적용하세요.
- 같은 종류의 서로 다른 개념은 SIMILAR로 인정할 수 있습니다.
- 개념의 상위·하위 관계나 역할·대상 관계는
  단순히 같은 종류라는 이유로 SIMILAR로 분류하지 말고
  RELATED 여부를 검토하세요.
- 넓은 관계를 인정하더라도 단순한 문자열 중복이나
  막연한 연상은 제외하세요.
- 각 후보를 기준 키워드와 독립적으로 평가하세요.

[문맥 원칙]

- 키워드는 영화·드라마·도서에 사용된 콘텐츠 태그입니다.
- 다의어는 콘텐츠 태그에서 사용되는 일반적인 의미를
  우선 고려하세요.
- 가능한 의미 중 하나에서 합리적인 관계가 성립한다면
  인정할 수 있습니다.
- 그러나 약어나 고유명사의 뜻을 근거 없이 추측하지 마세요.
- 두 키워드가 동일한 작품에 등장할 수 있다는 이유만으로
  관계를 인정하지 마세요.
- 모든 언어에 같은 기준을 적용하세요.

[출력 형식]

JSON 객체 하나만 반환하세요.

{
  "results": [
    {
      "pair_id": "입력된 pair_id",
      "label": "SAME"
    }
  ]
}

- 입력된 모든 pair_id에 정확히 한 번씩 답하세요.
- 레이블은 SAME, SIMILAR, RELATED,
  UNRELATED, AMBIGUOUS 중 하나만 사용하세요.
- 설명이나 Markdown은 추가하지 마세요.
"""



# ============================================
# LLM 응답 검증
# ============================================

def validate_results(results, rows):
    if not isinstance(results, list):
        raise ValueError("results가 배열이 아닙니다.")

    expected_ids = {r["pair_id"] for r in rows}
    received_ids = []

    for item in results:
        if not isinstance(item, dict):
            raise ValueError("판정 결과에 객체가 아닌 항목이 있습니다.")

        pair_id = item.get("pair_id")
        label = item.get("label")

        if not isinstance(pair_id, str):
            raise ValueError("pair_id 형식이 잘못됐습니다.")

        if label not in VALID_LABELS:
            raise ValueError(f"잘못된 레이블: {label}")

        received_ids.append(pair_id)

    if len(received_ids) != len(set(received_ids)):
        raise ValueError("중복 pair_id가 있습니다.")

    if set(received_ids) != expected_ids:
        missing = expected_ids - set(received_ids)
        extra = set(received_ids) - expected_ids

        raise ValueError(
            f"pair_id 불일치: 누락={len(missing)}, 추가={len(extra)}"
        )

    return True


# ============================================
# LLM 호출
# ============================================

def judge_query(client, model, query, rows):
    candidates = [
        {
            "pair_id": row["pair_id"],
            "candidate": row["candidate"],
        }
        for row in rows
    ]

    payload = {
        "query": query,
        "candidates": candidates,
    }

    response = client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": SYSTEM_PROMPT,
            },
            {
                "role": "user",
                "content": json.dumps(
                    payload,
                    ensure_ascii=False,
                ),
            },
        ],
        response_format={"type": "json_object"},
    )

    content = response.choices[0].message.content

    if not content:
        raise ValueError(f"LLM 응답이 비어 있습니다: {query}")

    data = json.loads(content)

    if not isinstance(data, dict) or "results" not in data:
        raise ValueError(f"결과 구조가 잘못됐습니다: {query}")

    results = data["results"]

    validate_results(results, rows)

    usage = response.usage

    usage_data = {
        "prompt_tokens": usage.prompt_tokens if usage else None,
        "completion_tokens": (
            usage.completion_tokens if usage else None
        ),
        "total_tokens": usage.total_tokens if usage else None,
    }

    return results, usage_data


# ============================================
# 질의별 결과 저장 / 재개
# ============================================

def save_progress(query_index, query, results, usage, model):
    PROGRESS_DIR.mkdir(parents=True, exist_ok=True)

    output = {
        "created_at": datetime.now().astimezone().isoformat(),
        "prompt_version": PROMPT_VERSION,
        "model": model,
        "query": query,
        "usage": usage,
        "results": results,
    }

    path = PROGRESS_DIR / f"query_{query_index:03d}.json"
    temp_path = path.with_suffix(".tmp")

    with temp_path.open("w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    os.replace(temp_path, path)

    return path


def load_progress(query_index, query, rows, model):
    path = PROGRESS_DIR / f"query_{query_index:03d}.json"

    if not path.exists():
        return None

    data = json.loads(path.read_text(encoding="utf-8"))

    if data.get("query") != query:
        raise ValueError(f"저장된 질의가 다릅니다: {path}")

    if data.get("prompt_version") != PROMPT_VERSION:
        raise ValueError(f"프롬프트 버전이 다릅니다: {path}")

    if data.get("model") != model:
        raise ValueError(f"모델이 다릅니다: {path}")

    validate_results(data["results"], rows)

    return data["results"]


# ============================================
# 전체 결과 병합
# ============================================

def export_results(input_df, decisions):
    verdicts = pd.DataFrame(decisions)

    if verdicts["pair_id"].duplicated().any():
        raise ValueError("판정 결과에 중복 pair_id가 있습니다.")

    merged = input_df.merge(
        verdicts,
        on="pair_id",
        how="left",
        validate="one_to_one",
    )

    if merged["label"].isna().any():
        missing = merged["label"].isna().sum()
        raise ValueError(f"미판정 후보 {missing}개")

    merged.to_csv(
        OUTPUT_PATH,
        index=False,
        encoding="utf-8-sig",
    )

    print("\n===== 최종 판정 분포 =====")
    print(merged["label"].value_counts())
    print(f"\n전체 판정: {len(merged):,}쌍")
    print(f"저장: {OUTPUT_PATH}")


# ============================================
# 메인
# ============================================

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--all",
        action="store_true",
        help="전체 100개 질의 판정",
    )

    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
    )

    args = parser.parse_args()

    df = pd.read_csv(
        INPUT_PATH,
        encoding="utf-8-sig",
        dtype={"pair_id": str, "query": str, "candidate": str},
    )

    required = {"pair_id", "query", "candidate"}

    if not required.issubset(df.columns):
        raise ValueError("입력 CSV에 필수 컬럼이 없습니다.")

    if df[list(required)].isna().any().any():
        raise ValueError("입력 CSV에 결측값이 있습니다.")

    if df["pair_id"].duplicated().any():
        raise ValueError("입력 CSV에 중복 pair_id가 있습니다.")

    if df.duplicated(["query", "candidate"]).any():
        raise ValueError("중복 키워드 쌍이 있습니다.")

    # 원본 파일 순서와 무관한 질의 순서
    queries = sorted(df["query"].unique())

    if len(queries) != 100:
        raise ValueError(f"예상 질의 100개, 실제 {len(queries)}개")

    if args.all:
        selected_queries = queries
    else:
        selected_queries = ["교회", "금고털이"]

    load_dotenv(ROOT / ".env", override=True)

    if not os.getenv("OPENAI_API_KEY"):
        raise EnvironmentError("OPENAI_API_KEY를 찾을 수 없습니다.")

    client = OpenAI()

    print("\n===== 키워드 후보 LLM 평가 =====")
    print(f"모델: {args.model}")
    print(f"프롬프트: {PROMPT_VERSION}")
    print(f"전체 후보: {len(df):,}쌍")
    print(f"실행 질의: {len(selected_queries)}개")
    print(f"모드: {'전체 평가' if args.all else '테스트'}")

    all_decisions = []

    for index, query in enumerate(queries, start=1):
        if query not in selected_queries:
            continue

        rows = df[df["query"] == query].to_dict("records")

        # 질의 내부 후보 순서만 재현 가능하게 셔플
        rng = random.Random(SEED + index)
        rng.shuffle(rows)

        cached = load_progress(index, query, rows, args.model)

        if cached is not None:
            print(
                f"[{index}/100] {query}: "
                f"저장된 결과 사용 ({len(cached)}쌍)"
            )
            all_decisions.extend(cached)
            continue

        print(
            f"[{index}/100] {query}: "
            f"LLM 판정 중 ({len(rows)}쌍)",
            flush=True,
        )

        results, usage = judge_query(
            client,
            args.model,
            query,
            rows,
        )

        save_progress(
            index,
            query,
            results,
            usage,
            args.model,
        )

        all_decisions.extend(results)

        print(
            f"  완료 | 토큰: {usage['total_tokens']}",
            flush=True,
        )

    if args.all:
        export_results(df, all_decisions)
    else:
        test_ids = {r["pair_id"] for r in all_decisions}
        test_df = df[df["pair_id"].isin(test_ids)].copy()

        verdicts = pd.DataFrame(all_decisions)

        test_df = test_df.merge(
            verdicts,
            on="pair_id",
            how="left",
            validate="one_to_one",
        )

        path = RESULTS / "judge_test.csv"

        test_df.to_csv(
            path,
            index=False,
            encoding="utf-8-sig",
        )

        print("\n===== 테스트 판정 분포 =====")
        print(test_df["label"].value_counts())
        print(f"저장: {path}")


if __name__ == "__main__":
    main()
