import os
import csv
import requests

from pathlib import Path
from dotenv import load_dotenv, find_dotenv

load_dotenv(find_dotenv())

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "results"
OUTPUT_DIR.mkdir(exist_ok=True)

URL = "https://apis.yes24.com/v1/category/list"

response = requests.get(
    URL,
    headers={
        "X-Api-Key": os.environ["YES24_API_KEY"]
    },
    timeout=30,
)

response.raise_for_status()
payload = response.json()

if payload.get("success") is not True:
    raise RuntimeError(payload.get("message"))

categories = payload["data"]["data"]

rows = []

for category in categories:

    category_id = category["categoryId"]
    category_name = category["categoryName"]
    full_path = category["categoryFullPath"]

    if not category_id.startswith("001"):
        continue

    rows.append({
        "category_id": category_id,
        "category_name": category_name,
        "full_path": full_path,
    })

    print(f"{category_id} | {full_path}")

output = OUTPUT_DIR / "yes24_categories.csv"

with output.open(
    "w",
    encoding="utf-8-sig",
    newline="",
) as f:

    writer = csv.DictWriter(
        f,
        fieldnames=[
            "category_id",
            "category_name",
            "full_path",
        ],
    )

    writer.writeheader()
    writer.writerows(rows)

print(f"\n국내도서 카테고리: {len(rows)}개")
print(f"저장 완료: {output}")