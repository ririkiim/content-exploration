import json
import time
import hashlib
import re
import unicodedata
from pathlib import Path
from datetime import datetime, timezone

import torch
import transformers

from huggingface_hub import HfApi

from transformers import (
    AutoTokenizer,
    AutoModelForSeq2SeqLM,
)


ROOT = Path(__file__).resolve().parents[2]

BASE = (
    ROOT
    / "build_relations/serving/results"
    / "relation_review_v1"
    / "mt_diagnostic_v1"
)

INPUT = BASE / "unique_ko_labels.json"

PLAN = BASE / "translation_plan.json"

OUTPUT = BASE / "translations.jsonl"

MODEL_ID = "Helsinki-NLP/opus-mt-ko-en"

BATCH_SIZE = 8
NUM_BEAMS = 5
NUM_RETURN_SEQUENCES = 5
MAX_NEW_TOKENS = 16

PREVIEW_LABELS = [
    "모녀관계",
    "반지하",
    "네일숍",
    "타르트",
    "직장생활",
]


# ==================================================
# 1. 공통 유틸리티
# ==================================================

def sha256_file(path):

    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def write_json(path, data):

    path.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        ) + "\n",
        encoding="utf-8",
    )


def normalize(text):

    text = unicodedata.normalize(
        "NFKC", text
    ).casefold()

    text = re.sub(
        r"[^\w\s]", " ", text
    )

    text = re.sub(
        r"\s+", " ", text
    )

    return text.strip()


# ==================================================
# 2. 번역 대상 검증
# ==================================================

def load_labels():

    labels = json.loads(
        INPUT.read_text(encoding="utf-8")
    )

    assert len(labels) == 76
    assert len(set(labels)) == 76

    assert all(
        re.search(r"[가-힣]", label)
        for label in labels
    )

    print("고유 한국어 라벨:", len(labels))

    return labels


# ==================================================
# 3. 모델 Revision 및 실행 조건 고정
# ==================================================

def load_or_create_plan():

    settings = {
        "model_id": MODEL_ID,
        "device": "cpu",
        "dtype": "float32",
        "batch_size": BATCH_SIZE,
        "num_beams": NUM_BEAMS,
        "num_return_sequences":
            NUM_RETURN_SEQUENCES,
        "max_new_tokens": MAX_NEW_TOKENS,
        "do_sample": False,
        "input_sha256": sha256_file(INPUT),
        "torch_version": str(torch.__version__),
        "transformers_version":
            transformers.__version__,
    }

    if PLAN.exists():

        plan = json.loads(
            PLAN.read_text(encoding="utf-8")
        )

        for key, value in settings.items():

            if plan.get(key) != value:

                raise RuntimeError(
                    f"기존 실행 조건 불일치: {key}"
                )

        print("기존 실행 계획 재사용")

        return plan

    revision = HfApi().model_info(
        MODEL_ID
    ).sha

    assert revision
    assert len(revision) == 40

    plan = {
        **settings,
        "model_revision": revision,
        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "input_mode": "RAW_KOREAN_LABEL",
        "status":
            "MACHINE_TRANSLATED_UNVERIFIED",
    }

    write_json(PLAN, plan)

    return plan


# ==================================================
# 4. 모델 로딩
# ==================================================

def load_model(plan):

    revision = plan["model_revision"]

    print("\n=== 모델 로딩 ===")
    print("Model:", MODEL_ID)
    print("Revision:", revision)
    print("Device: CPU")

    tokenizer = AutoTokenizer.from_pretrained(
        MODEL_ID,
        revision=revision,
        trust_remote_code=False,
    )

    model = (
        AutoModelForSeq2SeqLM
        .from_pretrained(
            MODEL_ID,
            revision=revision,
            trust_remote_code=False,
        )
        .float()
        .to("cpu")
        .eval()
    )

    return tokenizer, model


# ==================================================
# 5. 배치 번역
# ==================================================

