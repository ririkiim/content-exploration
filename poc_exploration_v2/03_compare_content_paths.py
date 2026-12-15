
import csv
import json
from collections import defaultdict
from datetime import datetime
from importlib import import_module
from pathlib import Path

import numpy as np
import psycopg
from psycopg.rows import dict_row
from sentence_transformers import SentenceTransformer

load_data = import_module("01_load_data")
finder = import_module("02_find_candidates")

DATABASE_URL = load_data.DATABASE_URL
CONTENT_ID = finder.CONTENT_ID
TOP_K = finder.TOP_K
MODEL_NAME = finder.MODEL_NAME

PROMPT_VERSION = "semantic-expansion-v5.2"
RESULT_LIMIT = 10
MAX_DF = None  # 초기 실험에서는 허브 키워드도 관찰
OUTPUT_DIR = Path(__file__).resolve().parent / "results"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def clean(text):
    return finder.normalize(text)


def is_noise(text):
    """명백한 형식 오류만 제외한다."""
    text = clean(text)

    if not text:
        return True

    if not any(c.isalnum() for c in text):
        return True

    # 명백한 전체 문자열 반복만 제외
    for n in range(1, len(text) // 2 + 1):
        if len(text) % n == 0:
            part = text[:n]
            if text == part * (len(text) // n):
                return True

    return False


def load_content_keywords(conn):
    """키워드별 실제 작품 연결을 조회한다."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT
                ck.keyword_normalized AS keyword,
                c.content_id,
                c.title,
                c.content_type,
                c.release_year
            FROM content_keyword ck
            JOIN content c
              ON c.content_id = ck.content_id
            WHERE ck.keyword_normalized IS NOT NULL
              AND ck.keyword_normalized <> ''
            """
        )
        rows = cur.fetchall()

    index = defaultdict(list)

    for row in rows:
        if not is_noise(row["keyword"]):
            index[row["keyword"]].append(row)

    return index


def get_inputs(conn):
    keywords = load_data.load_keywords(conn, CONTENT_ID)
    topics = load_data.load_topics(conn, CONTENT_ID)

    keyword_inputs = sorted({
        clean(k["name"])
        for k in keywords
        if not is_noise(k["name"])
    })

    topic_inputs = sorted({
        clean(t["name"])
        for t in topics
        if t["prompt_version"] == PROMPT_VERSION
        and not is_noise(t["name"])
    })

    return keyword_inputs, topic_inputs


def get_neighbors(model, queries, vocabulary, vectors):
    query_vectors = finder.encode_cached(
        model, queries, prefix="query"
    )

    # 정확 일치 후보를 제외해도 K개가 남도록 여유 있게 검색
    raw = finder.search(
        query_vectors,
        vectors,
        vocabulary,
        TOP_K + 1,
    )

    result = {}

    for query, candidates in zip(queries, raw):
        result[query] = [
            c for c in candidates
            if c["name"] != query
            and not is_noise(c["name"])
            and (MAX_DF is None or c["df"] <= MAX_DF)
        ][:TOP_K]

    return result


def add_path(paths, row, source_type, query, keyword,
             score, df, match_type):
    content_id = row["content_id"]

    if content_id == CONTENT_ID:
        return

    if content_id not in paths:
        paths[content_id] = {
            "content_id": content_id,
            "title": row["title"],
            "content_type": row["content_type"],
            "release_year": row["release_year"],
            "evidence": [],
            "seen": set(),
        }

    key = (source_type, query, keyword, match_type)

    if key in paths[content_id]["seen"]:
        return

    paths[content_id]["seen"].add(key)
    paths[content_id]["evidence"].append({
        "source": source_type,
        "query": query,
        "keyword": keyword,
        "score": round(float(score), 4),
        "df": int(df),
        "match_type": match_type,
    })


def build_paths(inputs, source_type, neighbors, index, df_map):
    paths = {}

    for query in inputs:
        # 원본 키워드의 정확 일치 경로
        if source_type == "keyword" and query in index:
            for row in index[query]:
                add_path(
                    paths, row, source_type, query, query,
                    1.0, df_map[query], "exact"
                )

        # E5로 발견한 키워드 경로
        for candidate in neighbors.get(query, []):
            keyword = candidate["name"]

            for row in index.get(keyword, []):
                add_path(
                    paths, row, source_type, query, keyword,
                    candidate["score"],
                    candidate["df"],
                    "e5",
                )

    return paths


def merge_paths(base, extra):
    merged = {}

    for source in (base, extra):
        for cid, item in source.items():
            if cid not in merged:
                merged[cid] = {
                    **item,
                    "evidence": list(item["evidence"]),
                    "seen": set(item["seen"]),
                }
                continue

            for ev in item["evidence"]:
                key = (
                    ev["source"], ev["query"],
                    ev["keyword"], ev["match_type"]
                )
                if key not in merged[cid]["seen"]:
                    merged[cid]["seen"].add(key)
                    merged[cid]["evidence"].append(ev)

    return merged


def rank_paths(paths):
    """초기 관찰용 단순 점수. 검증된 관련성 점수는 아니다."""
    ranked = []

    for item in paths.values():
        evidence = item["evidence"]

        def path_score(ev):
            idf = 1.0 / np.log2(ev["df"] + 2)
            return ev["score"] * idf

        best = max(path_score(ev) for ev in evidence)

        # 경로가 많을수록 소폭 가산
        support = min(len(evidence), 5)
        score = best + 0.03 * (support - 1)

        ranked.append({
            **item,
            "rank_score": round(float(score), 4),
            "path_count": len(evidence),
        })

    return sorted(
        ranked,
        key=lambda x: (-x["rank_score"], x["content_id"])
    )


def print_results(title, ranked, baseline_ids=None):
    print(f"\n{'=' * 70}")
    print(f"{title}: 총 {len(ranked)}개 작품")
    print("=" * 70)

    for i, item in enumerate(ranked[:RESULT_LIMIT], 1):
        is_new = (
            baseline_ids is not None
            and item["content_id"] not in baseline_ids
        )

        marker = " [NEW]" if is_new else ""

        print(
            f"\n{i}. {item['title']} "
            f"({item['release_year']}) "
            f"ID={item['content_id']}{marker}"
        )
        print(
            f"   score={item['rank_score']:.4f}, "
            f"paths={item['path_count']}"
        )

        evidence = sorted(
            item["evidence"],
            key=lambda ev: (
                ev["match_type"] != "exact",
                -ev["score"],
            )
        )

        for ev in evidence[:5]:
            print(
                f"   [{ev['source']}/{ev['match_type']}] "
                f"{ev['query']} → {ev['keyword']} "
                f"(sim={ev['score']:.4f}, df={ev['df']})"
            )


def save_csv(path, ranked, baseline_ids=None):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow([
            "rank", "content_id", "title", "content_type",
            "release_year", "rank_score", "path_count",
            "is_new", "evidence_json"
        ])

        for i, item in enumerate(ranked, 1):
            writer.writerow([
                i,
                item["content_id"],
                item["title"],
                item["content_type"],
                item["release_year"],
                item["rank_score"],
                item["path_count"],
                (
                    item["content_id"] not in baseline_ids
                    if baseline_ids is not None else False
                ),
                json.dumps(item["evidence"], ensure_ascii=False),
            ])


def main():
    with psycopg.connect(
        DATABASE_URL, row_factory=dict_row
    ) as conn:
        keyword_inputs, topic_inputs = get_inputs(conn)
        vocabulary = [
            v for v in finder.load_vocabulary(conn)
            if not is_noise(v["name"])
        ]
        index = load_content_keywords(conn)

    df_map = {v["name"]: int(v["df"]) for v in vocabulary}

    print(f"원본 키워드: {len(keyword_inputs)}개")
    print(f"LLM 토픽: {len(topic_inputs)}개")
    print(f"정제 후 어휘: {len(vocabulary)}개")

    model = SentenceTransformer(MODEL_NAME)

    vocabulary_vectors = finder.encode_cached(
        model,
        [v["name"] for v in vocabulary],
        prefix="passage",
    )

    queries = sorted(set(keyword_inputs + topic_inputs))
    neighbors = get_neighbors(
        model, queries, vocabulary, vocabulary_vectors
    )

    keyword_paths = build_paths(
        keyword_inputs, "keyword",
        neighbors, index, df_map
    )
    topic_paths = build_paths(
        topic_inputs, "llm_topic",
        neighbors, index, df_map
    )

    # A: 원본 키워드만
    baseline = rank_paths(keyword_paths)

    # B: 원본 키워드 + LLM 토픽
    combined = rank_paths(
        merge_paths(keyword_paths, topic_paths)
    )

    baseline_ids = set(keyword_paths)
    combined_ids = set(combined_item["content_id"]
                       for combined_item in combined)

    new_ids = combined_ids - baseline_ids
    new_ranked = [
        item for item in combined
        if item["content_id"] in new_ids
    ]

    print_results("A. 원본 키워드", baseline)
    print_results(
        "B. 원본 키워드 + LLM 토픽",
        combined,
        baseline_ids,
    )
    print_results(
        "C. LLM 토픽으로 새로 발견한 작품",
        new_ranked,
        baseline_ids,
    )

    print("\n[비교 요약]")
    print(f"A 전체 도달 작품: {len(baseline_ids)}")
    print(f"B 전체 도달 작품: {len(combined_ids)}")
    print(f"LLM 토픽으로 추가된 작품: {len(new_ids)}")
    print(
        "상위 10개 중 신규 작품: "
        f"{sum(x['content_id'] in new_ids for x in combined[:10])}"
    )

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    save_csv(
        OUTPUT_DIR / f"{stamp}_baseline.csv",
        baseline,
    )
    save_csv(
        OUTPUT_DIR / f"{stamp}_combined.csv",
        combined,
        baseline_ids,
    )
    save_csv(
        OUTPUT_DIR / f"{stamp}_new_only.csv",
        new_ranked,
        baseline_ids,
    )

    config = {
        "content_id": CONTENT_ID,
        "model": MODEL_NAME,
        "query_prefix": "query",
        "vocabulary_prefix": "passage",
        "top_k": TOP_K,
        "max_df": MAX_DF,
        "prompt_version": PROMPT_VERSION,
        "keyword_count": len(keyword_inputs),
        "topic_count": len(topic_inputs),
        "vocabulary_count": len(vocabulary),
        "ranking": "best(sim/log2(df+2)) + 0.03*(min(paths,5)-1)",
        "note": (
            "Exploratory ranking only. "
            "Newly reached does not imply relevant."
        ),
    }

    (OUTPUT_DIR / f"{stamp}_config.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print(f"\n결과 저장 완료: {OUTPUT_DIR}")


if __name__ == "__main__":
    main()
