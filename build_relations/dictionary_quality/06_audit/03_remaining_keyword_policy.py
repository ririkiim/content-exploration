import csv
import re
import sys
from pathlib import Path
from collections import defaultdict

src = Path(sys.argv[1])
out = Path(sys.argv[2])

with src.open() as f:
    raw = list(csv.DictReader(f))

# 대표 개념만 검사
rows = [
    r for r in raw
    if r["concept_id"] == r["effective_id"]
]

def df(r):
    return int(r["after_df"])

def save(name, data):
    if not data:
        return
    with (out / name).open("w") as f:
        w = csv.DictWriter(f, fieldnames=list(data[0]))
        w.writeheader()
        w.writerows(data)

genre = []
noise = []
translation = []
spacing = defaultdict(list)

for r in rows:
    label = r["effective_label"].strip()
    role = r["effective_role"]

    item = {
        "concept_id": r["effective_id"],
        "label": label,
        "role": role,
        "movie_df": r["after_movie_df"],
        "tv_df": r["after_tv_df"],
        "book_df": r["after_book_df"],
        "total_df": df(r)
    }

    if role == "TOPIC":
        reason = None

        if re.search(
            r"영화제|수상작|수상영화|영화상|"
            r"film festival|award[- ]winning",
            label, re.I
        ):
            reason = "METADATA_REVIEW"

        elif re.search(
            r"영화$|드라마$|사극$|극$|"
            r"^역사물$|film$|movie$|drama$",
            label, re.I
        ):
            reason = "FORM_REVIEW"

        if reason:
            genre.append({
                **item,
                "reason": reason
            })

    if not re.search(r"[가-힣]", label):
        translation.append(item)

    if (
        len(label) <= 1
        or len(label) >= 40
        or re.fullmatch(r"[\d\s\W]+", label)
    ):
        noise.append(item)

    # 순수 한글 표현의 공백 차이만 검사
    if re.fullmatch(r"[가-힣\s]+", label):
        key = re.sub(r"\s+", "", label)
        spacing[key].append(item)

space_rows = []

for key, group in spacing.items():
    if len(group) < 2:
        continue

    if len({r["label"] for r in group}) < 2:
        continue

    same_role = len({r["role"] for r in group}) == 1

    for r in group:
        space_rows.append({
            "normalized": key,
            **r,
            "same_role": same_role
        })

genre.sort(key=lambda r: -r["total_df"])
noise.sort(key=lambda r: -r["total_df"])
translation.sort(key=lambda r: -r["total_df"])

save("genre_candidates.csv", genre)
save("spacing_candidates.csv", space_rows)
save("noise_candidates.csv", noise)
save("translation_targets.csv", translation)

print("=== 잔여 키워드 검사 ===")
print("원본 개념:", len(raw))
print("대표 개념:", len(rows))
print("장르 및 메타데이터 후보:", len(genre))
print("공백 중복 묶음:",
      len({r["normalized"] for r in space_rows}))
print("공백 중복 개념:", len(space_rows))
print("잡음 검토 후보:", len(noise))
print("한국어 표시 이름 필요:", len(translation))

print("\n=== 장르 및 메타데이터 후보 전체 ===")
for r in genre:
    print(r["label"], "| DF:", r["total_df"],
          "|", r["reason"])

print("\n=== 공백 중복 후보 전체 ===")
for r in space_rows:
    print(r["normalized"], "|", r["label"],
          "|", r["role"], "| DF:", r["total_df"])

print("\n=== 잡음 검토 후보 전체 ===")
for r in noise:
    print(r["label"], "|", r["role"],
          "| DF:", r["total_df"])

