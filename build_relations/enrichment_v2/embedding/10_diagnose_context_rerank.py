import importlib.util
import json
import os
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import psycopg
import torch
from psycopg.rows import dict_row
from sentence_transformers import SentenceTransformer


ROOT = Path(__file__).resolve().parents[3]

OUTPUT_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/evaluations"
    / "evaluation_1/context_rerank"
)

RUN_ID = 1
LENGTHS = (128, 512)

HUB_TOPICS = {
    158: 511,
    1398: 523,
    1861: 511,
}


# ==================================================
# 1. 기존 임베딩 모듈 재사용
# ==================================================

spec = importlib.util.spec_from_file_location(
    "base_embedding",
    Path(__file__).with_name("01_embed_topics.py"),
)

base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)

# 긴 줄거리 임베딩 시 메모리 부담 완화
base.BATCH_SIZE = 8


# ==================================================
# 2. 기존 사례 고정
# ==================================================

# 첫 번째 사례 16개
# topic_id, target_title, Claude의 기존 예비 판정
# 줄거리 없이 평가한 판정이므로 성능 계산에는 사용하지 않음

FIRST_CASES = [
    (276, "진공의 방", "INDIRECT"),
    (182, "천하무적", "DIRECT"),
    (182, "약혼", "DIRECT"),
    (182, "설로혈로", "DIRECT"),
    (1083, "아빠는 보디가드", "WEAK"),
    (6, "고스트 맘마", "INDIRECT"),
    (1565, "겨울나무", "DIRECT"),
    (280, "쥐띠부인", "WEAK"),
    (158, "팔없는 검객", "WEAK"),
    (1861, "대도전", "INDIRECT"),
    (398, "네 쌍둥이 자살", "WEAK"),
    (158, "홍콩의 애꾸눈", "WEAK"),
    (1814, "4.3희생자 화북천 암매장지 발굴기록-해원(解寃)", "WEAK"),
    (1000, "안중근", "INDIRECT"),
    (1513, "그 어둠에 사랑이", "DIRECT"),
    (455, "연인들", "WEAK"),
]

# 두 번째 사례 14개
# topic_id, target_id, GPT 판정, Claude 판정

SECOND_CASES = [
    (276, 56335, "WEAK", "WEAK"),
    (182, 46580, "DIRECT", "DIRECT"),
    (178, 77830, "DIRECT", "DIRECT"),
    (6, 45380, "INDIRECT", "INDIRECT"),
    (2, 57987, "WEAK", "WEAK"),
    (36, 79044, "DIRECT", "DIRECT"),
    (1861, 48824, "WEAK", "WEAK"),
    (447, 65354, "DIRECT", "INDIRECT"),
    (1266, 47709, "DIRECT", "INDIRECT"),
    (976, 66449, "INDIRECT", "INDIRECT"),
    (478, 48969, "WEAK", "WEAK"),
    (980, 79496, "DIRECT", "DIRECT"),
    (1546, 49932, "INDIRECT", "INDIRECT"),
    (973, 45828, "DIRECT", "WEAK"),
]


# ==================================================
# 3. 기존 B03 연결 데이터 조회
# ==================================================

