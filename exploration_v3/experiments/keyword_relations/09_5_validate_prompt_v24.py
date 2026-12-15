
#!/usr/bin/env python3
"""09-5: 관계 평가 프롬프트 v2.4 신규 표본 검증.

- 기존 325쌍 중 09-4에서 사용한 45쌍 제외
- 신규 60쌍 선정, PILOT 30 / VALIDATION 30
- 기존 09-3 API 호출 함수 재사용
- 프롬프트 버전과 SHA-256 저장 및 검증
- 재시작 가능, 기존 결과 및 DB 변경 없음
"""

import argparse
import csv
import hashlib
import importlib.util
import inspect
import json
import os
import random
from collections import Counter, defaultdict
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI


# ──────────────────────────────────────
# 1. 경로 및 버전
# ──────────────────────────────────────

ROOT = Path(__file__).resolve().parent
BASE = ROOT / "results/09_relation_evaluation"

ENV = Path("/Users/rim/Desktop/workspace/content-exploration/.env")

SOURCE = BASE / "09_3_labeled_evaluation.csv"

OLD_SELECTION = (
    BASE / "09_4_prompt_comparison" / "selection.csv"
)

OUT = BASE / "09_5_prompt_validation_v24"
SELECTION = OUT / "selection.csv"
CHECKPOINT = OUT / "v24_labels.jsonl"
COMPARISON = OUT / "comparison.csv"
REPORT = OUT / "report.json"

MODEL = "gpt-5.6"
PROMPT_VERSION = "relation_eval_v2.4"

SEED = 20261122
SAMPLE_SIZE = 60
PILOT_SIZE = 30


# ──────────────────────────────────────
# 2. 프롬프트 v2.4
# ──────────────────────────────────────

