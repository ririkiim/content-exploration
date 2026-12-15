import json
import hashlib
import random

from pathlib import Path
from collections import Counter, defaultdict
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent

BASE = ROOT / "data/enrichment/era_enrichment"

SCOPE = BASE / "21_event_review_scope_v1"
CONTEXT = BASE / "19_event_context_extension_v1"
CATALOG = BASE / "18_event_extension_v1"

OUT = BASE / "22_event_review_v1"

PROMPT = (
    HERE / "prompts"
    / "event_association_review_v1.txt"
)

SEED = 20261129
HOLDOUT_SIZE = 200

MAX_BATCH_ROWS = 12
MAX_BATCH_CHARS = 24000

VERSION = "event-association-review-v1"


# ==================================================
# 1. 평가용 사건 정의
# 실제 ERA 적재용 범위 및 QID와 별도로 관리
# ==================================================

DEFINITIONS = {

    "IMJIN_WAR": (
        "1592~1598년",
        "일본의 조선 침략으로 발생한 전쟁. 정유재란 포함."
    ),

    "JEONGYU_WAR": (
        "1597~1598년",
        "임진왜란 중 일본의 두 번째 조선 침략."
    ),

    "BYEONGJA_WAR": (
        "1636~1637년",
        "청나라와 조선 사이의 병자호란."
    ),

    "JEONGMYO_WAR": (
        "1627년",
        "후금과 조선 사이의 정묘호란."
    ),

    "BATTLE_OF_MYEONGRYANG": (
        "1597년",
        "정유재란 중 발생한 명량해전."
    ),

    "GYEYU_REBELLION": (
        "1453년",
        "수양대군의 권력 장악과 관련된 계유정난."
    ),

    "DONGHAK_REVOLUTION": (
        "1894년",
        "조선 후기 동학농민운동과 농민군의 활동."
    ),

    "GAPSIN_COUP": (
        "1884년",
        "급진개화파의 정치 개혁 시도."
    ),

    "GABO_REFORM": (
        "1894~1896년",
        "갑오개혁 및 관련 개혁 과정."
    ),

    "EULMI_INCIDENT": (
        "1895년",
        "명성황후 시해 사건."
    ),

    "EULSA_TREATY": (
        "1905년",
        "대한제국의 외교권 박탈과 관련된 을사조약."
    ),

    "MARCH_FIRST_MOVEMENT": (
        "1919년",
        "3·1운동 및 관련 독립운동."
    ),

    "BATTLE_OF_BONGO_DONG": (
        "1920년",
        "봉오동에서 발생한 독립군과 일본군의 전투."
    ),

    "BATTLE_OF_CHEONGSANRI": (
        "1920년",
        "청산리 지역의 독립군 전투."
    ),

    "GWANGJU_STUDENT_MOVEMENT": (
        "1929~1930년",
        "광주에서 시작되어 전국으로 확산된 학생 독립운동."
    ),

    "JEJU_UPRISING": (
        "1947년 3월~1954년 9월",
        "제주4·3 특별법에서 정의하는 역사적 사건."
    ),

    "APRIL_REVOLUTION_KOREA": (
        "1960년 4월 중심",
        "이승만 정부에 대한 민주화운동과 4·19혁명."
    ),

    "MAY_16_COUP": (
        "1961년 5월",
        "5·16 군사정변."
    ),

    "DECEMBER_12_COUP": (
        "1979년 12월",
        "12·12 군사반란."
    ),

    "GWANGJU_UPRISING": (
        "1980년 5월",
        "광주에서 전개된 5·18 민주화운동."
    ),

    "JUNE_DEMOCRATIC_STRUGGLE": (
        "1987년 6월 중심",
        "1987년 민주화운동과 6월민주항쟁."
    ),

    "GURO_STRIKE": (
        "1985년 6월",
        "구로지역 노동조합의 동맹파업과 연대투쟁."
    ),

    "KOREAN_WAR": (
        "1950~1953년",
        "한반도에서 발생한 한국전쟁."
    ),

    "OPIUM_WARS": (
        "1839~1842년 및 1856~1860년",
        "제1차·제2차 아편전쟁을 포괄하는 사건 집합."
    ),

    "FIRST_OPIUM_WAR": (
        "1839~1842년",
        "제1차 아편전쟁."
    ),

    "SECOND_OPIUM_WAR": (
        "1856~1860년",
        "제2차 아편전쟁."
    ),

    "RUSSIAN_REVOLUTION": (
        "1917년",
        "러시아의 2월혁명 및 10월혁명을 포함하는 혁명."
    ),

    "AMERICAN_CIVIL_WAR": (
        "1861~1865년",
        "미국 남북전쟁. 한국전쟁과 구분."
    ),

    "AMERICAN_REVOLUTION": (
        "1775~1783년 중심",
        "미국의 독립전쟁과 독립혁명."
    ),

    "HOLOCAUST": (
        "1933~1945년",
        "나치 독일과 그 협력 세력에 의한 유대인 박해와 집단학살."
    ),

    "CRUSADES": (
        "1095~1291년 중심",
        "중세 유럽과 동지중해 지역의 주요 십자군전쟁."
    ),

    "TIANANMEN_1989": (
        "1989년",
        "1989년 중국의 톈안먼 민주화 시위와 진압."
    ),

    "IRAQ_WAR": (
        "2003~2011년 중심",
        "2003년 시작된 이라크전쟁."
    ),

    "WW1": (
        "1914~1918년",
        "제1차 세계대전."
    ),

    "WW2": (
        "1939~1945년 중심",
        "제2차 세계대전. 지역별 전쟁 전개 차이 고려."
    ),

    "COLD_WAR": (
        "1947~1991년 기준",
        "미국과 소련을 중심으로 형성된 국제적 냉전 질서."
    ),

    "DECADE_1980": (
        "1980~1989년",
        "1980년대의 역사적·사회적·문화적 시기."
    ),

    "HWASEONG_SERIAL_MURDERS": (
        "1980년대 후반~1990년대 초반",
        "화성 지역 연쇄살인사건."
    ),
}