def load_rows():

    topic_ids = sorted(
        {x[0] for x in FIRST_CASES}
        | {x[0] for x in SECOND_CASES}
        | set(HUB_TOPICS)
    )

    with psycopg.connect(
        os.environ["ENRICHMENT_DB_DSN"],
        row_factory=dict_row,
    ) as conn:

        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(
            "SET LOCAL statement_timeout = '180s'"
        )

        return conn.execute("""
            WITH accepted AS (
                SELECT DISTINCT
                    c.topic_id,
                    c.concept_id
                FROM enrichment.topic_concept_candidate c
                JOIN enrichment.topic_concept_evidence e
                  ON e.candidate_id = c.candidate_id
                WHERE e.run_id = %s
                  AND e.method IN ('EXACT', 'NORMALIZED')
                  AND c.topic_id = ANY(%s)
            ),

            df AS (
                SELECT
                    concept_id,
                    COUNT(DISTINCT content_id) AS df
                FROM dictionary_v2.content_concept_v1
                GROUP BY concept_id
            ),

            mapped AS (
                SELECT
                    a.topic_id,
                    a.concept_id,
                    i.content_id AS source_id
                FROM accepted a
                JOIN enrichment.topic_candidate t
                  ON t.topic_id = a.topic_id
                JOIN enrichment.extraction_run r
                  ON r.run_id = t.run_id
                 AND r.status = t.run_status
                JOIN enrichment.extraction_job j
                  ON j.job_id = r.job_id
                JOIN enrichment.content_input i
                  ON i.input_id = j.input_id
            ),

            matches AS (
                SELECT
                    m.topic_id,
                    m.source_id,
                    d.content_id AS target_id,

                    COUNT(DISTINCT m.concept_id)
                        AS matched_concepts,

                    MIN(df.df) AS min_df,

                    STRING_AGG(
                        DISTINCT c.concept_label,
                        ' | '
                    ) AS concepts

                FROM mapped m
                JOIN dictionary_v2.content_concept_v1 d
                  ON d.concept_id = m.concept_id
                JOIN dictionary_v2.concept c
                  ON c.concept_id = m.concept_id
                JOIN df
                  ON df.concept_id = m.concept_id

                WHERE m.source_id <> d.content_id

                GROUP BY
                    m.topic_id,
                    m.source_id,
                    d.content_id
            )

            SELECT
                m.*,

                a.title AS source_title,
                a.release_year AS source_year,

                t.original_name AS topic_name,
                t.context_text,

                b.title AS target_title,
                b.release_year AS target_year,
                b.content_type AS target_type,

                CASE
                    WHEN m.min_df <= 100
                      OR m.matched_concepts >= 2
                    THEN 'PRIORITY'
                    ELSE 'BROAD'
                END AS link_group,

                COALESCE(
                    NULLIF(BTRIM(md.overview), ''),
                    NULLIF(BTRIM(td.overview), '')
                ) AS target_description

            FROM matches m
            JOIN enrichment.topic_candidate t
              USING (topic_id)
            JOIN public.content a
              ON a.content_id = m.source_id
            JOIN public.content b
              ON b.content_id = m.target_id
            LEFT JOIN public.movie_detail md
              ON md.content_id = m.target_id
             AND b.content_type = 'movie'
            LEFT JOIN public.tv_detail td
              ON td.content_id = m.target_id
             AND b.content_type = 'tv'

            ORDER BY m.topic_id, m.target_id
        """, (RUN_ID, topic_ids)).fetchall()


# ==================================================
# 4. 사례 및 허브 토픽 선택
# ==================================================

def select_cases(rows):

    cases = []

    for number, (topic_id, title, label) in enumerate(
        FIRST_CASES, 1
    ):

        found = [
            r for r in rows
            if r["topic_id"] == topic_id
            and r["target_title"] == title
        ]

        if len(found) != 1:
            raise RuntimeError(
                f"첫 번째 사례 {number}: "
                f"{topic_id}, {title}, "
                f"매칭 {len(found)}건"
            )

        cases.append({
            **found[0],
            "case_id": f"A{number:02d}",
            "claude_old_label": label,
            "label_status": "KEYWORDS_ONLY",
        })

    for number, (
        topic_id,
        target_id,
        gpt_label,
        claude_label,
    ) in enumerate(SECOND_CASES, 1):

        found = [
            r for r in rows
            if r["topic_id"] == topic_id
            and r["target_id"] == target_id
        ]

        if len(found) != 1:
            raise RuntimeError(
                f"두 번째 사례 {number}: "
                f"매칭 {len(found)}건"
            )

        cases.append({
            **found[0],
            "case_id": f"B{number:02d}",
            "gpt_label": gpt_label,
            "claude_label": claude_label,
            "label_status": "OVERVIEW_AVAILABLE",
        })

    return cases


def pair_key(row):
    return (
        row["topic_id"],
        row["target_id"],
    )


def select_hubs(rows):

    hubs = {}

    for topic_id, expected in HUB_TOPICS.items():

        found = [
            r for r in rows
            if r["topic_id"] == topic_id
        ]

        print(
            f"허브 {topic_id}: "
            f"{len(found)}편 / 기존 {expected}편"
        )

        if len(found) != expected:
            print("[주의] 기존 측정값과 차이 발생")

        hubs[topic_id] = found

    return hubs


# ==================================================
# 5. 토픽명, 문맥, 줄거리 임베딩
# ==================================================

