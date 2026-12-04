
import re
import json
import random
import hashlib
import tempfile
import unicodedata

from pathlib import Path
from collections import Counter, defaultdict


ROOT = Path(__file__).resolve().parents[3]

SNAPSHOT_ID = "20261126T112015675981Z"

INPUT_DIR = (
    ROOT
    / "data/enrichment/enrichment_v2"
    / "embeddings/topics"
    / SNAPSHOT_ID
    / "b04_topic_candidates_v1"
)

INPUT = INPUT_DIR / "candidates.jsonl"
SUMMARY = INPUT_DIR / "summary.json"

OUTPUT_DIR = INPUT_DIR / "evaluation_1"

SEED = 20261127
EXPECTED_COUNT = 25927

QUOTAS = {
    "G0_DUPLICATE_RISK": 12,
    "G1_SHARED_SUPPORT": 16,
    "G2_CONTEXT_HIGH_MUTUAL": 20,
    "G3_CONTEXT_HIGH_NONMUTUAL": 16,
    "G4_CONTEXT_MID_MUTUAL": 16,
    "G5_CONTEXT_MID_NONMUTUAL": 12,
    "G6_NAME_HIGH": 16,
    "G7_OTHER": 12,
}

GROUP_DEFINITIONS = {
    "G0_DUPLICATE_RISK": (
        "Title or context duplication risk"
    ),
    "G1_SHARED_SUPPORT": (
        "Shared anchor or accepted B03 concept"
    ),
    "G2_CONTEXT_HIGH_MUTUAL": (
        "Context >= 0.60 and reciprocal"
    ),
    "G3_CONTEXT_HIGH_NONMUTUAL": (
        "Context >= 0.60 and not reciprocal"
    ),
    "G4_CONTEXT_MID_MUTUAL": (
        "0.55 <= context < 0.60 and reciprocal"
    ),
    "G5_CONTEXT_MID_NONMUTUAL": (
        "0.55 <= context < 0.60 and not reciprocal"
    ),
    "G6_NAME_HIGH": (
        "Remaining candidates with name >= 0.65"
    ),
    "G7_OTHER": "Remaining candidates",
}


# ==================================================
# 1. 파일 관리
# ==================================================

def sha256_file(path):

    digest = hashlib.sha256()

    with path.open("rb") as f:

        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            digest.update(chunk)

    return digest.hexdigest()


def write_json(path, data):

    with path.open("w", encoding="utf-8") as f:

        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=2,
        )


def load_candidates():

    metadata = json.loads(
        SUMMARY.read_text(encoding="utf-8")
    )

    if metadata["snapshot_id"] != SNAPSHOT_ID:
        raise RuntimeError("스냅샷 불일치")

    actual_hash = sha256_file(INPUT)

    if actual_hash != metadata["candidate_file_sha256"]:
        raise RuntimeError("후보 파일 해시 불일치")

    with INPUT.open(encoding="utf-8") as f:

        rows = [
            json.loads(line)
            for line in f
            if line.strip()
        ]

    if len(rows) != EXPECTED_COUNT:
        raise RuntimeError("전체 후보 수 불일치")

    pairs = {
        (r["topic_a"], r["topic_b"])
        for r in rows
    }

    if len(pairs) != len(rows):
        raise RuntimeError("중복 토픽 쌍 발견")

    if any(
        r["content_a"] == r["content_b"]
        for r in rows
    ):
        raise RuntimeError("동일 작품 내부 연결 발견")

    rows.sort(
        key=lambda r: (
            r["topic_a"],
            r["topic_b"],
        )
    )

    print("후보 수:", f"{len(rows):,}")
    print("후보 파일 SHA-256 검증: PASS")

    return rows, actual_hash


# ==================================================
# 2. 중복 및 동일 작품 계열 의심 신호
# ==================================================

def normalize(text):

    text = unicodedata.normalize(
        "NFKC", str(text or "")
    ).casefold()

    return re.sub(
        r"[\W_]+",
        "",
        text,
        flags=re.UNICODE,
    )


def family_title(text):

    text = unicodedata.normalize(
        "NFKC", str(text or "")
    ).casefold()

    # 명시적인 캐스트 및 버전 표기만 제거
    text = re.sub(
        r"[\s:：\-–—(]*"
        r"(?:캐스트|cast|버전|version|ver\.?)"
        r"\s*[a-z0-9가-힣]+[\s)]*$",
        "",
        text,
        flags=re.IGNORECASE,
    )

    return normalize(text)