PERIOD_CODES = {
    "COLD_WAR",
    "DECADE_1980",
}


# ==================================================
# 2. 대표작 점검 집합
# ==================================================

ANCHORS = {

    ("GWANGJU_UPRISING", "content:55490"),
    ("GWANGJU_UPRISING", "content:78054"),
    ("GWANGJU_UPRISING", "content:42380"),
    ("GWANGJU_UPRISING", "content:86282"),
    ("GWANGJU_UPRISING", "content:95542"),

    ("DECEMBER_12_COUP", "content:80245"),

    ("JUNE_DEMOCRATIC_STRUGGLE", "content:79246"),

    ("IMJIN_WAR", "content:78732"),
    ("BYEONGJA_WAR", "content:79128"),

    ("DONGHAK_REVOLUTION", "content:45027"),

}


NOISE_TITLE_PATTERNS = {

    "DECADE_1980": [
        "잃어버린 게놈",
        "교육과 기술의 경주",
        "문화와 사회를 읽는 키워드",
    ],

    "COLD_WAR": [
        "나의 사랑 나의 신부",
        "휴가받은 여자",
        "나의 아버지",
        "신냉전",
    ],

}


# ==================================================
# 3. 공통 함수
# ==================================================

def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):
    return [
        json.loads(line)
        for line in path.read_text(
            encoding="utf-8"
        ).splitlines()
        if line.strip()
    ]


def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def write_json(path, value):

    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    temp.write_text(
        json.dumps(
            value,
            ensure_ascii=False,
            indent=2,
            sort_keys=True
        ) + "\n",
        encoding="utf-8"
    )

    temp.replace(path)


def write_jsonl(path, rows):

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    with temp.open(
        "w",
        encoding="utf-8"
    ) as f:

        for row in rows:
            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    sort_keys=True
                ) + "\n"
            )

    temp.replace(path)


def verify_files(directory, hashes):

    for name, expected in hashes.items():

        require(
            sha256(directory / name) == expected,
            f"입력 해시 불일치: {name}"
        )


# ==================================================
# 4. 입력 검증
# ==================================================