def topic_inputs(row):

    name = row["topic_name"].strip()

    context = (
        row["context_text"] or ""
    ).strip()

    return {
        "name": name,
        "context": context,
        "name_context": (
            f"{name}\n{context}"
            if context else name
        ),
    }


def calculate_scores(model, rows, length):

    model.max_seq_length = length

    texts = []

    for row in rows:

        description = (
            row["target_description"] or ""
        ).strip()

        if not description:
            continue

        inputs = topic_inputs(row)

        texts.extend(
            value for value in inputs.values()
            if value
        )

        texts.append(description)

    texts = list(dict.fromkeys(texts))

    vectors = base.encode(
        model,
        texts,
        f"MAX_LENGTH_{length}",
    )

    index = {
        text: i
        for i, text in enumerate(texts)
    }

    scores = {}

    for row in rows:

        description = (
            row["target_description"] or ""
        ).strip()

        if not description:
            continue

        target_vector = vectors[
            index[description]
        ]

        result = {}

        for kind, text in topic_inputs(row).items():

            if not text:
                result[kind] = None
                continue

            result[kind] = round(
                float(np.dot(
                    vectors[index[text]],
                    target_vector,
                )),
                6,
            )

        scores[pair_key(row)] = result

    return scores


# ==================================================
# 6. 기존 평가와 임베딩 점수 비교
# ==================================================

def compare_labels(cases, scores):

    result = []

    # 줄거리를 확보하고 평가했던 14개만 사용
    # 첫 번째 16개는 별도 재검토 전까지 제외

    for length in LENGTHS:

        for mode in (
            "name",
            "context",
            "name_context",
        ):

            for reviewer in (
                "gpt_label",
                "claude_label",
            ):

                positive = []
                negative = []

                for case in cases:

                    label = case.get(reviewer)

                    score = (
                        scores[length]
                        .get(pair_key(case), {})
                        .get(mode)
                    )

                    if score is None:
                        continue

                    if label in (
                        "DIRECT",
                        "INDIRECT",
                    ):
                        positive.append(score)

                    elif label == "WEAK":
                        negative.append(score)

                if not positive or not negative:
                    continue

                # 좋은 사례가 약한 사례보다
                # 높은 점수를 받는 비율
                auc = np.mean([
                    1.0 if p > n
                    else 0.5 if p == n
                    else 0.0
                    for p in positive
                    for n in negative
                ])

                result.append({
                    "max_length": length,
                    "mode": mode,
                    "reviewer": reviewer,
                    "positive_count": len(positive),
                    "negative_count": len(negative),
                    "positive_mean": round(
                        float(np.mean(positive)), 6
                    ),
                    "negative_mean": round(
                        float(np.mean(negative)), 6
                    ),
                    "auc": round(float(auc), 6),
                })

    return result


# ==================================================
# 7. Main
# ==================================================

