import csv
import io
import json
import re
import hashlib
import subprocess
import unicodedata

from pathlib import Path
from itertools import product
from collections import Counter, defaultdict

POLICY_VERSION = "dictionary-quality-v1"

BASE = Path(
    "exploration_v3/experiments/keyword_relations/"
    "results/dictionary_quality_v1/a461225252bff002"
)

INPUT = BASE / "concept_review_input.jsonl"

def norm(value):
    return " ".join(
        unicodedata.normalize(
            "NFKC", value or ""
        ).casefold().split()
    )

def digest(data):
    return hashlib.sha256(data).hexdigest()

def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(
                json.dumps(
                    row, ensure_ascii=False
                ) + "\n"
            )

rows = [
    json.loads(line)
    for line in INPUT.read_text().splitlines()
    if line.strip()
]

by_id = {
    r["concept_id"]: r
    for r in rows
}

assert len(rows) == len(by_id)

# -----------------------------------------
# 1. 초기 역할 정책
# 정확 일치만 사용. 부분 문자열 제외 금지.
# -----------------------------------------

genre_only = {
    "로맨스", "romance",
    "멜로", "melodrama",
    "코미디", "comedy",
    "스릴러", "thriller",
    "느와르", "누아르", "noir", "film noir",
    "무협", "wuxia",
    "활극",
    "사극", "sageuk",
    "시대극", "period drama",
    "historical drama",
    "historical fiction", "역사소설",
    "다큐멘터리", "documentary",
    "애니메이션", "animation",
    "로드무비", "road movie",
    "science fiction", "공상과학",
    "boys' love (bl)", "boys' love",
    "보이즈러브",
    "girls' love (gl)", "girls' love",
}

dual_use = {
    "가족", "family",
    "전쟁", "war",
    "역사", "history",
    "음악", "music",
    "범죄", "crime",
    "교육", "education",
    "과학", "science",
    "인권", "human rights",
    "분단",
    "종교", "religion",
    "동성애", "homosexuality",
    "퀴어", "queer", "lgbt",
}

context_required = {
    "공포", "horror",
    "모험", "adventure",
    "스포츠", "sports",
    "갱스터", "gangster",
    "전기", "biography",
    "뮤지컬", "musical",
    "액션", "action",
    "판타지", "fantasy",
    "sf", "bl", "gl",
    "go", "복수", "시장",
    "소수", "수도", "신부",
    "운동", "it",
}

place_seed = {
    "한국", "대한민국", "south korea",
    "korea", "남한", "북한", "north korea",
    "서울", "seoul", "seoul, south korea",
    "중국", "china",
    "일본", "japan",
    "영국", "united kingdom",
    "프랑스", "france",
    "독일", "germany",
    "쿠바", "cuba",
    "아이슬란드", "iceland",
}

noise_candidates = {
    "일의", "1위를", "3일차",
}

protected_roles = {
    "FORM", "GENERIC", "SETTING", "TONE"
}

place_pattern = re.compile(
    r"\b(country in|capital of|city in|"
    r"municipality in|province of)\b"
    r"|수도인|위치한 도시|위치한 국가",
    re.I
)

policy_rows = []

for r in rows:
    label = norm(r["concept_label"])
    old_role = r["search_role"]

    qid_place_evidence = []

    for q in r.get("qid_candidates", []):
        for e in q.get("evidence", []):
            if (
                e.get("rank") == 1
                and norm(e.get("label")) == label
                and place_pattern.search(
                    e.get("description") or ""
                )
            ):
                qid_place_evidence.append(q["qid"])

    proposed_role = old_role
    action = "UNCHANGED_UNREVIEWED"
    reason = "NO_RULE"

    if label in context_required:
        action = "CONTEXT_REVIEW"
        reason = "POSSIBLE_MULTIPLE_SENSES"

    elif old_role in protected_roles:
        action = "PRESERVE_EXISTING_ROLE"
        reason = "EXISTING_ROLE_POLICY"

    elif label in genre_only:
        proposed_role = "FORM"
        action = "PROPOSE_ROLE_CHANGE"
        reason = "GENRE_LABEL"

    elif label in dual_use:
        action = "KEEP_TOPIC"
        reason = "GENRE_AND_VALID_TOPIC"

    elif label in place_seed or qid_place_evidence:
        action = "PLACE_REVIEW"
        reason = "PLACE_CANDIDATE"

    elif label in noise_candidates:
        action = "NOISE_REVIEW"
        reason = "LEXICAL_OR_METADATA_RISK"

    policy_rows.append({
        "concept_id": r["concept_id"],
        "concept_label": r["concept_label"],
        "old_role": old_role,
        "proposed_role": proposed_role,
        "action": action,
        "reason": reason,
        "qid_place_evidence": sorted(
            set(qid_place_evidence)
        ),
        "movie_df": r["movie_df"],
        "tv_df": r["tv_df"],
        "book_df": r["book_df"],
        "total_df": r["total_df"],
    })