def load_inputs():

    scope_plan = read_json(
        SCOPE / "review_scope_manifest.json"
    )

    verify_files(
        SCOPE,
        scope_plan["output_sha256"]
    )

    verify_files(
        CONTEXT,
        scope_plan["source_sha256"]
    )

    catalog_report = read_json(
        CATALOG / "event_extension_report.json"
    )

    require(
        sha256(
            CATALOG / "event_catalog_proposed.json"
        ) == catalog_report["manifest"]["catalog_sha256"],
        "사건 사전 입력 해시 불일치"
    )

    pending = read_jsonl(
        SCOPE / "pending_review.jsonl"
    )

    reused = read_jsonl(
        SCOPE / "reused_decisions.jsonl"
    )

    contexts = read_jsonl(
        CONTEXT / "content_review_context.jsonl"
    )

    catalog = read_json(
        CATALOG / "event_catalog_proposed.json"
    )

    require(
        len(pending) == 1145,
        "평가 대상 수 변경"
    )

    require(
        len(reused) == 416,
        "재사용 대상 수 변경"
    )

    require(
        len(contexts) == 1423,
        "원문 데이터 수 변경"
    )

    require(
        len(catalog) == 38,
        "사건 사전 규모 변경"
    )

    return pending, reused, contexts, catalog, scope_plan


# ==================================================
# 5. 평가 대상 사전
# ==================================================

def build_targets(catalog):

    result = {}

    for row in catalog:

        code = row["proposed_code"]

        require(
            code in DEFINITIONS,
            f"사건 정의 누락: {code}"
        )

        period, definition = DEFINITIONS[code]

        result[code] = {

            "target_label":
                row["display_label_ko"],

            "target_type":
                "PERIOD"
                if code in PERIOD_CODES
                else "EVENT",

            "time_reference":
                period,

            "definition":
                definition,

        }

    require(
        set(result) == set(DEFINITIONS),
        "평가 대상 사전 불일치"
    )

    return result


# ==================================================
# 6. 블라인드 입력 생성
# ==================================================

def build_blind_rows(
    pending,
    contexts,
    targets
):

    context_map = {
        row["content_key"]: row
        for row in contexts
    }

    result = {}
    index = []

    for row in pending:

        rid = row["review_id"]
        code = row["proposed_code"]
        key = row["content_key"]

        require(
            rid not in result,
            f"리뷰 ID 중복: {rid}"
        )

        source = context_map[key]

        require(
            source["title"] == row["title"],
            f"제목 불일치: {key}"
        )

        require(
            source["content_type"] == row["content_type"],
            f"매체 불일치: {key}"
        )

        # 발견 경로와 기존 승인 여부는 노출하지 않음.
        # 단, 원래 존재하는 개념 표현 자체는 근거로 제공.

        labels = sorted({

            e["evidence"]["matched_label"]

            for e in row["evidence"]

            if e["record_type"] == "CONTENT_MEMBERSHIP"

            and e["evidence"].get("matched_label")

        })

        topics = [

            {
                "topic_name": t.get("topic_name"),
                "context": t.get("context"),
            }

            for t in source.get("topics", [])

        ]

        blind = {

            "review_id": rid,

            "target": targets[code],

            "content": {

                "title": source["title"],

                "original_title":
                    source.get("original_title"),

                "content_type":
                    source["content_type"],

                "release_year":
                    source.get("release_year"),

                "publication_year":
                    source.get("pub_year"),

                "overview":
                    source.get("overview"),

                "related_terms": labels,

                "topics": topics,

            },

        }

        result[rid] = blind

        index.append({

            "review_id": rid,

            "content_key": key,

            "proposed_code": code,

            "target_type":
                targets[code]["target_type"],

            "content_type":
                row["content_type"],

            "title":
                row["title"],

            "discovery_stage":
                row["discovery_stage"],

            "review_scope":
                row["review_scope"],

        })

    return result, index


# ==================================================
# 7. 대표작 및 노이즈 점검 집합
# ==================================================