def detect_duplicate_risk(row):

    flags = []

    title_a = normalize(row["title_a"])
    title_b = normalize(row["title_b"])

    if title_a and title_a == title_b:
        flags.append("SAME_NORMALIZED_TITLE")

    family_a = family_title(row["title_a"])
    family_b = family_title(row["title_b"])

    if (
        family_a
        and family_a == family_b
        and title_a != title_b
    ):
        flags.append("POSSIBLE_TITLE_VARIANT")

    context_a = normalize(row["context_a"])
    context_b = normalize(row["context_b"])

    if (
        len(context_a) >= 30
        and context_a == context_b
    ):
        flags.append("IDENTICAL_CONTEXT")

    if row["name_context_similarity"] >= 0.90:
        flags.append("VERY_HIGH_CONTEXT_SIMILARITY")

    return flags


# ==================================================
# 3. 평가 그룹 분류
# ==================================================

def classify(row, flags):

    context_score = row["name_context_similarity"]
    name_score = row["name_similarity"]

    mutual = row["name_context_reciprocal_top_k"]

    shared_support = (
        row["shared_anchor_count"] > 0
        or row["shared_b03_concept_count"] > 0
    )

    if flags:
        return "G0_DUPLICATE_RISK"

    if shared_support:
        return "G1_SHARED_SUPPORT"

    if context_score >= 0.60:

        if mutual:
            return "G2_CONTEXT_HIGH_MUTUAL"

        return "G3_CONTEXT_HIGH_NONMUTUAL"

    if context_score >= 0.55:

        if mutual:
            return "G4_CONTEXT_MID_MUTUAL"

        return "G5_CONTEXT_MID_NONMUTUAL"

    if name_score >= 0.65:
        return "G6_NAME_HIGH"

    return "G7_OTHER"


def build_population(rows):

    groups = defaultdict(list)
    risk_counts = Counter()

    for row in rows:

        flags = detect_duplicate_risk(row)

        group = classify(row, flags)

        groups[group].append({
            "candidate": row,
            "risk_flags": flags,
        })

        risk_counts.update(flags)

    total = sum(
        len(items)
        for items in groups.values()
    )

    if total != EXPECTED_COUNT:
        raise RuntimeError("그룹 분류 건수 불일치")

    return groups, dict(risk_counts)


# ==================================================
# 4. 그룹별 무작위 표본 추출
# ==================================================

def sample_groups(groups):

    rng = random.Random(SEED)

    selected = []
    population = {}

    for group, quota in QUOTAS.items():

        items = groups.get(group, [])

        population_count = len(items)

        sample_count = min(
            quota,
            population_count,
        )

        sampled = rng.sample(
            items,
            sample_count,
        )

        inclusion_probability = (
            sample_count / population_count
            if population_count
            else None
        )

        weight = (
            population_count / sample_count
            if sample_count
            else None
        )

        population[group] = {
            "definition": GROUP_DEFINITIONS[group],
            "population_count": population_count,
            "requested_sample_count": quota,
            "actual_sample_count": sample_count,
            "inclusion_probability": (
                inclusion_probability
            ),
            "population_weight": weight,
        }

        for item in sampled:

            selected.append({
                "group": group,
                "population_count": population_count,
                "sample_count": sample_count,
                "population_weight": weight,
                "risk_flags": item["risk_flags"],
                "candidate": item["candidate"],
            })

    # 평가자에게 그룹 순서가 노출되지 않도록 섞음
    rng.shuffle(selected)

    for index, item in enumerate(selected, 1):
        item["sample_id"] = f"T{index:03d}"

    pairs = {
        (
            item["candidate"]["topic_a"],
            item["candidate"]["topic_b"],
        )
        for item in selected
    }

    if len(pairs) != len(selected):
        raise RuntimeError("중복 표본 발견")

    return selected, population


# ==================================================
# 5. 블라인드 평가 입력 생성
# ==================================================

