import csv
import re
import sys
import json
import hashlib
from pathlib import Path
from collections import Counter, defaultdict

root, snap, out = map(Path, sys.argv[1:])

def read_csv(p):
    with p.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))

def save(name, data):
    p = out / name
    p.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

def jsonl(path, rows):
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

inventory = read_csv(
    root / "inventory_runs/20261202_202227/concept_inventory.csv"
)

rows = [
    r for r in inventory
    if r["concept_id"] == r["effective_id"]
]

residual = root / "residual_policy_v1"

genre = read_csv(residual / "genre_candidates.csv")
spacing = read_csv(residual / "spacing_candidates.csv")
noise = read_csv(residual / "noise_candidates.csv")

def norm(s):
    return s.strip().casefold()

def compact(s):
    return re.sub(r"[\s.·\-]", "", norm(s))

by_label = defaultdict(list)

for r in rows:
    by_label[norm(r["effective_label"])].append(r)

# =====================================================
# 1. 장르 / 메타데이터 정책
# =====================================================

keep_topic = set("""
영화
film
연극
전쟁의비극
가족의비극
자극
북극
남극
인질극
사기극
납치극
복수극
수사극
치정극
살인극
영화를다룬영화
영화속영화
영화에 관한 영화
film in film
부귀영화
민영화
태극
신화와 영화
역할극
자작극
역전극
영화제작
영화제작과정
영화제작자
영화제작협동조합
영화제프로그래머
un pays un film
cheezefilm
ai 영화
최초의영화
최초유성영화
lost film
미완성 영화
한국영화
일본영화
일본드라마
""".strip().splitlines())

metadata = {
    "한국대만합작영화",
    "한미합작영화",
    "한국필리핀합작영화",
    "한국태국합작영화",
    "한비합작영화",
    "월화드라마",
    "조조영화",
    "심야영화"
}

roles = {}

for r in genre:
    label = r["label"]

    if label in keep_topic:
        continue

    if label in {"비극", "희극"}:
        role, reason = "TONE", "TONE_LABEL"

    elif (
        r["reason"] == "METADATA_REVIEW"
        or label in metadata
    ):
        role, reason = "GENERIC", "METADATA_LABEL"

    else:
        role, reason = "FORM", "GENRE_LABEL"

    roles[r["concept_id"]] = {
        **r,
        "old_role": r["role"],
        "new_role": role,
        "reason": reason
    }

# SF 장르 일관성 확보

sf_labels = {
    "sf", "science fiction", "sci-fi", "sci fi",
    "science-fiction", "공상과학", "공상 과학",
    "sf영화", "sf 영화"
}

sf_impact = []

for r in rows:
    if norm(r["effective_label"]) not in sf_labels:
        continue

    sf_impact.append({
        "concept_id": r["concept_id"],
        "label": r["effective_label"],
        "role": r["effective_role"],
        "movie_df": int(r["after_movie_df"]),
        "tv_df": int(r["after_tv_df"]),
        "book_df": int(r["after_book_df"])
    })

    if r["effective_role"] == "TOPIC":
        roles[r["concept_id"]] = {
            "concept_id": r["concept_id"],
            "label": r["effective_label"],
            "old_role": "TOPIC",
            "new_role": "FORM",
            "reason": "SF_GENRE_CONSISTENCY"
        }

# =====================================================
# 2. 공백 중복 통합 후보
# =====================================================

spacing_groups = defaultdict(list)

for r in spacing:
    spacing_groups[r["normalized"]].append(r)

for r in spacing_groups.get("파운드푸티지", []):
    roles[r["concept_id"]] = {
        **r,
        "old_role": r["role"],
        "new_role": "FORM",
        "reason": "FORMAT_LABEL"
    }

# =====================================================
# 3. 한 글자 개념 / 숫자 / 잡음
# =====================================================

