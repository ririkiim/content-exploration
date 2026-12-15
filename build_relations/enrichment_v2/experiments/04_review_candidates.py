"""토픽-개념 검색 후보 LLM 블라인드 평가.

- 검색 방식 및 유사도 비공개
- 0/1/2 관련성 판정
- 배치 단위 API 호출
- 완료된 평가 체크포인트 저장
- 중단 후 재실행 가능
- DB 변경 없음
"""

import argparse
import csv
import hashlib
import json
import os

from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI


load_dotenv()


BASE_DIR = Path(
    "data/enrichment/enrichment_v2/"
    "experiments/search_modes"
)

DEFAULT_MODEL = os.getenv(
    "OPENAI_MODEL",
    "gpt-5.6",
)

PROMPT_VERSION = "topic-relevance-blind-v1"

BATCH_SIZE = 20


# ==========================================
# 01. 평가 프롬프트
# ==========================================

SYSTEM_PROMPT = """
당신은 영화·드라마·도서 간 의미 기반 탐색
시스템의 토픽-개념 관계 평가자입니다.

각 입력 행을 독립적으로 평가하세요.

평가 목적은 두 표현이 완전히 동일한 개념인지
판단하는 것이 아닙니다.

사용자가 해당 토픽에 관심을 가졌을 때,
후보 개념을 통해 다른 콘텐츠로 탐색을
확장하는 것이 의미적으로 적절한지 평가합니다.

[평가 기준]

2점:
토픽의 핵심 의미와 직접적으로 관련되며
구체적인 탐색 가치가 높습니다.

1점:
토픽과 의미적으로 관련되지만 간접적이거나
범위가 넓어 탐색 구분력이 낮습니다.

0점:
토픽과 관련이 없거나 표면적인 단어 유사성만
존재하거나 의미가 잘못 연결되었습니다.

[주의사항]

1. 완전히 동일한 개념일 필요는 없습니다.

2. 상위 개념, 하위 개념, 관련 사회적 현상,
   인간 경험도 평가할 수 있습니다.

3. 작품에 함께 등장할 법한 소재라는 이유만으로
   높은 점수를 부여하지 마세요.

4. context는 토픽의 의미를 명확하게 이해하는
   데 사용합니다.

5. context에 등장하는 직업, 장소, 인물 등이
   토픽의 핵심 의미와 관련 없다면
   높은 점수를 부여하지 마세요.

6. 차별의 대상이나 상황이 서로 다른 경우,
   공통된 사회적 의미와 차이점을 고려하세요.

7. 한국어와 영어의 표현 차이는
   감점 사유가 아닙니다.

8. 추측한 검색 방식, 유사도, 신규성은
   평가에 반영하지 마세요.

9. 후보가 기존에 존재하던 키워드인지,
   새롭게 발견한 키워드인지는 중요하지 않습니다.
   오직 의미적 관련성만 평가합니다.

10. 표현이 짧거나 일반적이라는 이유만으로
    자동으로 높은 점수를 부여하지 마세요.

11. 모든 입력 행에 동일한 기준을 적용하세요.

[입력]

review_id
topic
context
candidate_label

[출력]

반드시 JSON 객체로 반환하세요.

{
    "reviews": [
        {
            "review_id": "입력 ID 그대로",
            "relevance": 0,
            "review_note": "구체적이고 짧은 판정 이유"
        }
    ]
}

모든 입력 ID에 대해 정확히 하나의 결과를
반환해야 합니다.

ID를 변경하거나 누락하거나 중복하지 마세요.
""".strip()


# ==========================================
# 02. 평가 대상 파일 선택
# ==========================================

def resolve_review_file(
    content_id,
    review_file=None,
):

    if review_file:

        path = Path(review_file)

        if not path.is_file():
            raise FileNotFoundError(path)

        return path

    folder = BASE_DIR / str(content_id)

    files = sorted(
        folder.glob(
            "*/top_10/*/blind_review.csv"
        )
    )

    if not files:
        raise FileNotFoundError(
            "blind_review.csv 없음"
        )

    if len(files) > 1:

        print("발견된 평가 파일:")

        for path in files:
            print(path)

        raise ValueError(
            "평가 파일이 여러 개입니다. "
            "--review-file을 지정하세요."
        )

    return files[0]


def load_review_rows(path):

    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:

        reader = csv.DictReader(f)
        rows = list(reader)

    required = {
        "review_id",
        "topic",
        "context",
        "candidate_label",
        "relevance",
        "review_note",
    }

    if not rows:
        raise ValueError("평가 대상 없음")

    if not required.issubset(rows[0]):
        raise ValueError("평가표 컬럼 오류")

    ids = [
        row["review_id"]
        for row in rows
    ]

    if len(set(ids)) != len(ids):
        raise ValueError("중복 review_id")

    for row in rows:

        for key in (
            "review_id",
            "topic",
            "candidate_label",
        ):

            if not row[key].strip():
                raise ValueError(
                    f"필수값 누락: {key}"
                )

    return rows


