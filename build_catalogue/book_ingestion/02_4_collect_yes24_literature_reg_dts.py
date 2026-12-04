import json
import re
import time

from pathlib import Path
from collections import defaultdict

import requests
from bs4 import BeautifulSoup


ROOT = Path(__file__).resolve().parent / "results"

CACHE = ROOT / "yes24_catalogue_pages_reg_dts"
OUTPUT = ROOT / "yes24_literature_catalogue_reg_dts.json"

PAGE_SIZE = 120
DELAY = 2.0

ADAPTATION = "001001046012008"

categories = json.loads(
    (ROOT / "yes24_literature_subcategories.json")
    .read_text(encoding="utf-8")
)

assert len(categories) == 24


def save_json(path, data):

    path.parent.mkdir(
        parents=True, exist_ok=True
    )

    tmp = path.with_suffix(".json.tmp")

    tmp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    tmp.replace(path)


def fetch_page(session, cid, name, page):

    url = (
        "https://www.yes24.com"
        f"/product/category/display/{cid}"
    )

    response = session.get(
        url,
        params={
            "page": page,
            "size": PAGE_SIZE,
            "order": "REG_DTS",
        },
        timeout=30
    )

    response.raise_for_status()

    soup = BeautifulSoup(
        response.text, "html.parser"
    )

    active_sort = soup.select_one(
        '[data-search-type="order"].on'
    )

    if (
        not active_sort
        or active_sort.get("data-search-value") != "REG_DTS"
    ):
        raise RuntimeError("등록일순 적용 실패")

    ids = set()

    for a in soup.select("a.gd_name[href]"):

        match = re.search(
            r"/(?:product/)?goods/(\d+)",
            a["href"]
        )

        if match:
            ids.add(match.group(1))

    # 페이지 이동 버튼 확인
    page_numbers = set()

    for a in soup.select(
        'a.num[onclick], a.next[onclick]'
    ):

        match = re.search(
            r"changeCategoryProductParam"
            r"\(\s*this\s*,\s*(\d+)\s*\)",
            a["onclick"]
        )

        if match:
            page_numbers.add(
                int(match.group(1))
            )

    forward = sorted(
        n for n in page_numbers
        if n > page
    )

    if not ids:
        raise RuntimeError(
            f"빈 페이지 반환: {cid}/{page}"
        )

    if len(ids) > PAGE_SIZE:
        raise RuntimeError(
            f"페이지 상품 수 초과: {len(ids)}"
        )

    if forward and forward[0] != page + 1:
        raise RuntimeError(
            f"페이지 이동 불일치: {forward}"
        )

    if not page_numbers and (
        page > 1 or len(ids) == PAGE_SIZE
    ):
        raise RuntimeError(
            f"페이지네이션 확인 불가: {cid}/{page}"
        )

    return {
        "category_id": cid,
        "category_name": name,
        "page": page,
        "page_size": PAGE_SIZE,
        "product_ids": sorted(ids),
        "forward_pages": forward,
        "is_last_page": not forward,
    }


def collect_category(session, cid, name):

    seen = set()
    page = 1

    while True:

        path = (
            CACHE / cid / f"page_{page:03d}.json"
        )

        cached = path.exists()

        if cached:

            row = json.loads(
                path.read_text(encoding="utf-8")
            )

            assert row["category_id"] == cid
            assert row["page"] == page
            assert row["page_size"] == PAGE_SIZE

        else:

            row = fetch_page(
                session, cid, name, page
            )

        ids = set(row["product_ids"])

        if not ids:
            raise RuntimeError("빈 페이지")

        if len(ids) != len(row["product_ids"]):
            raise RuntimeError("페이지 내부 중복")

        overlap = ids & seen

        if overlap:
            raise RuntimeError(
                f"이전 페이지와 중복: "
                f"{name}/{page} | {len(overlap)}개"
            )

        if not cached:
            save_json(path, row)

        seen.update(ids)

        print(
            f"{name} | page={page} "
            f"| 상품={len(ids)} "
            f"| 누적={len(seen)} "
            f"| {'CACHE' if cached else 'FETCH'}",
            flush=True
        )

        if not cached:
            time.sleep(DELAY)

        if row["is_last_page"]:
            break

        page += 1

    return seen


def main():

    session = requests.Session()

    session.headers.update({
        "User-Agent": "Mozilla/5.0",
        "Accept-Language": "ko-KR,ko;q=0.9",
    })

    product_categories = defaultdict(set)

    category_counts = {}

    # 기존 원작 카탈로그 재사용
    adaptation = json.loads(
        (ROOT / "yes24_adaptation_catalogue.json")
        .read_text(encoding="utf-8")
    )

    try:

        for i, (cid, name) in enumerate(
            categories.items(), 1
        ):

            print(
                f"\n=== [{i}/24] {name} ===",
                flush=True
            )

            if cid == ADAPTATION:

                ids = set(adaptation["product_ids"])

                assert len(ids) == 2001

                print("기존 카탈로그 재사용:", len(ids))

            else:

                ids = collect_category(
                    session, cid, name
                )

            category_counts[cid] = {
                "name": name,
                "products": len(ids),
            }

            for pid in ids:
                product_categories[pid].add(cid)

            print(
                f"카테고리 완료: {len(ids)}개"
                f" | 전체 고유 상품: "
                f"{len(product_categories)}",
                flush=True
            )

    finally:

        session.close()

    # 기존 수집 상품 ID 확보
    existing = set()

    for path in sorted(
        ROOT.glob("yes24_books_*.jsonl")
    ):

        with path.open(encoding="utf-8") as f:

            for line in f:

                if not line.strip():
                    continue

                row = json.loads(line)

                pid = row.get("yes24_product_id")

                if pid:
                    existing.add(str(pid))

    all_ids = set(product_categories)

    # 현재 원작 상세 수집 대상과 중복 방지
    reserved = set(
        adaptation["new_product_ids"]
    )

    new_ids = all_ids - existing

    pending = new_ids - reserved

    result = {
        "category_count": len(category_counts),

        "category_counts": category_counts,

        "total_unique_products": len(all_ids),

        "existing_products": len(
            all_ids & existing
        ),

        "new_products": len(new_ids),

        "reserved_adaptation_products": len(
            new_ids & reserved
        ),

        "pending_detail_products": len(pending),

        "product_categories": {
            pid: sorted(cids)
            for pid, cids
            in sorted(product_categories.items())
        },

        "new_product_ids": sorted(new_ids),

        "pending_detail_product_ids":
            sorted(pending),
    }

    assert len(category_counts) == 24

    save_json(OUTPUT, result)

    print("\n=== 전체 문학 카탈로그 수집 완료 ===")

    for value in category_counts.values():
        print(
            value["name"],
            value["products"]
        )

    print("\n고유 상품:", len(all_ids))
    print("기존 상품:", len(all_ids & existing))
    print("신규 상품:", len(new_ids))
    print("원작 수집 예약:", len(new_ids & reserved))
    print("추가 상세 조회 대상:", len(pending))

    print("\n저장:", OUTPUT)
    print("유료 API 호출 없음")
    print("DB 변경 없음")


if __name__ == "__main__":
    main()