def select_anchors(index):

    selected = []

    matched_anchors = set()

    for row in index:

        key = (
            row["proposed_code"],
            row["content_key"]
        )

        is_anchor = key in ANCHORS

        if is_anchor:
            matched_anchors.add(key)

        is_noise_example = any(

            pattern in row["title"]

            for pattern in NOISE_TITLE_PATTERNS.get(
                row["proposed_code"], []
            )

        )

        if is_anchor or is_noise_example:
            selected.append(row["review_id"])

    require(
        matched_anchors == ANCHORS,
        f"대표작 평가 대상 누락: {ANCHORS - matched_anchors}"
    )

    return sorted(set(selected))


# ==================================================
# 8. 층화 검증 표본
# ==================================================

def select_holdout(index, anchor_ids):

    rng = random.Random(SEED)

    anchors = set(anchor_ids)

    groups = defaultdict(list)

    for row in index:

        if row["review_id"] in anchors:
            continue

        stage = (

            "CONTEXT_ONLY"

            if row["discovery_stage"] == "CONTEXT_ONLY"

            else "BASE"

        )

        stratum = (

            row["target_type"],

            row["content_type"],

            stage,

            row["review_scope"]
            == "TARGETED_EXISTING_REVIEW",

        )

        groups[stratum].append(
            row["review_id"]
        )

    keys = sorted(groups)

    require(
        len(keys) <= HOLDOUT_SIZE,
        "층 수가 표본 수보다 큼"
    )

    for key in keys:
        groups[key].sort()
        rng.shuffle(groups[key])

    population = sum(
        len(v)
        for v in groups.values()
    )

    require(
        population >= HOLDOUT_SIZE,
        "표본 모집단 부족"
    )

    # 각 비어 있지 않은 층에 최소 1개 배정.
    quotas = {
        key: 1
        for key in keys
    }

    # 모집단 비율에 최대한 가까워지도록 추가 배정.
    while sum(quotas.values()) < HOLDOUT_SIZE:

        available = [

            key
            for key in keys
            if quotas[key] < len(groups[key])

        ]

        key = max(

            available,

            key=lambda k: (

                HOLDOUT_SIZE
                * len(groups[k])
                / population

                - quotas[k]

            )

        )

        quotas[key] += 1

    selected = []

    strata = []

    for key in keys:

        selected.extend(
            groups[key][:quotas[key]]
        )

        strata.append({

            "target_type": key[0],
            "content_type": key[1],
            "discovery_group": key[2],
            "targeted_existing_review": key[3],

            "population": len(groups[key]),
            "sample": quotas[key],

        })

    require(
        len(set(selected)) == HOLDOUT_SIZE,
        "검증 표본 수 불일치"
    )

    rng.shuffle(selected)

    return selected, strata


# ==================================================
# 9. 평가 배치 구성
# ==================================================

def make_batches(rows, directory):

    batches = []
    current = []

    def size(items):

        return len(
            json.dumps(
                items,
                ensure_ascii=False
            )
        )

    for row in rows:

        proposed = current + [row]

        if current and (

            len(proposed) > MAX_BATCH_ROWS

            or size(proposed) > MAX_BATCH_CHARS

        ):

            batches.append(current)
            current = []

        current.append(row)

    if current:
        batches.append(current)

    result = []

    for i, batch in enumerate(
        batches, 1
    ):

        name = f"blind_batch_{i:04d}.json"

        path = directory / name

        write_json(path, batch)

        result.append({

            "batch_no": i,

            "filename": name,

            "count": len(batch),

            "input_characters":
                size(batch),

            "sha256": sha256(path),

            "review_ids": [
                row["review_id"]
                for row in batch
            ],

        })

    return result


# ==================================================
# 10. 실행 및 최종 Manifest
# ==================================================