def main():

    rows = load_rows()

    cases = select_cases(rows)
    hubs = select_hubs(rows)

    # 같은 토픽-작품 연결은 한 번만 처리
    selected = {
        pair_key(r): r
        for r in cases
    }

    for hub_rows in hubs.values():
        for row in hub_rows:
            selected[pair_key(row)] = row

    selected = list(selected.values())

    descriptions = list(dict.fromkeys(
        r["target_description"].strip()
        for r in selected
        if r["target_description"]
        and r["target_description"].strip()
    ))

    print("\n=== 실험 대상 ===")
    print("기존 사례:", len(cases))
    print("고유 연결:", len(selected))
    print("고유 줄거리:", len(descriptions))

    print(
        "기존 사례 줄거리 확보:",
        sum(
            bool(r["target_description"])
            for r in cases
        ),
    )

    device = (
        "mps"
        if torch.backends.mps.is_available()
        else "cpu"
    )

    print("\n=== 모델 로드 ===")
    print("모델:", base.MODEL_ID)
    print("Revision:", base.REVISION)
    print("Device:", device)

    model = SentenceTransformer(
        base.MODEL_ID,
        revision=base.REVISION,
        device=device,
        local_files_only=True,
    )

    model.float()

    # 줄거리 토큰 길이 확인
    lengths = [
        len(model.tokenizer(
            text,
            truncation=False,
            verbose=False,
        )["input_ids"])
        for text in descriptions
    ]

    length_stats = {
        "unique_descriptions": len(lengths),
        "over_128": sum(x > 128 for x in lengths),
        "over_512": sum(x > 512 for x in lengths),
        "max_tokens": max(lengths, default=0),
    }

    print("\n=== 줄거리 토큰 분포 ===")
    print(length_stats)

    scores = {}

    for length in LENGTHS:

        scores[length] = calculate_scores(
            model,
            selected,
            length,
        )

    def attach_scores(row):

        return {
            **row,
            "scores": {
                str(length): scores[length].get(
                    pair_key(row)
                )
                for length in LENGTHS
            },
        }

    # ----------------------------------------------
    # 실험 A: 기존 30개 사례
    # ----------------------------------------------

    case_results = [
        attach_scores(row)
        for row in cases
    ]

    print("\n=== 기존 사례 유사도 ===")

    for row in case_results:

        print(
            row["case_id"],
            "|", row["source_title"],
            "->", row["target_title"],
            "| DF", row["min_df"],
            "|", row["link_group"],
        )

        print("128:", row["scores"]["128"])
        print("512:", row["scores"]["512"])

    label_results = compare_labels(
        cases,
        scores,
    )

    print("\n=== 기존 판정과 유사도 비교 ===")

    for row in label_results:
        print(row)

    # ----------------------------------------------
    # 실험 B: 동일 토픽 내 작품 순위
    # ----------------------------------------------

    hub_results = []

    for topic_id, hub_rows in hubs.items():

        valid = [
            attach_scores(r)
            for r in hub_rows
            if pair_key(r) in scores[128]
            and pair_key(r) in scores[512]
        ]

        def rank(length):

            return sorted(
                valid,
                key=lambda r: (
                    -r["scores"][str(length)][
                        "name_context"
                    ],
                    r["target_id"],
                ),
            )

        ranked128 = rank(128)
        ranked512 = rank(512)

        position128 = {
            r["target_id"]: i
            for i, r in enumerate(ranked128, 1)
        }

        for i, row in enumerate(ranked512, 1):

            row["rank_512"] = i
            row["rank_128"] = position128[
                row["target_id"]
            ]

        overlap = len(
            {r["target_id"] for r in ranked128[:10]}
            & {r["target_id"] for r in ranked512[:10]}
        )

        print(f"\n=== 허브 토픽 {topic_id} ===")

        if hub_rows:
            print(hub_rows[0]["topic_name"])
            print(hub_rows[0]["context_text"])

        print("전체 대상:", len(hub_rows))
        print("줄거리 확보:", len(valid))
        print("128/512 상위 10개 중복:", overlap)

        for title, group in (
            ("TOP 10", ranked512[:10]),
            ("BOTTOM 10", ranked512[-10:]),
        ):

            print(f"\n--- {title} ---")

            for row in group:

                print(
                    f"\n순위 {row['rank_512']} "
                    f"(128 순위 {row['rank_128']})"
                )

                print(
                    row["target_title"],
                    row["target_year"],
                )

                print("개념:", row["concepts"])
                print("점수:", row["scores"]["512"])

                print(
                    "줄거리:",
                    row["target_description"][:350],
                )

        hub_results.append({
            "topic_id": topic_id,
            "total_targets": len(hub_rows),
            "scored_targets": len(valid),
            "missing_descriptions": (
                len(hub_rows) - len(valid)
            ),
            "top10_overlap": overlap,
            "ranked_targets": ranked512,
        })

    # ----------------------------------------------
    # 결과 파일 저장
    # ----------------------------------------------

    timestamp = datetime.now(
        timezone.utc
    ).strftime("%Y%m%dT%H%M%S%fZ")

    output_dir = OUTPUT_ROOT / timestamp

    output_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    outputs = {
        "cases.json": case_results,
        "label_comparison.json": label_results,
        "hub_rankings.json": hub_results,
        "metadata.json": {
            "run_id": RUN_ID,
            "model": base.MODEL_ID,
            "revision": base.REVISION,
            "device": device,
            "max_lengths": list(LENGTHS),
            "batch_size": base.BATCH_SIZE,
            "case_count": len(cases),
            "hub_topics": HUB_TOPICS,
            "description_length_stats": length_stats,
            "human_review_completed": False,
            "diagnostic_only": True,
        },
    }

    for filename, data in outputs.items():

        (output_dir / filename).write_text(
            json.dumps(
                data,
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )

    print("\n=== 완료 ===")
    print("저장:", output_dir)
    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()