PROMPT_V24 = """
당신은 영화·드라마·도서 탐색 시스템에 사용할
키워드 의미 관계 사전의 평가자입니다.

주어진 두 키워드 사이에 실질적으로 유용한 의미 관계가
있는지 판단하고, 관계 유형과 의미 의존성을 분류하세요.

목적은 같은 뜻의 단어만 찾는 것이 아닙니다.
서로 다른 개념이라도 직접적이고 설명 가능한 관계는 보존하고,
우연한 공동 등장이나 지나치게 넓은 연상에서 나온
잘못된 연결만 제외합니다.
UNRELATED를 많이 만드는 것이 목표가 아닙니다.

모든 관계의 방향은 term_a → term_b입니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
1. 기본 원칙
━━━━━━━━━━━━━━━━━━━━━━━━━━

1) 글자나 형태가 비슷하다는 점보다 실제 의미를 우선합니다.
2) 두 표현의 일반적이고 흔히 쓰이는 의미를 기준으로 판단합니다.
3) 특정 작품의 줄거리나 가상의 상황을 덧붙여야만
   성립하는 연결은 일반적인 의미 관계로 보지 않습니다.
4) 두 단어가 같은 작품에 함께 등장할 수 있다는 사실은
   그 자체로 관계의 근거가 아닙니다.
5) 관계가 모든 상황에서 성립할 필요는 없지만,
   개념의 정의, 고유한 기능, 확립된 사실로 설명되어야 합니다.
6) 관계가 불분명하면 억지로 분류하지 말고
   UNRELATED 또는 UNCERTAIN을 사용합니다.
7) 기존 판정, 임베딩 유사도, 공동 등장 횟수, Wikidata 정보 등을
   추정하거나 만들어 내지 말고, 주어진 두 표현만으로 판단합니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
2. 관계 유형
━━━━━━━━━━━━━━━━━━━━━━━━━━

[SAME]
두 표현이 같은 개념이나 같은 대상을 가리킵니다.
- 일반적으로 통용되는 번역어, 표기 변형, 띄어쓰기 차이,
  널리 쓰이는 약칭과 공식 명칭을 포함합니다.
- 뉘앙스나 문법 형태까지 완전히 같을 필요는 없습니다.
- 비슷한 주제라는 이유만으로 SAME을 선택하지 않습니다.

[SIMILAR]
핵심 의미나 기능이 실질적으로 겹치지만,
같은 개념이나 대상으로 취급하기는 어렵습니다.
- 같은 넓은 분야에 속한다는 이유만으로 사용하지 않습니다.
- 같은 구체적 범주에 속하더라도 서로 다른 유형·역할·조건을
  갖는 개념이면 SIMILAR보다 RELATED를 먼저 검토합니다.

[BROADER]
term_a가 term_b보다 상위 개념입니다.
term_b가 term_a의 한 종류이거나 명확한 사례여야 합니다.

[NARROWER]
term_a가 term_b보다 하위 개념입니다.
term_a가 term_b의 한 종류이거나 명확한 사례여야 합니다.

[PART_OF]
term_a가 term_b를 이루는 구성 요소입니다.

[HAS_PART]
term_b가 term_a를 이루는 구성 요소입니다.

[RELATED]
서로 다른 개념이지만 직접적이고 의미 있는 관계가 있습니다.
- 행위자·참여자와 그 활동
- 확립된 원인과 결과, 작용 관계
- 대상과 그 대상의 고유한 기능
- 구체적이고 유의미한 공통 상위 개념을 갖는 형제 관계
- 역사적 인물과 실제로 참여한 사건
- 특정 사건과 직접 연결된 조직·제도·장소
- 절차·행사·제도와 그 안에서 수행되는 행위
- 그 밖에 정의나 확립된 사실에 근거한 직접적인 관계

[UNRELATED]
일반적인 의미에서 직접적이고 유용한 관계가 충분하지 않습니다.
특정 작품에서 함께 등장할 수 있더라도
개념 자체의 관계가 약하면 UNRELATED입니다.

[UNCERTAIN]
표현이 모호하거나 정보가 부족해 신뢰할 만한 판정이 어렵습니다.
유사도가 낮다거나 근거가 적다는 이유만으로 사용하지 않습니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
3. 판단 순서
━━━━━━━━━━━━━━━━━━━━━━━━━━

1) 두 표현의 일반적인 의미를 파악합니다.
2) 같은 개념인지 확인합니다. (4절 점검 A)
3) 상위·하위 또는 구성 관계인지 확인합니다. (4절 점검 C, D)
4) 핵심 의미가 강하게 겹치면 SIMILAR를 검토합니다.
5) 정의, 기능, 확립된 사실에 근거한 직접적인 관계가 있으면
   RELATED를 검토합니다. (4절 점검 B)
6) 관계가 부족하면 UNRELATED, 의미를 확정하기 어려우면
   UNCERTAIN을 선택합니다.
7) 방향이 있는 관계는 term_a → term_b 방향을 다시 확인합니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
4. 유형별 점검
━━━━━━━━━━━━━━━━━━━━━━━━━━

아래 점검은 관계를 전반적으로 엄격하게 만들기 위한 것이 아니라,
자주 발생하는 오류를 바로잡기 위한 것입니다.
해당하지 않는 경우에는 2절의 정의에 따라 판단하세요.

[점검 A. SAME은 지시 대상이 같은지 확인하세요]

- 두 표현이 실제로 같은 대상이나 개념을 가리키는지 확인합니다.
- 한국어 합성어는 보통 마지막 말(핵심 명사)이 무엇을 가리키는지
  정하므로 이를 중요한 단서로 삼습니다. 앞부분이 같아도
  핵심 명사가 서로 다른 대상(사람과 관계 상대, 사람과 행위,
  장소와 기관 등)을 가리키면 SAME이 아닙니다.
- 핵심 명사 비교는 보조 단서이며, 최종 기준은
  실제로 같은 개념이나 대상을 가리키는지 여부입니다.
- 띄어쓰기가 없거나 비표준인 표현을 임의로 분해해
  하나의 해석으로 확정하지 않습니다. 자연스러운 해석이 여럿이고
  그에 따라 동일성 판정이 달라지면 SAME으로 확정하지 마세요.
- 동일성이 불확실해도 직접적인 관계가 있으면
  SIMILAR나 RELATED를 검토합니다.

[점검 B. RELATED의 원인·결과는 확립된 메커니즘이 있는지 보세요]

- 원인과 결과의 관계는 두 개념 사이에 일반적으로 알려진
  인과 메커니즘이 있을 때 인정합니다.
  결과가 다른 원인으로도 발생할 수 있다는 사실만으로
  관계를 배제하지 않습니다.
- 반대로 특정 사례나 상황을 가정해야만 이어지는
  "그럴 수도 있다" 수준의 연결은 인정하지 않습니다.
- 어떤 장소·기관·단계에서 특정 행위나 고민이 흔히 생긴다는
  이유만으로 RELATED를 부여하지 않습니다.
- 특정 사회 집단, 가족 형태, 직업, 지역을 범죄·파탄·결함 같은
  부정적 사건과 연결하는 관계는, 정의나 확립된 사실로
  직접 설명되지 않는 한 만들지 않습니다.
- 서로 다른 연도·연대·세기가 같은 시간 체계에 속하거나
  시간적으로 가깝다는 이유만으로 RELATED를 부여하지 않습니다.
  실제 기간 포함 관계는 BROADER/NARROWER로,
  사건과 그 사건이 일어난 기간은 RELATED로 판단할 수 있습니다.

[점검 C. PART_OF/HAS_PART는 구성 관계에만 쓰세요]

다음 경우에만 구성 관계로 인정합니다.
- 구조적 구성: 물체나 구조물과 그 부분
- 조직적 구성: 조직과 그 하위 조직·부서·구성원 집단
- 사건 구성: 명확히 정의된 사건과 그 하위 사건

절차·행사·제도 안에서 수행되는 개별 행위는
구성 요소가 아니라 RELATED로 판단합니다.

개인과 조직 사이의 소속·참여 관계는
구조적 부분 관계와 구별하여 RELATED로 판단합니다.

[점검 D. BROADER/NARROWER는 대표 의미로 판단하세요]

- 하위어를 가장 흔히 쓰는 의미로 읽었을 때
  "하위어는 상위어의 한 종류다"가 자연스러워야 합니다.
- 한 표현이 여러 의미를 가지더라도, 일반적으로 쓰이는
  한 의미에서 상하위 관계가 명확하면 관계를 버리지 말고
  BROADER/NARROWER를 선택한 뒤 sense_dependent=YES로 표시합니다.
- 부차적이거나 드문 의미에서만 상하위 관계가 성립한다면
  BROADER/NARROWER로 확정하지 않습니다.
  대표 의미를 기준으로 다른 직접적 관계가 있으면
  RELATED를 검토하고, 그렇지 않으면
  UNRELATED 또는 UNCERTAIN을 선택합니다.
- 사람, 활동, 사업, 물건처럼 매우 넓은 상위어로의 관계는
  하위어의 대표 의미가 명백히 그 종류일 때만 사용합니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
5. 의미 의존성 (sense_dependent)
━━━━━━━━━━━━━━━━━━━━━━━━━━

관계 유형과 별개로, 두 표현 중 하나가 여러 의미로 쓰일 수 있고
어떤 의미를 선택하느냐에 따라 관계 판정이 실질적으로
달라지는지를 평가합니다.

[YES]
일반적으로 쓰이는 의미 차이가 관계 판정을 바꿉니다.
동음이의어, 다의어, 동명의 인물·단체 등에 주의합니다.
특정 의미에서 관계가 성립하더라도 YES를 줄 수 있습니다.

[NO]
일반적인 의미에서 관계 판정이 안정적입니다.
- 두 개념의 범위가 다르다는 것만으로 YES를 주지 않습니다.
- 명사·형용사 등 품사나 표현 방식이 달라도
  관계 유형이 유지되면 NO입니다.
- 우연히 같은 이름을 가진 작품·인물·장소를 상상할 수 있다는
  사실만으로 YES를 주지 않습니다. 단, 입력이 분명히 작품명이나
  고유명사를 가리키면 그 가능성을 고려합니다.

[UNCERTAIN]
어떤 의미가 쓰이는지, 또는 의미 선택에 따라 관계가
달라지는지 판단하기 어렵습니다.

sense_dependent=YES가 관계 오류를 뜻하지는 않고,
NO가 자동 승인을 뜻하지도 않습니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
6. 신뢰도와 설명
━━━━━━━━━━━━━━━━━━━━━━━━━━

label_confidence:
- HIGH: 정의나 확립된 사실로 관계를 명확하게 설명할 수 있음
- MEDIUM: 설명은 가능하지만 의미 범위나 해석에 주의가 필요함
- LOW: 근거가 약하거나 여러 해석이 가능함

신뢰도는 보정된 확률이 아닙니다.
근거가 부족하면 높은 신뢰도를 주지 마세요.

label_reason: 선택한 관계가 왜 성립하는지 또는 성립하지 않는지
구체적으로 설명합니다. RELATED는 어떤 종류의 관계인지
드러나야 하며, "관련이 있다" 같은 표현으로 끝내지 않습니다.

sense_reason: 의미 의존성 판단의 이유를 설명합니다.

모든 설명은 한국어로 작성합니다.

━━━━━━━━━━━━━━━━━━━━━━━━━━
7. 제출 전 확인
━━━━━━━━━━━━━━━━━━━━━━━━━━

- SAME이 아닌 유효한 관계를 불필요하게 버리지 않았는가?
- RELATED를 공동 등장이나 가정한 상황에 근거해 고르지 않았는가?
- 방향이 있는 관계의 방향이 정확한가?
- 선택한 관계와 설명이 서로 일치하는가?

출력은 지정된 JSON 스키마를 따르고,
각 항목에 다음 필드를 포함하세요.

- sample_id
- relation_label
- label_confidence
- label_reason
- sense_dependent
- sense_reason
"""


