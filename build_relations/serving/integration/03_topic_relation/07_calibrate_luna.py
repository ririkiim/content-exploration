import os
import json
import argparse
import fcntl

from pathlib import Path
from collections import Counter
from datetime import datetime, timezone

from dotenv import load_dotenv
from openai import OpenAI


ROOT = Path(__file__).resolve().parents[4]

BASE = (
    ROOT
    / "build_relations/serving/integration/results"
    / "topic_relation_quality_v1"
)

OUTPUT = BASE / "luna_calibration_v1"

MODEL = "gpt-6-luna"

BASE_URL = (
    "https://factchat-cloud.mindlogic.ai/v1/gateway"
)

LABELS = {
    "DIRECT",
    "INDIRECT",
    "IRRELEVANT",
    "UNCERTAIN",
}

RISKS = {
    "NONE",
    "FALSE_MATCH",
    "POLYSEMY",
    "ENTITY_CONFUSION",
    "BROAD_RELATION",
    "RELATION_MISMATCH",
    "OTHER",
}

POSITIVE = {"DIRECT", "INDIRECT"}

MIN_BLOCK_DETECTED = 6
MAX_KEEP_LOST = 3

BLIND_FIELDS = {
    "review_id",
    "source_title",
    "target_title",
    "source_topic",
    "target_topic",
    "source_context",
    "target_context",
}


# ============================================================
# 1. 평가 프롬프트
# ============================================================

PROMPT = """
당신은 영화·드라마·도서 간 의미 기반 콘텐츠 탐색 시스템의 토픽 관계 품질 평가자입니다.

제공된 두 작품의 토픽 이름과 문맥을 비교하여, 해당 토픽 관계가 서로 다른 콘텐츠를 연결하는 탐색 경로로 적절한지 평가하세요.

두 토픽이 반드시 동일한 의미일 필요는 없습니다. 서로 다른 상황이나 시대를 다루더라도 의미 있는 공통 주제, 사회적 현상, 갈등 구조, 인물의 경험 등을 공유한다면 적절한 탐색 관계로 판단할 수 있습니다.

[판정 기준]

- DIRECT: 두 토픽이 구체적인 핵심 주제 또는 현상을 직접적으로 공유하며, 해당 관계를 통해 다른 작품을 탐색하는 것이 자연스러움.
- INDIRECT: 핵심 주제가 완전히 같지는 않지만 의미 있는 공통점이 존재하며, 새로운 관점의 콘텐츠 탐색에 활용할 수 있음.
- IRRELEVANT: 표면적으로 유사한 표현만 공유하거나 실제 문맥이 달라 의미 있는 탐색 관계로 보기 어려움.
- UNCERTAIN: 제공된 토픽 이름과 문맥만으로 관계의 적절성을 판단하기 어려움.

[위험 유형]

- NONE: 특별한 위험 없음
- FALSE_MATCH: 표면적인 문자열 또는 표현 유사성에 의한 잘못된 연결
- POLYSEMY: 다의성에 따른 의미 혼동
- ENTITY_CONFUSION: 서로 다른 인물, 사건, 장소 등의 혼동
- BROAD_RELATION: 지나치게 일반적이거나 추상적인 공통점
- RELATION_MISMATCH: 관계의 방향, 갈등 구조 또는 핵심 의미의 불일치
- OTHER: 기타 문제

[세부 규칙]

1. 토픽 이름뿐만 아니라 source_context와 target_context를 반드시 함께 고려하세요.
2. 작품의 유명도나 장르가 아닌 제공된 토픽 관계 자체를 평가하세요.
3. 작품의 배경 시대나 등장인물이 다르다는 이유만으로 부적절하다고 판단하지 마세요.
4. 사랑, 갈등, 성장, 상처 등 지나치게 일반적인 공통점만 존재하는 경우 적절한 관계로 판단하지 마세요.
5. 서로 다른 사례에서 동일한 사회적 현상이나 갈등 구조를 보여주는 관계는 허용하세요.
6. 제공된 문맥에 없는 내용을 추측하거나 외부 작품 지식을 근거로 사용하지 마세요.
7. 관련성 판단과 위험 유형을 구분하세요. 의미 있는 관계에도 위험 유형이 존재할 수 있습니다.
8. 각 관계를 독립적으로 평가하세요.
9. 모든 입력 관계를 빠짐없이 평가하세요.

[판단 질문]

첫 번째 작품에서 해당 토픽에 관심을 가진 사용자가 두 번째 작품의 토픽을 통해 의미 있는 추가 탐색을 할 수 있는가?

[출력 형식]

반드시 JSON 배열만 출력하세요.

각 객체에는 다음 네 필드만 포함하세요.

- review_id: 입력 ID를 그대로 유지
- label: DIRECT, INDIRECT, IRRELEVANT, UNCERTAIN 중 하나
- risk_type: NONE, FALSE_MATCH, POLYSEMY, ENTITY_CONFUSION, BROAD_RELATION, RELATION_MISMATCH, OTHER 중 하나
- reason: 판단 근거를 한국어 한 문장으로 작성

입력 순서와 review_id를 유지하고 누락, 중복 또는 임의의 ID 변경이 발생하지 않도록 하세요.
""".strip()