def make_blind_payload(selected):

    blind = []

    for item in selected:

        row = item["candidate"]

        blind.append({
            "sample_id": item["sample_id"],

            "a": {
                "title": row["title_a"],
                "release_year": row["release_year_a"],
                "content_type": row["content_type_a"],
                "topic": row["topic_name_a"],
                "context": row["context_a"],
            },

            "b": {
                "title": row["title_b"],
                "release_year": row["release_year_b"],
                "content_type": row["content_type_b"],
                "topic": row["topic_name_b"],
                "context": row["context_b"],
            },
        })

    return blind


# ==================================================
# 6. 평가 기준 사전등록
# ==================================================

RUBRIC = {
    "DIRECT": (
        "두 토픽이 구체적인 핵심 의미 또는 "
        "서사적 구조를 직접 공유함"
    ),
    "INDIRECT": (
        "완전히 동일하지 않지만 의미 있는 "
        "측면을 공유하여 탐색 가치가 있음"
    ),
    "IRRELEVANT": (
        "표현 또는 범용 소재만 유사하거나 "
        "실질적인 탐색 관련성이 부족함"
    ),
    "UNCERTAIN": (
        "제공된 토픽과 문맥만으로 판단하기 어려움"
    ),
}

RISK_LABELS = {
    "NONE": "특별한 중복 위험이 관찰되지 않음",
    "POSSIBLE_SAME_WORK_FAMILY": (
        "동일 작품, 판본 또는 시리즈 관계 의심"
    ),
    "POSSIBLE_SHARED_BOILERPLATE": (
        "공통 소개문이나 외부 기획 설명에 의한 "
        "연결 가능성"
    ),
    "UNCERTAIN": "중복 위험 판단 불가",
}

PROMPT = """
당신은 영화·드라마·도서 간 콘텐츠 탐색 시스템의
토픽 연결 품질 평가자입니다.

두 작품에서 추출된 토픽과 문맥을 비교하여
사용자가 한 작품의 토픽을 선택했을 때
다른 작품으로 이동하는 것이 의미 있는지 판단하세요.

[관련성 판정]

DIRECT:
두 토픽의 구체적인 핵심 의미 또는
서사적 구조가 직접적으로 연결됩니다.

INDIRECT:
핵심 의미가 완전히 동일하지는 않지만
의미 있는 한 측면을 공유하여 탐색 가치가 있습니다.

IRRELEVANT:
범용적인 소재나 표현만 유사하거나
문맥상 의미 있는 관련성이 부족합니다.

UNCERTAIN:
제공된 정보만으로 판단하기 어렵습니다.

[중복 위험 판정]

NONE:
특별한 중복 위험이 관찰되지 않습니다.

POSSIBLE_SAME_WORK_FAMILY:
같은 작품, 다른 판본 또는 시리즈 관계가 의심됩니다.

POSSIBLE_SHARED_BOILERPLATE:
공통 소개문, 공동 상영 설명, 제작 기획 등으로 인해
실제 작품의 주제와 관계없는 유사성이 발생했을
가능성이 있습니다.

UNCERTAIN:
중복 위험 판단이 어렵습니다.

[세부 원칙]

1. 토픽 표현의 완전한 동일성을 요구하지 않습니다.
2. 구체적인 서사적·사회적·역사적 공통점을 평가합니다.
3. 단순히 같은 장르, 감정, 범용 키워드를
   공유한다는 이유만으로 DIRECT를 부여하지 않습니다.
4. 주어진 토픽과 문맥을 중심으로 판단합니다.
5. 작품에 대한 외부 정보를 임의로 추가하지 않습니다.
6. 관련성 판정과 중복 위험 판정을 분리합니다.
7. 중복 위험이 있더라도 관련성은 별도로 판정합니다.
8. 동일 작품이라는 사실이 확인되지 않았다면
   확정적으로 동일 작품이라고 단정하지 않습니다.
9. 모든 표본을 빠짐없이 평가합니다.

[출력 형식]

JSON 배열만 반환하세요.

[
  {
    "sample_id": "T001",
    "verdict": "DIRECT",
    "risk": "NONE",
    "reason": "구체적인 판단 이유"
  }
]

허용되지 않은 라벨을 사용하지 마세요.
표본마다 1~2문장으로 이유를 작성하세요.
""".strip()


# ==================================================
# 7. 결과 저장
# ==================================================