def main():

    require(
        PROMPT.is_file(),
        "평가 프롬프트 파일 없음"
    )

    require(
        not (OUT / "review_plan.json").exists(),
        "이미 고정된 평가 계획 존재. 덮어쓰지 않음."
    )

    OUT.mkdir(
        parents=True,
        exist_ok=True
    )

    (
        pending,
        reused,
        contexts,
        catalog,
        scope_plan

    ) = load_inputs()

    targets = build_targets(catalog)

    blind, index = build_blind_rows(
        pending,
        contexts,
        targets
    )

    anchor_ids = select_anchors(index)

    holdout_ids, strata = select_holdout(
        index,
        anchor_ids
    )

    anchor_set = set(anchor_ids)
    holdout_set = set(holdout_ids)

    require(
        not anchor_set & holdout_set,
        "대표작과 검증 표본 중복"
    )

    for row in index:

        rid = row["review_id"]

        row["is_holdout"] = rid in holdout_set

        row["is_anchor"] = rid in anchor_set

    # Luna 입력도 무작위 순서로 배치.

    all_ids = sorted(blind)

    random.Random(SEED).shuffle(all_ids)

    luna_manifest = make_batches(

        [blind[rid] for rid in all_ids],

        OUT / "blind"

    )

    holdout_manifest = make_batches(

        [blind[rid] for rid in holdout_ids],

        OUT / "holdout"

    )

    anchor_manifest = make_batches(

        [blind[rid] for rid in anchor_ids],

        OUT / "anchor"

    )

    targets_path = OUT / "review_targets.json"

    index_path = OUT / "review_index.jsonl"

    write_json(targets_path, targets)
    write_jsonl(index_path, index)

    # 평가에 사용될 프롬프트 원본도 별도 보존.

    frozen_prompt = OUT / "evaluation_prompt.txt"

    frozen_prompt.write_bytes(
        PROMPT.read_bytes()
    )

    manifest = {

        "policy_version": VERSION,

        "created_at": datetime.now(
            timezone.utc
        ).isoformat(),

        "pending_count": len(blind),

        "reused_count": len(reused),

        "target_count": len(targets),

        "target_type_counts": dict(Counter(

            row["target_type"]
            for row in index

        )),

        "luna_batch_count":
            len(luna_manifest),

        "holdout_count":
            len(holdout_ids),

        "anchor_count":
            len(anchor_ids),

        "seed": SEED,

        "holdout_strata": strata,

        "holdout_ids": holdout_ids,

        "anchor_ids": anchor_ids,

        "policy": {

            "nonfiction_setting":
                "SUBSTANTIALLY_COVERED_HISTORICAL_PERIOD",

            "association":
                "EVENT_AND_PERIOD",

            "labels": [
                "YES",
                "NO",
                "UNCERTAIN"
            ],

            "aftermath_association_allowed":
                True,

            "setting_requires_association":
                True,

            "sensitive_topic_filter":
                False,

            "legacy_full_reassessment":
                False,

            "reference_disagreement":
                "HOLD",

            "consensus_priority":
                True,

        },

        "prompt_sha256":
            sha256(frozen_prompt),

        "targets_sha256":
            sha256(targets_path),

        "index_sha256":
            sha256(index_path),

        "scope_manifest_sha256":
            sha256(
                SCOPE / "review_scope_manifest.json"
            ),

        "script_sha256":
            sha256(Path(__file__)),

        "batches": {

            "luna": luna_manifest,

            "holdout": holdout_manifest,

            "anchor": anchor_manifest,

        },

        "service_activated": False,

        "api_called": False,

        "db_changed": False,

    }

    write_json(
        OUT / "review_plan.json",
        manifest
    )

    print("입력 해시 검증 PASS")
    print("대표작 포함 검증 PASS")
    print("표본 중복 검증 PASS")

    print("\n=== 평가 계획 ===")

    print("전체 평가:", len(blind))
    print("기존 판정 재사용:", len(reused))
    print("Luna 배치:", len(luna_manifest))
    print("Holdout:", len(holdout_ids))
    print("Holdout 배치:", len(holdout_manifest))
    print("대표작 점검:", len(anchor_ids))
    print("대표작 배치:", len(anchor_manifest))

    print(
        "평가 대상 유형:",
        manifest["target_type_counts"]
    )

    print("\n=== 대표작 점검 대상 ===")

    for row in index:

        if row["is_anchor"]:

            print(
                row["title"],
                row["proposed_code"]
            )

    print("\n=== Holdout 층별 분포 ===")

    for row in strata:
        print(row)

    print("\n=== 프롬프트 SHA256 ===")
    print(manifest["prompt_sha256"])

    print("\n저장:", OUT)
    print("API 호출 없음")
    print("DB 변경 없음")


if __name__ == "__main__":
    main()