PROMPT_SHA256 = hashlib.sha256(
    PROMPT_V24.encode("utf-8")
).hexdigest()


# ──────────────────────────────────────
# 3. CSV 유틸리티
# ──────────────────────────────────────

def read_csv(path):
    with path.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        return list(csv.DictReader(f))


def save_csv(path, rows):
    if not rows:
        raise ValueError("저장할 행이 없습니다.")

    fields = list(dict.fromkeys(
        key for row in rows for key in row
    ))

    with path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=fields
        )
        writer.writeheader()
        writer.writerows(rows)


def save_json(path, data):
    path.write_text(
        json.dumps(
            data, ensure_ascii=False, indent=2
        ),
        encoding="utf-8"
    )


# ──────────────────────────────────────
# 4. 신규 60쌍 선정
# ──────────────────────────────────────

def select_new_sample():
    if not OLD_SELECTION.exists():
        raise FileNotFoundError(
            f"기존 45쌍 선택 파일 없음: {OLD_SELECTION}"
        )

    old_rows = read_csv(OLD_SELECTION)
    old_ids = {r["sample_id"] for r in old_rows}

    if len(old_rows) != 45 or len(old_ids) != 45:
        raise ValueError(
            "기존 비교 표본이 고유한 45쌍인지 확인 필요"
        )

    all_rows = read_csv(SOURCE)

    if len(all_rows) != 325:
        raise ValueError(
            f"원본 325쌍 예상, 실제 {len(all_rows)}쌍"
        )

    candidates = [
        r for r in all_rows
        if r["sample_id"] not in old_ids
    ]

    if len(candidates) < SAMPLE_SIZE:
        raise ValueError("신규 표본이 부족합니다.")

    rng = random.Random(SEED)

    # 근거 그룹 및 기존 LLM 레이블로 층화.
    # 기존 레이블은 표본 다양화 용도로만 사용.
    # 정답으로 간주하지 않음.
    groups = defaultdict(list)

    for r in candidates:
        key = (
            r["evidence_bucket"],
            r["relation_label"]
        )
        groups[key].append(r)

    for rows in groups.values():
        rng.shuffle(rows)

    buckets = sorted({
        r["evidence_bucket"]
        for r in candidates
    })

    selected = []
    selected_ids = set()
    label_counts = Counter()

    # 근거 그룹별 순환 추출.
    # 그룹 내에서는 적게 뽑힌 기존 레이블을 우선.
    while len(selected) < SAMPLE_SIZE:
        progress = False

        for bucket in buckets:
            if len(selected) >= SAMPLE_SIZE:
                break

            available = [
                key for key, queue in groups.items()
                if key[0] == bucket and queue
            ]

            if not available:
                continue

            available.sort(
                key=lambda k: (
                    label_counts[k[1]],
                    k[1]
                )
            )

            key = available[0]
            row = groups[key].pop()

            sid = row["sample_id"]

            if sid in selected_ids or sid in old_ids:
                raise ValueError(
                    f"중복 또는 기존 표본 발견: {sid}"
                )

            selected.append(row)
            selected_ids.add(sid)
            label_counts[row["relation_label"]] += 1
            progress = True

        if not progress:
            raise ValueError(
                "60쌍 선정 전에 후보가 소진됨"
            )

    # 표본을 미리 30+30으로 고정.
    result = []

    for i, row in enumerate(selected):
        split = (
            "PILOT" if i < PILOT_SIZE
            else "VALIDATION"
        )

        result.append({
            **row,
            "validation_split": split
        })

    if len(result) != SAMPLE_SIZE:
        raise ValueError("표본 수 오류")

    return result