def save_results(
    selected,
    blind,
    population,
    risk_counts,
    source_hash,
):

    if OUTPUT_DIR.exists():
        raise FileExistsError(
            f"기존 평가 결과 보존: {OUTPUT_DIR}"
        )

    temp_dir = Path(tempfile.mkdtemp(
        prefix=".evaluation_1_",
        dir=INPUT_DIR,
    ))

    audit_path = temp_dir / "sample_audit.json"

    write_json(
        audit_path,
        selected,
    )

    # 동일한 표본을 GPT와 Claude에 제공
    batch_files = []

    for start in range(0, len(blind), 60):

        number = start // 60 + 1

        path = temp_dir / (
            f"blind_batch_{number:02d}.json"
        )

        write_json(
            path,
            blind[start:start + 60],
        )

        batch_files.append(path)

    prompt_path = temp_dir / "evaluation_prompt.txt"

    prompt_path.write_text(
        PROMPT + "\n",
        encoding="utf-8",
    )

    plan = {
        "evaluation_key": "b04-evaluation-1",
        "snapshot_id": SNAPSHOT_ID,
        "source_candidate_sha256": source_hash,
        "sampling_seed": SEED,
        "population_count": EXPECTED_COUNT,
        "requested_sample_count": sum(QUOTAS.values()),
        "actual_sample_count": len(selected),

        "sampling_strategy": (
            "DISJOINT_STRATIFIED_RANDOM"
        ),

        "group_precedence": list(QUOTAS),
        "groups": population,
        "duplicate_risk_flag_counts": risk_counts,

        "rubric": RUBRIC,
        "risk_labels": RISK_LABELS,

        "evaluation_metrics": {
            "strict_positive": ["DIRECT"],
            "relaxed_positive": [
                "DIRECT",
                "INDIRECT",
            ],
            "uncertain_counts_as_pass": False,
            "population_weighted": True,
            "report_reviewer_agreement": True,
            "report_per_group_results": True,
        },

        "policy_selection": {
            "minimum_relaxed_positive_rate": 0.80,
            "minimum_direct_rate": 0.50,
            "require_both_reviewers": True,
            "eligible_policy_scope": (
                "UNION_OF_PREDEFINED_STRATA"
            ),
            "duplicate_risk_group_action": "HOLD",
            "no_passing_group_action": "HOLD",
            "interpretation": (
                "PROVISIONAL_MODEL_REVIEW_BASELINE"
            ),
        },

        "sampling_thresholds_are_acceptance_rules": False,

        "insufficient_stratum_sample": (
            "TAKE_ALL_WITHOUT_REALLOCATION"
        ),

        "duplicate_risk_is_verified_identity": False,
        "human_review_completed": False,
        "policy_finalized": False,
        "db_changed": False,
        "llm_api_called": False,

        "output_sha256": {
            path.name: sha256_file(path)
            for path in [
                audit_path,
                prompt_path,
                *batch_files,
            ]
        },
    }

    write_json(
        temp_dir / "evaluation_plan.json",
        plan,
    )

    temp_dir.rename(OUTPUT_DIR)

    print("\n=== 저장 완료 ===")

    for path in sorted(OUTPUT_DIR.iterdir()):
        print(path)


# ==================================================
# 8. Main
# ==================================================

def main():

    if OUTPUT_DIR.exists():

        raise FileExistsError(
            f"이미 평가 표본 존재: {OUTPUT_DIR}"
        )

    rows, source_hash = load_candidates()

    groups, risk_counts = build_population(rows)

    selected, population = sample_groups(groups)

    blind = make_blind_payload(selected)

    print("\n=== 전체 후보 그룹 분포 ===")

    for group, stats in population.items():

        print(
            f"{group:28s} | "
            f"모집단 "
            f"{stats['population_count']:6,} | "
            f"표본 "
            f"{stats['actual_sample_count']:3}"
        )

    print("\n=== 중복 위험 신호 ===")

    for flag, count in sorted(
        risk_counts.items()
    ):
        print(f"{flag}: {count:,}")

    print(
        "\n전체 모집단:",
        f"{sum(len(v) for v in groups.values()):,}",
    )

    print("최종 평가 표본:", len(selected))
    print("중복 표본: 0")
    print("Sampling Seed:", SEED)

    save_results(
        selected,
        blind,
        population,
        risk_counts,
        source_hash,
    )

    print("\n평가 표본 생성 완료")
    print("기존 후보 변경 없음")
    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()
