
import csv
from pathlib import Path

ROOT = Path.cwd()

SOURCE_DIR = (
    ROOT
    / "exploration_v3/experiments/keyword_relations/results"
    / "07_provisional_entities"
)

if not SOURCE_DIR.exists():
    SOURCE_DIR = (
        ROOT
        / "experiments/keyword_relations/results"
        / "07_provisional_entities"
    )

if not SOURCE_DIR.exists():
    raise FileNotFoundError(
        f"07 결과 폴더를 찾을 수 없습니다: {SOURCE_DIR}"
    )

print("=== STEP 03: 07 개념 원본 구조 확인 ===")
print("폴더:", SOURCE_DIR)

for path in sorted(SOURCE_DIR.glob("*.csv")):
    print(f"\n파일: {path.name}")

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)

        print("컬럼:", reader.fieldnames)

        for i, row in enumerate(reader):
            if i >= 2:
                break
            print(f"샘플 {i + 1}:", row)