policy_by_id = {
    r["concept_id"]: r
    for r in policy_rows
}

# -----------------------------------------
# 2. 기존 검증 관계 및 교차 출현 근거
# -----------------------------------------

sql = """
COPY (
    SELECT
        regexp_replace(source_key, '^concept:', '')
            AS concept_a,
        regexp_replace(target_key, '^concept:', '')
            AS concept_b,
        'RELATION_REVIEW' AS evidence_type,
        score::text AS evidence_value,
        COALESCE(review_decision, 'NOT_REVIEWED')
            AS evidence_status
    FROM serving_v2.edge
    WHERE edge_group = 'CONCEPT_RELATION'

    UNION ALL

    SELECT
        concept_a,
        concept_b,
        'CROSS_OCCURRENCE',
        co_content_count::text,
        CASE
            WHEN is_mutual_best THEN 'MUTUAL_BEST'
            ELSE 'CANDIDATE'
        END
    FROM dictionary_v2.pair_evidence_cross

) TO STDOUT WITH CSV HEADER
"""

output = subprocess.check_output(
    [
        "docker", "exec", "-i",
        "-e",
        "PGOPTIONS=-c max_parallel_workers_per_gather=0",
        "content-exploration-pgdatabase-1",
        "psql", "-U", "root",
        "-d", "content_exploration",
        "-X", "-q",
        "-v", "ON_ERROR_STOP=1",
        "-c", sql,
    ],
    text=True
)

pairs = defaultdict(list)

def bilingual_pair(a, b):
    if a not in by_id or b not in by_id:
        return None

    scripts = {
        by_id[a]["script_group"],
        by_id[b]["script_group"],
    }

    if scripts != {"HANGUL", "LATIN"}:
        return None

    return tuple(sorted((a, b)))

for e in csv.DictReader(io.StringIO(output)):
    key = bilingual_pair(
        e["concept_a"], e["concept_b"]
    )

    if key:
        pairs[key].append(e)

# -----------------------------------------
# 3. Wikidata 공유 QID 후보
# 양쪽 모두 검색 순위 1~3위만 활용
# -----------------------------------------

qid_index = defaultdict(dict)

for r in rows:

    if r["script_group"] not in {"HANGUL", "LATIN"}:
        continue

    for q in r.get("qid_candidates", []):

        evidence = [
            e for e in q.get("evidence", [])
            if 1 <= e.get("rank", 999) <= 3
        ]

        if evidence:
            qid_index[q["qid"]][
                r["concept_id"]
            ] = evidence

for qid, members in qid_index.items():

    ko = [
        cid for cid in members
        if by_id[cid]["script_group"] == "HANGUL"
    ]

    en = [
        cid for cid in members
        if by_id[cid]["script_group"] == "LATIN"
    ]

    for a, b in product(ko, en):
        key = bilingual_pair(a, b)

        if not key:
            continue

        pairs[key].append({
            "evidence_type": "SHARED_QID_CANDIDATE",
            "qid": qid,
            "qid_fanout": len(members),
            "concept_a_evidence": members[key[0]],
            "concept_b_evidence": members[key[1]],
        })

# -----------------------------------------
# 4. 한영 통합 잠재적 증가량
# -----------------------------------------

media = ("movie_df", "tv_df", "book_df")

merge_rows = []