# ============================================================
# 2. 공통 함수
# ============================================================

def utc_now():

    return datetime.now(
        timezone.utc
    ).isoformat()


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def write_json(path, value):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp.open("w", encoding="utf-8") as f:

        json.dump(
            value,
            f,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, path)


def require(condition, message):

    if not condition:
        raise RuntimeError(message)


# ============================================================
# 3. 입력 데이터 검증
# ============================================================

def load_inputs():

    reference_rows = [

        json.loads(line)

        for line in (
            BASE / "merged_judgments.jsonl"
        ).read_text(
            encoding="utf-8"
        ).splitlines()

        if line.strip()
    ]

    reference = {
        row["review_id"]: row
        for row in reference_rows
    }

    require(
        len(reference_rows) == 80
        and len(reference) == 80,
        "참조 평가 건수 오류",
    )

    counts = Counter(
        row["consensus"]
        for row in reference_rows
    )

    require(
        counts == Counter({
            "KEEP": 61,
            "BLOCK": 8,
            "DISAGREE": 11,
        }),
        "참조 합의 판정 불일치",
    )

    batches = []
    seen = set()

    for i in range(1, 5):

        rows = read_json(
            BASE / f"blind_batch_{i:02d}.json"
        )

        require(
            len(rows) == 20,
            f"Batch {i}: 표본 수 오류",
        )

        for row in rows:

            require(
                set(row) == BLIND_FIELDS,
                "블라인드 필드 오류",
            )

            rid = row["review_id"]

            require(
                rid in reference
                and rid not in seen,
                f"잘못된 평가 ID: {rid}",
            )

            expected = {
                key: reference[rid][key]
                for key in BLIND_FIELDS
            }

            require(
                row == expected,
                f"참조 문맥 불일치: {rid}",
            )

            seen.add(rid)

        batches.append(rows)

    require(
        seen == set(reference),
        "전체 평가 ID 불일치",
    )

    return batches, reference


# ============================================================
# 4. 모델 응답 검증
# ============================================================

def validate_response(raw, inputs):

    choice = raw["choices"][0]

    require(
        choice["finish_reason"] == "stop",
        "모델 응답이 정상 종료되지 않음",
    )

    content = choice["message"]["content"]

    require(
        isinstance(content, str)
        and content.strip(),
        "빈 모델 응답",
    )

    content = content.strip()

    # JSON 코드 블록만 제거
    # 원본 응답은 별도로 보존

    if content.startswith("```json"):

        require(
            content.endswith("```"),
            "불완전한 JSON 코드 블록",
        )

        content = content[7:-3].strip()

    elif content.startswith("```"):

        require(
            content.endswith("```"),
            "불완전한 코드 블록",
        )

        content = content[3:-3].strip()

    rows = json.loads(content)

    require(
        isinstance(rows, list),
        "JSON 배열 형식 오류",
    )

    expected_ids = [
        row["review_id"] for row in inputs
    ]

    actual_ids = [
        row["review_id"] for row in rows
    ]

    require(
        expected_ids == actual_ids,
        "평가 ID 또는 순서 불일치",
    )

    for row in rows:

        require(
            set(row) == {
                "review_id",
                "label",
                "risk_type",
                "reason",
            },
            "출력 필드 오류",
        )

        require(
            row["label"] in LABELS,
            f"판정 오류: {row}",
        )

        require(
            row["risk_type"] in RISKS,
            f"위험 유형 오류: {row}",
        )

        require(
            isinstance(row["reason"], str)
            and row["reason"].strip(),
            "판정 근거 누락",
        )

    return rows


