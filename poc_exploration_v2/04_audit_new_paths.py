
import csv
import json
from collections import defaultdict
from pathlib import Path

RESULT_DIR = Path(__file__).resolve().parent / "results"
TOP_N = 30


def load_latest():
    files = sorted(RESULT_DIR.glob("*_new_only.csv"))
    if not files:
        raise FileNotFoundError("new_only CSV 파일이 없습니다.")

    path = files[-1]
    print(f"분석 파일: {path.name}")

    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    return rows


def analyze(row):
    evidence = json.loads(row["evidence_json"])

    # 같은 키워드를 여러 토픽이 찾았더라도
    # 독립적인 연결 키워드는 하나로 계산
    keyword_groups = defaultdict(list)

    for ev in evidence:
        keyword_groups[ev["keyword"]].append(ev)

    unique_keywords = len(keyword_groups)
    unique_topics = len({ev["query"] for ev in evidence})

    # 서로 다른 키워드가 2개 이상 연결한 경우만
    # 다중 근거 후보로 표시
    multiple_support = unique_keywords >= 2

    # 연결 키워드별 대표 경로
    representative = []

    for keyword, paths in keyword_groups.items():
        best = max(paths, key=lambda x: x["score"])
        representative.append(best)

    representative.sort(
        key=lambda x: x["score"], reverse=True
    )

    return {
        "rank": int(row["rank"]),
        "title": row["title"],
        "content_id": row["content_id"],
        "score": float(row["rank_score"]),
        "unique_keywords": unique_keywords,
        "unique_topics": unique_topics,
        "multiple_support": multiple_support,
        "evidence": representative,
    }


def show(title, items):
    print(f"\n{'=' * 65}")
    print(title)
    print("=" * 65)

    for item in items[:TOP_N]:
        print(
            f"\n[{item['rank']}] {item['title']} "
            f"(ID={item['content_id']})"
        )
        print(
            f"  score={item['score']:.4f} | "
            f"키워드={item['unique_keywords']} | "
            f"토픽={item['unique_topics']}"
        )

        for ev in item["evidence"][:5]:
            print(
                f"  {ev['query']} → {ev['keyword']} "
                f"(sim={ev['score']:.4f}, df={ev['df']})"
            )


def main():
    rows = load_latest()
    analyzed = [analyze(row) for row in rows]

    single = [
        x for x in analyzed
        if not x["multiple_support"]
    ]

    multiple = [
        x for x in analyzed
        if x["multiple_support"]
    ]

    multiple.sort(
        key=lambda x: (
            -x["unique_keywords"],
            -x["unique_topics"],
            x["rank"],
        )
    )

    print("\n[전체 통계]")
    print(f"신규 작품: {len(analyzed)}")
    print(f"단일 키워드 연결: {len(single)}")
    print(f"복수 키워드 연결: {len(multiple)}")

    show("A. 기존 점수 기준 상위 30개", analyzed)
    show("B. 복수 키워드 근거가 있는 작품", multiple)


if __name__ == "__main__":
    main()