# ==========================================
# 03. GPT에 전달할 데이터
# ==========================================

def prepare_batch(rows):

    # 허용된 컬럼만 전달
    # 검색 방식, 순위, Anchor, 유사도는 제외

    return [

        {
            "review_id": row["review_id"],
            "topic": row["topic"],
            "context": row["context"],
            "candidate_label": (
                row["candidate_label"]
            ),
        }

        for row in rows
    ]


# ==========================================
# 04. 재현성 기록
# ==========================================

def sha256_json(data):

    encoded = json.dumps(
        data,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")

    return hashlib.sha256(
        encoded
    ).hexdigest()


def build_config(rows, model, batch_size):

    payload = {
        "prompt_version": PROMPT_VERSION,

        "model": model,

        "batch_size": batch_size,

        "system_prompt": SYSTEM_PROMPT,

        "response_format": "json_object",

        "temperature": (
            None
            if model.startswith("gpt-5.6")
            else 0
        ),

        "input_hash": sha256_json(
            prepare_batch(rows)
        ),
    }

    payload["config_hash"] = sha256_json(
        payload
    )

    return payload


def write_json(path, data):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    temp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    temp.replace(path)


# ==========================================
# 05. 체크포인트
# ==========================================

def load_checkpoint(path):

    completed = {}

    if not path.exists():
        return completed

    with path.open(
        encoding="utf-8"
    ) as f:

        for line in f:

            if not line.strip():
                continue

            row = json.loads(line)

            rid = row["review_id"]

            if rid in completed:
                raise ValueError(
                    f"체크포인트 중복 ID: {rid}"
                )

            completed[rid] = row

    return completed


def append_checkpoint(path, rows):

    with path.open(
        "a",
        encoding="utf-8",
    ) as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                )
                + "\n"
            )

        f.flush()
        os.fsync(f.fileno())


# ==========================================
# 06. GPT 응답 검증
# ==========================================

def validate_response(raw, batch):

    data = json.loads(raw)

    if not isinstance(data, dict):
        raise ValueError("JSON 객체가 아님")

    reviews = data.get("reviews")

    if not isinstance(reviews, list):
        raise ValueError("reviews 배열 없음")

    expected_ids = {
        row["review_id"]
        for row in batch
    }

    returned_ids = set()

    validated = []

    for row in reviews:

        if not isinstance(row, dict):
            raise ValueError("잘못된 평가 객체")

        rid = row.get("review_id")

        relevance = row.get("relevance")

        note = row.get("review_note")

        if rid not in expected_ids:
            raise ValueError(
                f"알 수 없는 ID: {rid}"
            )

        if rid in returned_ids:
            raise ValueError(
                f"중복 반환 ID: {rid}"
            )

        if (
            type(relevance) is not int
            or relevance not in (0, 1, 2)
        ):

            raise ValueError(
                f"잘못된 relevance: {relevance}"
            )

        if (
            not isinstance(note, str)
            or not note.strip()
        ):

            raise ValueError(
                f"판정 근거 누락: {rid}"
            )

        returned_ids.add(rid)

        validated.append({
            "review_id": rid,
            "relevance": relevance,
            "review_note": note.strip(),
        })

    if returned_ids != expected_ids:

        missing = (
            expected_ids - returned_ids
        )

        raise ValueError(
            f"평가 누락: {missing}"
        )

    return validated


# ==========================================
# 07. API 호출
# ==========================================