# ============================================================
# 5. 배치 평가
# ============================================================

def evaluate_batch(client, batch_no, inputs):

    folder = OUTPUT / f"batch_{batch_no:02d}"

    folder.mkdir(
        parents=True,
        exist_ok=True,
    )

    request_path = folder / "request.json"
    raw_path = folder / "response.json"
    result_path = folder / "judgments.json"

    request = {

        "model": MODEL,

        "messages": [
            {
                "role": "system",
                "content": PROMPT,
            },
            {
                "role": "user",
                "content": json.dumps(
                    inputs,
                    ensure_ascii=False,
                ),
            },
        ],

        "reasoning_effort": "low",

        "max_completion_tokens": 16000,
    }

    if request_path.exists():

        require(
            read_json(request_path) == request,
            "기존 요청과 현재 요청 불일치",
        )

    if raw_path.exists():

        print(
            f"[{batch_no}/4] "
            "기존 응답 재사용"
        )

        raw = read_json(raw_path)

    else:

        # 이전 API 호출이 중단되었을 수 있으므로
        # 자동 재호출 금지

        require(
            not request_path.exists(),
            "미완료 요청 발견: "
            f"{request_path}",
        )

        write_json(
            request_path,
            request,
        )

        print(
            f"[{batch_no}/4] "
            "Luna 평가 요청",
            flush=True,
        )

        response = (
            client.chat.completions.create(
                **request
            )
        )

        raw = response.model_dump(
            mode="json"
        )

        # 검증 전에 원본 및 사용량부터 저장

        write_json(
            raw_path,
            raw,
        )

    rows = validate_response(
        raw,
        inputs,
    )

    write_json(
        result_path,
        rows,
    )

    usage = raw.get("usage") or {}

    print("판정:", dict(Counter(
        row["label"] for row in rows
    )))

    print("사용량:", usage)

    return rows, usage


# ============================================================
# 6. 평가 지표
# ============================================================

def summarize(rows):

    keep = [
        r for r in rows
        if r["consensus"] == "KEEP"
    ]

    block = [
        r for r in rows
        if r["consensus"] == "BLOCK"
    ]

    disagree = [
        r for r in rows
        if r["consensus"] == "DISAGREE"
    ]

    tp = sum(
        r["luna"]["label"] == "IRRELEVANT"
        for r in block
    )

    fp = sum(
        r["luna"]["label"] == "IRRELEVANT"
        for r in keep
    )

    return {
        "n": len(rows),

        "reference_keep": len(keep),
        "reference_block": len(block),
        "reference_disagree": len(disagree),

        "block_detected": tp,
        "block_missed": len(block) - tp,

        "keep_lost": fp,
        "keep_preserved": len(keep) - fp,

        "block_detection_rate": (
            tp / len(block)
            if block else None
        ),

        "keep_loss_rate": (
            fp / len(keep)
            if keep else None
        ),

        "luna_labels": dict(Counter(
            r["luna"]["label"]
            for r in rows
        )),

        "uncertain_count": sum(
            r["luna"]["label"] == "UNCERTAIN"
            for r in rows
        ),

        "disagree_luna_labels": dict(Counter(
            r["luna"]["label"]
            for r in disagree
        )),
    }