normal_short = set("""
꿈 딸 집 섬 돈 춤 빚 술 잠 꽃 별 숲 첩 방
총 책 봄 물 달 몸 벽 쥐 피 칼 뱀 굿 곰 닭
색 길 팬 형 핵 땅 욕 락 효 썸 왕 뇌 팔 똥
랩 손 댐 땀 밥 죄 낫 끝 입 옷 돌 활 힘 발
털 귤 숨 콩 덫 코 귀 글 늪 붓 쇼 숯 펍 햄
뿔 떡 펜 꾀 밭 뺨 컵 칩 엿 괌
""".split())

blocked_short = {".", "의", "그", "도", "중"}

short_policy = []

for r in noise:
    label = r["label"]

    if label in blocked_short:
        action = "BLOCK"
        reason = "NOISE_OR_FRAGMENT"

    elif label in normal_short:
        action = "KEEP_TOPIC"
        reason = "VALID_SHORT_TOPIC"

    elif len(label) == 1:
        if r["role"] != "TOPIC":
            action = "PRESERVE_EXISTING_ROLE"
            reason = "EXISTING_ROLE"
        else:
            action = "EXPLICIT_ONLY"
            reason = "AMBIGUOUS_SHORT_LABEL"

    elif re.fullmatch(r"[\d\s.·\-]+", label):
        action = "ERA_OR_CONTEXT_REVIEW"
        reason = "NUMERIC_LABEL"

    else:
        action = "KEEP"
        reason = "VALID_EXPRESSION"

    short_policy.append({
        **r,
        "action": action,
        "reason": reason
    })

# =====================================================
# 4. 숫자 사건명 및 시대 매핑
# =====================================================

era_map = defaultdict(list)

for r in read_csv(out / "era_mapping.csv"):
    era_map[r["concept_id"]].append({
        "era_code": r["era_code"],
        "mapping_status": r["mapping_status"]
    })

event_sets = [
    ["한국전쟁", "한국 전쟁", "6.25", "625",
     "6.25전쟁", "korean war", "korean war (1950-53)"],

    ["5.18민주화운동", "5.18 민주화운동",
     "5.18", "518", "광주민주화운동"],

    ["세월호", "세월호참사", "세월호 참사", "4.16", "416"],

    ["4.19혁명", "4.19 혁명", "4.19", "419"],

    ["5.16군사정변", "5.16 군사정변", "5.16", "516"]
]

event_candidates = []

for labels in event_sets:
    keys = {compact(x) for x in labels}

    members = []

    for r in rows:
        if compact(r["effective_label"]) not in keys:
            continue

        members.append({
            "concept_id": r["concept_id"],
            "label": r["effective_label"],
            "df": int(r["after_df"]),
            "era_mappings": era_map[r["concept_id"]]
        })

    event_candidates.append({
        "target_event": labels[0],
        "members": members
    })

# =====================================================
# 5. 잔여 한영 동일 개념 후보
# =====================================================

pairs = [
    ["첫사랑", "first love"],
    ["불륜", "infidelity"],
    ["짝사랑", "unrequited love"],
    ["경찰", "police"],
    ["인공지능", "ai"],
    ["재벌", "chaebol"],
    ["성소수자", "lgbt"],
    ["중앙정보부", "korean central intelligence agency (kcia)"],
    ["대한민국", "south korea"],
    ["서울", "seoul, south korea"],
    ["복수", "revenge"],
    ["수사", "investigation"]
]

identity_candidates = []

for a, b in pairs:
    identity_candidates.append({
        "labels": [a, b],
        "members": [
            {
                "concept_id": r["concept_id"],
                "label": r["effective_label"],
                "df": int(r["after_df"]),
                "role": r["effective_role"]
            }
            for label in (a, b)
            for r in by_label.get(norm(label), [])
        ],
        "context_required": a in {"복수", "수사"}
    })

# =====================================================
# 6. 한국어 표시 레이블 입력
# =====================================================

translation = sorted(
    [
        r for r in rows
        if not re.search(r"[가-힣]", r["effective_label"])
    ],
    key=lambda r: (-int(r["after_df"]), r["concept_id"])
)