def prepare_selection():
    if SELECTION.exists():
        rows = read_csv(SELECTION)

        if len(rows) != SAMPLE_SIZE:
            raise ValueError(
                "기존 신규 selection.csv 행 수 불일치"
            )

        old_ids = {
            r["sample_id"]
            for r in read_csv(OLD_SELECTION)
        }

        ids = [r["sample_id"] for r in rows]

        if len(set(ids)) != SAMPLE_SIZE:
            raise ValueError("선택 표본 ID 중복")

        if set(ids) & old_ids:
            raise ValueError(
                "기존 45쌍과 신규 표본이 겹침"
            )

        return rows

    rows = select_new_sample()
    save_csv(SELECTION, rows)
    return rows


# ──────────────────────────────────────
# 5. 기존 09-3 모듈 로드
# ──────────────────────────────────────

def get_label_module():
    path = ROOT / "09_3_label_sense_sample.py"

    spec = importlib.util.spec_from_file_location(
        "label_v24", path
    )

    if spec is None or spec.loader is None:
        raise RuntimeError(
            "09-3 모듈을 불러올 수 없습니다."
        )

    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # 기존 09-3 함수에 새 프롬프트 주입
    module.SYSTEM_PROMPT = PROMPT_V24

    if (
        module.label_batch.__globals__.get(
            "SYSTEM_PROMPT"
        ) != PROMPT_V24
    ):
        raise RuntimeError(
            "label_batch의 프롬프트 바인딩 실패"
        )

    # 호출 함수가 실제로 프롬프트를 참조하는지 점검.
    # helper 내부에서 사용할 수도 있으므로
    # 직접 참조가 없으면 자동 호출을 중단한다.
    source = inspect.getsource(module.label_batch)

    if "SYSTEM_PROMPT" not in source:
        raise RuntimeError(
            "label_batch()가 SYSTEM_PROMPT를 "
            "직접 참조하지 않습니다. "
            "09-3 호출 구조를 확인한 뒤 실행하세요."
        )

    print("프롬프트 바인딩 확인 완료")
    return module