for (a, b), evidence in pairs.items():

    x, y = by_id[a], by_id[b]

    gain = sum(
        x[m] * y[n]
        for m in media
        for n in media
        if m != n
    )

    evidence_types = {
        e["evidence_type"] for e in evidence
    }

    review_decisions = {
        e["evidence_status"]
        for e in evidence
        if e["evidence_type"] == "RELATION_REVIEW"
    }

    actions = {
        policy_by_id[a]["action"],
        policy_by_id[b]["action"]
    }

    if review_decisions - {"KEEP", "NOT_REVIEWED"}:
        lane = "PREVIOUS_REVIEW_CONFLICT"

    elif any(
        policy_by_id[cid]["proposed_role"] != "TOPIC"
        for cid in (a, b)
    ):
        lane = "SPECIAL_ROLE"

    elif "PLACE_REVIEW" in actions:
        lane = "PLACE_IDENTITY"

    elif "CONTEXT_REVIEW" in actions:
        lane = "CONTEXT_REQUIRED"

    elif "NOISE_REVIEW" in actions:
        lane = "QUALITY_REVIEW_FIRST"

    else:
        lane = "TOPIC_IDENTITY"

    merge_rows.append({
        "concept_a": a,
        "label_a": x["concept_label"],
        "concept_b": b,
        "label_b": y["concept_label"],
        "df_a": {m: x[m] for m in media},
        "df_b": {m: y[m] for m in media},
        "merge_gain_upper_bound": gain,
        "review_lane": lane,
        "evidence_types": sorted(evidence_types),
        "previous_review_decisions": sorted(
            review_decisions
        ),
        "evidence": evidence,
        "decision": "PENDING",
    })

merge_rows.sort(
    key=lambda r: (
        -r["merge_gain_upper_bound"],
        r["concept_a"],
        r["concept_b"]
    )
)

policy_rows.sort(
    key=lambda r: (
        -r["total_df"],
        r["concept_id"]
    )
)

# -----------------------------------------
# 5. 버전 및 실행 스냅샷 저장
# -----------------------------------------

manifest = {
    "policy_version": POLICY_VERSION,
    "dictionary_input_sha256": digest(
        INPUT.read_bytes()
    ),
    "relation_evidence_sha256": digest(
        output.encode()
    ),
    "script_sha256": digest(
        Path(__file__).read_bytes()
    ),
    "book_delta_scope": "book-delta-20261201-01",
    "database_modified": False,
    "automatic_merge": False,
    "qid_candidate_max_rank": 3,
}

run_id = digest(
    json.dumps(
        manifest, sort_keys=True
    ).encode()
)[:16]

out = BASE / "policy_preview" / run_id
out.mkdir(parents=True, exist_ok=True)

write_jsonl(
    out / "concept_policy_preview.jsonl",
    policy_rows
)

write_jsonl(
    out / "identity_review_candidates.jsonl",
    merge_rows
)

manifest.update({
    "run_id": run_id,
    "concepts": len(policy_rows),
    "identity_candidates": len(merge_rows),
    "policy_counts": dict(Counter(
        r["action"] for r in policy_rows
    )),
    "identity_lane_counts": dict(Counter(
        r["review_lane"] for r in merge_rows
    )),
})

(out / "manifest.json").write_text(
    json.dumps(
        manifest,
        ensure_ascii=False,
        indent=2
    )
)

print("=== 역할 정책 미리보기 ===")
print(json.dumps(
    manifest["policy_counts"],
    ensure_ascii=False, indent=2
))

print("\n=== 역할 변경 후보 ===")

for r in policy_rows:
    if r["action"] == "PROPOSE_ROLE_CHANGE":
        print(
            r["concept_label"],
            r["old_role"], "->",
            r["proposed_role"],
            "DF:", r["total_df"]
        )

print("\n=== 한영 동일성 검토 후보 ===")
print(json.dumps(
    manifest["identity_lane_counts"],
    ensure_ascii=False, indent=2
))

print("\n=== TOPIC 통합 영향 상위 50개 ===")

count = 0

for r in merge_rows:

    if r["review_lane"] != "TOPIC_IDENTITY":
        continue

    print(
        r["label_a"], "<->", r["label_b"],
        "| gain:", r["merge_gain_upper_bound"],
        "|", ",".join(r["evidence_types"])
    )

    count += 1

    if count >= 50:
        break

print("\n=== 저장 완료 ===")
print(out)