# 기존 Wikidata 후보 근거 재사용
# 후보 레이블을 검증된 번역으로 간주하지는 않음

cache = {}
snapshot = snap / "concept_review_input.jsonl"

if snapshot.is_file():
    targets = {r["concept_id"] for r in translation}

    with snapshot.open() as f:
        for line in f:
            if not line.strip():
                continue

            r = json.loads(line)

            if r.get("concept_id") in targets:
                cache[r["concept_id"]] = r.get(
                    "qid_candidates", []
                )

def korean_hints(obj):
    labels = set()

    def visit(x):
        if isinstance(x, dict):
            label = x.get("label")

            if (
                isinstance(label, str)
                and re.search(r"[가-힣]", label)
            ):
                labels.add(label)

            for v in x.values():
                visit(v)

        elif isinstance(x, list):
            for v in x:
                visit(v)

    visit(obj)
    return sorted(labels)

inputs = []

for i, r in enumerate(translation, 1):
    cid = r["concept_id"]

    inputs.append({
        "review_id": f"LABEL-{i:05d}",
        "concept_id": cid,
        "original_label": r["effective_label"],
        "role": roles.get(cid, {}).get(
            "new_role", r["effective_role"]
        ),
        "movie_df": int(r["after_movie_df"]),
        "tv_df": int(r["after_tv_df"]),
        "book_df": int(r["after_book_df"]),
        "wikidata_ko_hints": korean_hints(
            cache.get(cid, [])
        )
    })

jsonl(out / "translation_all.jsonl", inputs)

for p in (out / "translation_batches").glob("batch_*.jsonl"):
    p.unlink()

for start in range(0, len(inputs), 150):
    batch = inputs[start:start+150]

    jsonl(
        out / "translation_batches" /
        f"batch_{start//150+1:03d}.jsonl",
        batch
    )

# =====================================================
# 7. 정책 및 manifest 저장
# =====================================================

save("role_policy.json", list(roles.values()))
save("short_label_policy.json", short_policy)
save("spacing_merge_plan.json", dict(spacing_groups))
save("event_merge_candidates.json", event_candidates)
save("additional_identity_candidates.json", identity_candidates)
save("sf_policy_impact.json", sf_impact)
save("wikidata_label_evidence.json", cache)

manifest = {
    "parent_release_id": "6e297fa368bc213d",
    "policy_version": "dictionary-freeze-preparation-v1",
    "raw_concepts": len(inventory),
    "effective_concepts": len(rows),
    "role_changes": dict(Counter(
        r["new_role"] for r in roles.values()
    )),
    "spacing_groups": len(spacing_groups),
    "short_label_actions": dict(Counter(
        r["action"] for r in short_policy
    )),
    "event_groups": len(event_candidates),
    "additional_identity_candidates": len(identity_candidates),
    "translation_targets": len(inputs),
    "translation_batches": (len(inputs)+149)//150,
    "wikidata_hint_targets": sum(
        bool(r["wikidata_ko_hints"]) for r in inputs
    ),
    "inventory_sha256": hashlib.sha256(
        (root / "inventory_runs/20261202_202227/concept_inventory.csv")
        .read_bytes()
    ).hexdigest(),
    "database_modified": False
}

save("manifest.json", manifest)

print("=== 최종 정책 준비 완료 ===")
print(json.dumps(manifest, ensure_ascii=False, indent=2))

print("\n=== 한 글자 정책 ===")
for action in sorted({r["action"] for r in short_policy}):
    print(action, ":",
          ", ".join(r["label"] for r in short_policy
                    if r["action"] == action))

print("\n=== 사건명 후보 및 시대 매핑 ===")
for event in event_candidates:
    print(json.dumps(event, ensure_ascii=False))

print("\n=== SF 영향 범위 ===")
print(json.dumps(sf_impact, ensure_ascii=False, indent=2))