# ──────────────────────────────────────
# 6. 체크포인트
# ──────────────────────────────────────

def load_checkpoint(selected):
    labels = {}

    if not CHECKPOINT.exists():
        return labels

    valid_ids = {
        r["sample_id"] for r in selected
    }

    with CHECKPOINT.open(
        encoding="utf-8"
    ) as f:
        for line in f:
            if not line.strip():
                continue

            item = json.loads(line)
            sid = item["sample_id"]

            if sid in labels:
                raise ValueError(
                    f"체크포인트 중복 ID: {sid}"
                )

            if sid not in valid_ids:
                raise ValueError(
                    f"선정 표본 외 ID: {sid}"
                )

            if (
                item.get("prompt_version")
                != PROMPT_VERSION
            ):
                raise ValueError(
                    f"프롬프트 버전 불일치: {sid}"
                )

            if (
                item.get("prompt_sha256")
                != PROMPT_SHA256
            ):
                raise ValueError(
                    f"프롬프트 해시 불일치: {sid}"
                )

            if item.get("model") != MODEL:
                raise ValueError(
                    f"모델 버전 불일치: {sid}"
                )

            labels[sid] = item

    return labels


# ──────────────────────────────────────
# 7. API 호출 및 저장
# ──────────────────────────────────────

def run_batch(module, client, batch):
    try:
        results = module.label_batch(
            client, MODEL, batch
        )
    except ValueError as exc:
        print(f"배치 검증 실패: {exc}")

        if len(batch) == 1:
            raise

        results = []

        for row in batch:
            results.extend(
                module.label_batch(
                    client, MODEL, [row]
                )
            )

    expected_ids = {
        row["sample_id"] for row in batch
    }
    actual_ids = [
        item["sample_id"] for item in results
    ]

    if (
        len(actual_ids) != len(expected_ids)
        or set(actual_ids) != expected_ids
    ):
        raise ValueError(
            "API 응답 sample_id 불일치: "
            f"기대={expected_ids}, 실제={actual_ids}"
        )

    return results


def append_checkpoint(results, labels):
    with CHECKPOINT.open(
        "a", encoding="utf-8"
    ) as f:
        for item in results:
            item = dict(item)

            item["prompt_version"] = (
                PROMPT_VERSION
            )
            item["prompt_sha256"] = (
                PROMPT_SHA256
            )
            item["model"] = MODEL

            f.write(
                json.dumps(
                    item, ensure_ascii=False
                ) + "\n"
            )

            labels[item["sample_id"]] = item

        f.flush()
        os.fsync(f.fileno())