def analyze(reference, judgments, usages):

    rows = [

        {
            **reference[rid],
            "luna": judgment,
        }

        for rid, judgment in judgments.items()
    ]

    require(
        len(rows) == 80,
        "최종 평가 수 불일치",
    )

    overall = summarize(rows)

    by_band = {

        band: summarize([
            r for r in rows
            if r["evaluation_band"] == band
        ])

        for band in (
            "CE_0_PLUS",
            "CE_MINUS_1",
            "CE_MINUS_2",
            "CE_MINUS_3",
        )
    }

    expansion = summarize([
        r for r in rows
        if r["score"] < -2
    ])

    primary = summarize([
        r for r in rows
        if r["score"] >= -2
    ])

    passed = (

        overall["block_detected"]
        >= MIN_BLOCK_DETECTED

        and overall["keep_lost"]
        <= MAX_KEEP_LOST

    )

    usage_total = {

        field: sum(
            (usage.get(field) or 0)
            for usage in usages
        )

        for field in (
            "prompt_tokens",
            "completion_tokens",
            "total_tokens",
        )
    }

    report = {

        "created_at": utc_now(),

        "model": MODEL,

        "evaluation_version":
            "topic-luna-calibration-v1",

        "sample_size": 80,

        "ce_baseline": {

            "threshold": -2,

            "block_detected": 4,
            "keep_lost": 12,
        },

        "acceptance_criteria": {

            "min_block_detected":
                MIN_BLOCK_DETECTED,

            "max_keep_lost":
                MAX_KEEP_LOST,
        },

        "overall": overall,

        "by_band": by_band,

        "primary": primary,

        "expansion": expansion,

        "usage": usage_total,

        "acceptance_passed": passed,

        "decision": (

            "REVIEW_SELECTIVE_APPLICATION"

            if passed else

            "KEEP_CE_POLICY"
        ),

        "population_weighted": False,

        "full_review_started": False,

        "db_changed": False,
    }

    write_json(
        OUTPUT / "calibration_summary.json",
        report,
    )

    write_json(
        OUTPUT / "merged_calibration.json",
        rows,
    )

    print("\n=== Luna 예비 평가 결과 ===")

    print(json.dumps(
        report,
        ensure_ascii=False,
        indent=2,
    ))

    print("\n=== Luna 오차단 사례 ===")

    for r in rows:

        if (
            r["consensus"] == "KEEP"
            and r["luna"]["label"] == "IRRELEVANT"
        ):

            print(
                r["review_id"],
                r["source_topic"],
                "↔",
                r["target_topic"],
            )

            print(r["luna"]["reason"])

    print("\n=== Luna 미탐지 사례 ===")

    for r in rows:

        if (
            r["consensus"] == "BLOCK"
            and r["luna"]["label"] != "IRRELEVANT"
        ):

            print(
                r["review_id"],
                r["source_topic"],
                "↔",
                r["target_topic"],
            )

            print(r["luna"]["reason"])

    print("\nDB 변경 없음")
    print("전수 평가 실행 없음")


# ============================================================
# 7. MAIN
# ============================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--execute",
        action="store_true",
    )

    args = parser.parse_args()

    batches, reference = load_inputs()

    print("=== B04 Luna 예비 평가 ===")
    print("모델:", MODEL)
    print("평가 대상:", len(reference))
    print("배치:", len(batches))
    print("최대 API 신규 요청:", 4)

    print(
        "채택 조건:",
        f"BLOCK 탐지 >= {MIN_BLOCK_DETECTED},",
        f"KEEP 손실 <= {MAX_KEEP_LOST}",
    )

    if not args.execute:

        print("\nDRY RUN")
        print("API 호출 없음")
        print("DB 변경 없음")

        return

    load_dotenv(ROOT / ".env")

    api_key = os.getenv("SOMSOM_API_KEY")

    require(
        bool(api_key),
        "SOMSOM_API_KEY 없음",
    )

    OUTPUT.mkdir(
        parents=True,
        exist_ok=True,
    )

    client = OpenAI(
        api_key=api_key,
        base_url=BASE_URL,
        max_retries=0,
        timeout=180.0,
    )

    lock_path = OUTPUT / "execution.lock"

    with lock_path.open("a+") as lock:

        fcntl.flock(
            lock.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )

        judgments = {}
        usages = []

        for i, batch in enumerate(
            batches,
            start=1,
        ):

            rows, usage = evaluate_batch(
                client,
                i,
                batch,
            )

            for row in rows:

                rid = row["review_id"]

                require(
                    rid not in judgments,
                    f"중복 평가 ID: {rid}",
                )

                judgments[rid] = row

            usages.append(usage)

        require(
            set(judgments) == set(reference),
            "전체 평가 ID 불일치",
        )

        analyze(
            reference,
            judgments,
            usages,
        )


if __name__ == "__main__":
    main()