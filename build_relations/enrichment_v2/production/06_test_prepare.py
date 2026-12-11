import argparse
import sys

from pathlib import Path
from time import time_ns


ROOT = Path(__file__).resolve().parents[3]

sys.path.insert(0, str(ROOT))

from prepare_input import prepare_content


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--content-id",
        required=True,
        type=int,
    )

    parser.add_argument(
        "--wiki-policy",
        choices=["AUTO", "DB_ONLY"],
        default="DB_ONLY",
    )

    args = parser.parse_args()

    result = prepare_content(
        content_id=args.content_id,

        # 실제 DB Queue와 구분되는 테스트 ID
        preparation_id=f"test_{time_ns()}",

        attempt_no=1,

        wiki_policy=args.wiki_policy,
    )

    record = result["record"]

    print("\n=== 입력 생성 검증 ===")

    print("Content ID:", record["content_id"])

    print(
        "제목:",
        record["input_payload"]["title"],
    )

    print(
        "Wiki 상태:",
        result["wiki_status"],
    )

    print(
        "줄거리:",
        record["description_chars"],
        "자",
    )

    print(
        "Wikipedia:",
        record["wiki_chars"],
        "자",
    )

    print(
        "목차:",
        record["toc_chars"],
        "자",
    )

    print(
        "키워드 후보:",
        len(
            record["input_payload"][
                "source_keyword_candidates"
            ]
        ),
    )

    print(
        "Input hash:",
        record["input_hash"],
    )

    print(
        "Keyword mapping hash:",
        record["keyword_mapping_hash"],
    )

    print(
        "저장 위치:",
        result["input_path"],
    )

    print("\n입력 생성 완료")
    print("DB 변경 없음")
    print("LLM 호출 없음")


if __name__ == "__main__":
    main()