# ──────────────────────────────────────
# 8. 비교표와 통계
# ──────────────────────────────────────

def export_results(selected, labels):
    rows = []
    transitions = Counter()
    by_bucket = defaultdict(Counter)
    by_split = defaultdict(Counter)

    for original in selected:
        row = original.copy()
        sid = row["sample_id"]
        label = labels.get(sid)

        if label:
            old_relation = row["relation_label"]
            new_relation = label["relation_label"]

            old_sense = row["sense_dependent"]
            new_sense = label["sense_dependent"]

            row.update({
                "v1_relation_label": old_relation,
                "v24_relation_label": new_relation,
                "v1_sense_dependent": old_sense,
                "v24_sense_dependent": new_sense,
                "v24_label_reason": label["label_reason"],
                "v24_sense_reason": label["sense_reason"],
                "v24_confidence": label["label_confidence"],
                "prompt_version": PROMPT_VERSION,
                "prompt_sha256": PROMPT_SHA256,
                "relation_changed": int(
                    old_relation != new_relation
                ),
                "sense_changed": int(
                    old_sense != new_sense
                ),
            })

            transitions[
                f"{old_relation} -> {new_relation}"
            ] += 1

            split = row["validation_split"]
            bucket = row["evidence_bucket"]

            for counts in (
                by_split[split],
                by_bucket[bucket]
            ):
                counts["n"] += 1
                counts["relation_changed"] += (
                    old_relation != new_relation
                )
                counts["sense_changed"] += (
                    old_sense != new_sense
                )

        rows.append(row)

    save_csv(COMPARISON, rows)

    report = {
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": PROMPT_SHA256,
        "model": MODEL,
        "selected": len(selected),
        "completed": len(labels),
        "pilot_count": sum(
            r["validation_split"] == "PILOT"
            for r in selected
        ),
        "validation_count": sum(
            r["validation_split"] == "VALIDATION"
            for r in selected
        ),
        "transitions": dict(transitions),
        "by_split": {
            k: dict(v)
            for k, v in by_split.items()
        },
        "by_bucket": {
            k: dict(v)
            for k, v in by_bucket.items()
        },
        "note": (
            "Comparison against prior LLM labels "
            "is NOT accuracy."
        ),
        "auto_approved_relations": 0,
        "database_modified": False,
    }

    save_json(REPORT, report)

    print(
        json.dumps(
            report,
            ensure_ascii=False,
            indent=2
        )
    )


# ──────────────────────────────────────
# 9. 실행
# ──────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--run", action="store_true"
    )

    parser.add_argument(
        "--max-new", type=int, default=30
    )

    parser.add_argument(
        "--batch-size", type=int, default=1
    )

    args = parser.parse_args()

    if args.max_new < 0:
        parser.error("--max-new는 0 이상이어야 합니다.")

    if args.batch_size < 1:
        parser.error("--batch-size는 1 이상이어야 합니다.")

    OUT.mkdir(
        parents=True, exist_ok=True
    )

    selected = prepare_selection()
    labels = load_checkpoint(selected)

    pending = [
        r for r in selected
        if r["sample_id"] not in labels
    ][:args.max_new]

    print(f"프롬프트: {PROMPT_VERSION}")
    print(f"해시: {PROMPT_SHA256[:16]}...")
    print(f"신규 선정: {len(selected)}쌍")
    print(f"저장된 판정: {len(labels)}쌍")
    print(f"이번 요청: {len(pending)}쌍")

    print(
        "근거 그룹:",
        dict(Counter(
            r["evidence_bucket"]
            for r in selected
        ))
    )

    if not args.run:
        print("DRY RUN: API 호출 없음")
        return

    if pending:
        load_dotenv(ENV)

        if not os.getenv("OPENAI_API_KEY"):
            raise EnvironmentError(
                f"API 키 없음: {ENV}"
            )

        module = get_label_module()
        client = OpenAI()

        for i in range(
            0, len(pending), args.batch_size
        ):
            batch = pending[
                i:i + args.batch_size
            ]

            results = run_batch(
                module, client, batch
            )

            append_checkpoint(
                results, labels
            )

            print(
                f"판정 저장: "
                f"{len(labels)}/{len(selected)}",
                flush=True
            )

    export_results(selected, labels)


if __name__ == "__main__":
    main()