def translate_batch(
    labels,
    tokenizer,
    model,
    plan,
):

    inputs = tokenizer(
        labels,
        return_tensors="pt",
        padding=True,
        truncation=False,
    )

    with torch.inference_mode():

        generated = model.generate(
            **inputs,

            num_beams=NUM_BEAMS,

            num_return_sequences=
                NUM_RETURN_SEQUENCES,

            do_sample=False,

            max_new_tokens=MAX_NEW_TOKENS,

            return_dict_in_generate=True,

            output_scores=True,
        )

    texts = tokenizer.batch_decode(
        generated.sequences,
        skip_special_tokens=True,
    )

    scores = (
        generated.sequences_scores
        .float()
        .cpu()
        .tolist()
    )

    expected = (
        len(labels)
        * NUM_RETURN_SEQUENCES
    )

    assert len(texts) == expected
    assert len(scores) == expected

    results = []

    for i, label in enumerate(labels):

        offset = i * NUM_RETURN_SEQUENCES

        candidates = []

        for rank in range(
            NUM_RETURN_SEQUENCES
        ):

            idx = offset + rank

            text = texts[idx].strip()

            candidates.append({
                "rank": rank + 1,
                "text": text,
                "normalized": normalize(text),
                "beam_score": scores[idx],
            })

        results.append({
            "label_ko": label,
            "translations": candidates,

            "source": MODEL_ID,

            "model_revision":
                plan["model_revision"],

            "status":
                "MACHINE_TRANSLATED_UNVERIFIED",
        })

    return results


# ==================================================
# 6. 대표 번역 결과 출력
# ==================================================

def show_preview(rows):

    print("\n=== 대표 개념 번역 결과 ===")

    for r in rows:

        print(f'\n[{r["label_ko"]}]')

        for c in r["translations"]:

            print(
                f'  {c["rank"]}.',
                c["text"],
                f'({c["beam_score"]:.4f})'
            )


# ==================================================
# 7. 실행
# ==================================================

def main():

    labels = load_labels()

    plan = load_or_create_plan()

    tokenizer, model = load_model(plan)

    start = time.monotonic()

    preview = [
        label for label in PREVIEW_LABELS
        if label in labels
    ]

    remaining = [
        label for label in labels
        if label not in preview
    ]

    # 대표 개념 먼저 번역

    rows = translate_batch(
        preview,
        tokenizer,
        model,
        plan,
    ) if preview else []

    show_preview(rows)

    # 실제 결과를 확인한 뒤 계속 진행

    answer = input(
        "\n나머지 개념 번역 진행? [y/N]: "
    ).strip().lower()

    if answer != "y":

        print("대표 개념 진단 후 종료")
        print("전체 번역 캐시 변경 없음")

        return

    # 나머지 개념 배치 번역

    for offset in range(
        0, len(remaining), BATCH_SIZE
    ):

        batch = remaining[
            offset:offset + BATCH_SIZE
        ]

        rows.extend(
            translate_batch(
                batch,
                tokenizer,
                model,
                plan,
            )
        )

        print(
            f"[{len(rows)}/{len(labels)}]"
            " 번역 완료",
            flush=True,
        )

    elapsed = time.monotonic() - start

    # 결과 검증

    assert len(rows) == 76

    assert {
        r["label_ko"] for r in rows
    } == set(labels)

    assert all(
        len(r["translations"]) == 5
        for r in rows
    )

    rows.sort(
        key=lambda r: r["label_ko"]
    )

    candidate_count = sum(
        len(r["translations"])
        for r in rows
    )

    empty_count = sum(
        not c["normalized"]
        for r in rows
        for c in r["translations"]
    )

    unique_count = sum(
        len({
            c["normalized"]
            for c in r["translations"]
            if c["normalized"]
        })
        for r in rows
    )

    # 저장

    temp = OUTPUT.with_suffix(
        ".jsonl.tmp"
    )

    temp.write_text(
        "".join(
            json.dumps(
                r,
                ensure_ascii=False,
                allow_nan=False,
            ) + "\n"
            for r in rows
        ),
        encoding="utf-8",
    )

    temp.replace(OUTPUT)

    summary = {
        "label_count": len(rows),

        "candidate_count": candidate_count,

        "unique_candidates_per_label_sum":
            unique_count,

        "empty_candidates": empty_count,

        "elapsed_seconds": elapsed,

        "model_revision":
            plan["model_revision"],

        "output_sha256":
            sha256_file(OUTPUT),
    }

    write_json(
        BASE / "translation_summary.json",
        summary,
    )

    print("\n=== 번역 결과 ===")

    print("한국어 개념:", len(rows))
    print("전체 번역 후보:", candidate_count)
    print("중복 제거 후보:", unique_count)
    print("빈 번역 후보:", empty_count)
    print("경과 시간:", round(elapsed, 3), "초")

    print("저장:", OUTPUT)
    print("DB 변경 없음")
    print("=== VALIDATION PASSED ===")


if __name__ == "__main__":
    main()