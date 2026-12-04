
import os
import re
import json
import html
import runpy
import unicodedata

from pathlib import Path
from itertools import groupby
from collections import Counter, defaultdict


BASE_DIR = Path(__file__).resolve().parent
RESULT_DIR = BASE_DIR / "results"

INPUT = RESULT_DIR / "book_editions_v1.jsonl"
OUTPUT = RESULT_DIR / "book_editions_v1_screened.jsonl"

# 기존 대표 판본 선정 함수 재사용
module = runpy.run_path(
    str(BASE_DIR / "06_group_book_editions.py")
)

representative_rank = module["representative_rank"]
make_group_id = module["make_group_id"]


def normalize_text(value):
    text = html.unescape(str(value or ""))
    text = unicodedata.normalize("NFKC", text)

    text = re.sub(
        r"<br\s*/?>", "\n", text, flags=re.I
    )
    text = re.sub(r"<[^>]+>", "", text)

    return text.strip().casefold()


def evidence_key(row):

    toc = normalize_text(
        row.get("table_of_contents")
    )

    description = normalize_text(
        row.get("description")
    )

    toc_lines = {
        re.sub(r"\s+", "", line)
        for line in toc.splitlines()
        if line.strip()
    }

    toc = re.sub(r"\s+", "", toc)
    description = re.sub(r"\s+", "", description)

    # 짧거나 일반적인 목차만 있는 경우
    # 동일 작품 근거로 사용하지 않음
    if len(toc) < 80 or len(toc_lines) < 4:
        return None

    if len(description) < 50:
        return None

    return toc, description


def read_rows():
    with INPUT.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


def main():

    stats = Counter()
    seen_isbns = set()
    seen_groups = set()
    output_groups = set()

    temp = OUTPUT.with_suffix(".jsonl.tmp")

    with temp.open("w", encoding="utf-8") as f:

        for old_id, items in groupby(
            read_rows(),
            key=lambda row: row["group_id"]
        ):

            editions = list(items)

            if old_id in seen_groups:
                raise ValueError(
                    f"입력 그룹 중복: {old_id}"
                )

            seen_groups.add(old_id)

            stats["input_editions"] += len(editions)
            stats["input_works"] += 1

            # 단일 판본 작품은 그대로 유지
            if len(editions) == 1:

                partitions = [
                    (
                        old_id,
                        editions,
                        editions[0]["group_reason"]
                    )
                ]

            else:

                stats["screened_groups"] += 1
                stats["screened_editions"] += len(editions)

                buckets = defaultdict(list)

                for row in editions:

                    evidence = evidence_key(row)

                    if evidence is None:

                        key = ("single", row["isbn13"])
                        stats["insufficient_evidence"] += 1

                    else:

                        key = ("evidence", evidence)

                    buckets[key].append(row)

                partitions = []

                for key, bucket in buckets.items():

                    if len(bucket) > 1:

                        new_id = make_group_id(
                            ("screened_work", old_id, key)
                        )

                        reason = "CONTENT_EVIDENCE_MATCH"

                        stats["retained_multi_groups"] += 1

                    else:

                        new_id = make_group_id(
                            ("single", bucket[0]["isbn13"])
                        )

                        reason = "CONTENT_MATCH_NOT_CONFIRMED"

                        stats["separated_editions"] += 1

                    partitions.append(
                        (new_id, bucket, reason)
                    )

                if len(partitions) > 1:

                    stats["split_groups"] += 1

                    print(
                        f"[SPLIT] {editions[0]['title']} | "
                        f"{len(editions)}개 판본 -> "
                        f"{len(partitions)}개 작품"
                    )

            # 대표 판본 재선정 및 결과 저장
            for group_id, bucket, reason in partitions:

                if group_id in output_groups:
                    raise ValueError(
                        f"출력 그룹 ID 충돌: {group_id}"
                    )

                output_groups.add(group_id)

                bucket.sort(key=representative_rank)

                stats["output_works"] += 1

                for index, row in enumerate(bucket):

                    isbn = row["isbn13"]

                    if isbn in seen_isbns:
                        raise ValueError(
                            f"중복 ISBN: {isbn}"
                        )

                    seen_isbns.add(isbn)

                    row["previous_group_id"] = old_id
                    row["previous_group_reason"] = (
                        row["group_reason"]
                    )

                    row["group_id"] = group_id
                    row["group_reason"] = reason
                    row["group_size"] = len(bucket)

                    row["is_representative"] = (
                        index == 0
                    )

                    stats["output_editions"] += 1

                    if index == 0:
                        stats["representatives"] += 1

                    f.write(
                        json.dumps(
                            row,
                            ensure_ascii=False
                        ) + "\n"
                    )

        if (
            stats["input_editions"]
            != stats["output_editions"]
        ):
            raise RuntimeError("판본 수 불일치")

        if (
            stats["output_works"]
            != stats["representatives"]
        ):
            raise RuntimeError("대표 판본 수 불일치")

        f.flush()
        os.fsync(f.fileno())

    os.replace(temp, OUTPUT)

    print("\n=== 판본 내용 검사 결과 ===")

    for key, value in stats.items():
        print(f"{key:<30} {value:>10,}")

    print(
        "\n최종 통합 감소 수:",
        stats["output_editions"] - stats["output_works"]
    )

    print("\n저장 완료:", OUTPUT)


if __name__ == "__main__":
    main()