def evaluate_batch(
    client,
    model,
    batch,
    audit_dir,
):

    payload = {
        "candidates": prepare_batch(batch)
    }

    request = {

        "model": model,

        "messages": [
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

        "response_format": {
            "type": "json_object"
        },
    }

    if not model.startswith("gpt-5.6"):
        request["temperature"] = 0

    batch_id = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    audit_path = (
        audit_dir / f"{batch_id}.json"
    )

    audit = {
        "batch_id": batch_id,
        "status": "STARTED",
        "request": request,
    }

    write_json(audit_path, audit)

    try:

        response = (
            client.chat.completions.create(
                **request
            )
        )

        raw = (
            response.choices[0]
            .message.content
        )

        finish_reason = (
            response.choices[0]
            .finish_reason
        )

        audit.update({

            "response_id": response.id,

            "response_model": response.model,

            "finish_reason": finish_reason,

            "raw_response": raw,

            "usage": (
                response.usage.model_dump()
                if response.usage
                else {}
            ),
        })

        write_json(audit_path, audit)

        if finish_reason != "stop":
            raise ValueError(
                f"finish_reason: {finish_reason}"
            )

        if not raw:
            raise ValueError("빈 응답")

        reviews = validate_response(
            raw,
            batch,
        )

        audit["status"] = "SUCCESS"

        audit["validated_reviews"] = (
            reviews
        )

        write_json(audit_path, audit)

        return reviews

    except Exception as e:

        audit["status"] = "FAILED"

        audit["error"] = str(e)

        write_json(audit_path, audit)

        raise


# ==========================================
# 08. 최종 CSV 저장
# ==========================================

def save_reviewed_csv(
    path,
    original_rows,
    completed,
):

    output_rows = []

    for row in original_rows:

        result = completed.get(
            row["review_id"]
        )

        if result is None:
            raise ValueError(
                "아직 미완료 평가 존재"
            )

        output_rows.append({

            **row,

            "relevance": (
                result["relevance"]
            ),

            "review_note": (
                result["review_note"]
            ),
        })

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:

        writer = csv.DictWriter(
            f,
            fieldnames=list(
                original_rows[0].keys()
            ),
        )

        writer.writeheader()

        writer.writerows(output_rows)


# ==========================================
# 09. 평가 통계
# ==========================================

def summarize(completed):

    counts = {
        "0": 0,
        "1": 0,
        "2": 0,
    }

    for row in completed.values():

        counts[
            str(row["relevance"])
        ] += 1

    return {

        "reviewed_count": len(completed),

        "relevance_counts": counts,

        "evaluator": "LLM",

        "human_verified": False,

        "prompt_version": PROMPT_VERSION,
    }


# ==========================================
# 10. 실행
# ==========================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        type=int,
        required=True,
    )

    parser.add_argument(
        "--review-file",
        default=None,
    )

    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
    )

    parser.add_argument(
        "--batch-size",
        type=int,
        default=BATCH_SIZE,
    )

    parser.add_argument(
        "--max-batches",
        type=int,
        default=None,
    )

    parser.add_argument(
        "--run",
        action="store_true",
    )

    args = parser.parse_args()

    if args.batch_size < 1:
        raise ValueError("잘못된 batch-size")

    if (
        args.max_batches is not None
        and args.max_batches < 1
    ):
        raise ValueError("잘못된 max-batches")

    review_path = resolve_review_file(
        args.content_id,
        args.review_file,
    )

    rows = load_review_rows(
        review_path
    )

    config = build_config(
        rows,
        args.model,
        args.batch_size,
    )

    output_dir = (
        review_path.parent
        / "llm_review"
        / config["config_hash"][:16]
    )

    checkpoint_path = (
        output_dir / "checkpoint.jsonl"
    )

    completed = load_checkpoint(
        checkpoint_path
    )

    valid_ids = {
        row["review_id"]
        for row in rows
    }

    if not set(completed).issubset(valid_ids):

        raise ValueError(
            "체크포인트와 입력 데이터 불일치"
        )

    pending = [

        row

        for row in rows

        if row["review_id"] not in completed
    ]

    batch_count = (
        len(pending) + args.batch_size - 1
    ) // args.batch_size

    print("=== 평가 실행 계획 ===")

    print("평가 파일:", review_path)
    print("평가 대상:", len(rows))
    print("이미 완료:", len(completed))
    print("남은 평가:", len(pending))
    print("모델:", args.model)
    print("프롬프트:", PROMPT_VERSION)
    print("배치 크기:", args.batch_size)
    print("남은 배치:", batch_count)
    print("저장 위치:", output_dir)

    if not args.run:

        print("\nDRY RUN")
        print("API 호출 없음")

        return

    output_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    audit_dir = output_dir / "audit"

    audit_dir.mkdir(
        exist_ok=True,
    )

    config_path = (
        output_dir / "config.json"
    )

    if config_path.exists():

        existing = json.loads(
            config_path.read_text(
                encoding="utf-8"
            )
        )

        if existing != config:
            raise ValueError(
                "기존 평가 설정 불일치"
            )

    else:

        write_json(
            config_path,
            config,
        )

    client = OpenAI(
        timeout=180,
        max_retries=2,
    )

    executed_batches = 0

    for start in range(
        0,
        len(pending),
        args.batch_size,
    ):

        if (
            args.max_batches is not None

            and executed_batches
            >= args.max_batches
        ):
            break

        batch = pending[
            start:start + args.batch_size
        ]

        reviews = evaluate_batch(
            client,
            args.model,
            batch,
            audit_dir,
        )

        append_checkpoint(
            checkpoint_path,
            reviews,
        )

        for row in reviews:

            completed[
                row["review_id"]
            ] = row

        executed_batches += 1

        print(
            f"[완료] {len(completed)}"
            f"/{len(rows)}"
        )

    summary = summarize(completed)

    write_json(
        output_dir / "summary.json",
        summary,
    )

    print("\n=== 현재 평가 결과 ===")

    print(json.dumps(
        summary,
        ensure_ascii=False,
        indent=2,
    ))

    if len(completed) == len(rows):

        final_path = (
            output_dir / "reviewed.csv"
        )

        save_reviewed_csv(
            final_path,
            rows,
            completed,
        )

        print("\n전체 평가 완료")
        print("결과 파일:", final_path)

    else:

        print("\n일부 평가 완료")
        print("재실행하면 남은 행부터 진행")

    print("DB 변경 없음")


if __name__ == "__main__":
    main()