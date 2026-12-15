
import csv
import hashlib
import json
import time
from collections import Counter, defaultdict
from datetime import datetime
from importlib import import_module
from pathlib import Path

import numpy as np
import psycopg
from sentence_transformers import SentenceTransformer

data = import_module("01_load_data")

DATABASE_URL = data.DATABASE_URL
CONTENT_ID = 79246
PROMPT_VERSION = "semantic-expansion-v5.2"
MODEL_NAME = "intfloat/multilingual-e5-base"

TOP_K = 20
BATCH_SIZE = 32
MAX_LENGTH = 512
REPORT_EVERY = 500

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / ".cache" / "e5_documents"
RESULT_DIR = ROOT / "results"

CACHE_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR.mkdir(parents=True, exist_ok=True)


def load_queries(conn):
    topics = data.load_topics(conn, CONTENT_ID)
    queries = []

    for topic in topics:
        if isinstance(topic, dict):
            name = topic["name"]
            version = topic["prompt_version"]
        else:
            # 실제 load_topics() 반환 구조
            # (id, name, role, description, ..., prompt_version, ...)
            name = topic[1]
            version = topic[6]

        if (
            version == PROMPT_VERSION
            and isinstance(name, str)
            and name.strip()
        ):
            queries.append(name.strip())

    queries = list(dict.fromkeys(queries))

    if not queries:
        raise ValueError(
            f"{PROMPT_VERSION} 토픽을 찾지 못했습니다."
        )

    return queries


def load_documents(conn):
    with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute("""
            SELECT
                c.content_id,
                c.title,
                c.content_type,
                c.release_year,
                COALESCE(
                    NULLIF(BTRIM(md.overview), ''),
                    NULLIF(BTRIM(td.overview), '')
                ) AS overview
            FROM content c
            LEFT JOIN movie_detail md
                ON md.content_id = c.content_id
            LEFT JOIN tv_detail td
                ON td.content_id = c.content_id
            WHERE c.content_type IN ('movie', 'tv')
            ORDER BY c.content_id
        """)
        documents = cur.fetchall()

        cur.execute("""
            SELECT DISTINCT
                ck.content_id,
                ck.keyword_normalized AS keyword
            FROM content_keyword ck
            JOIN content c
                ON c.content_id = ck.content_id
            WHERE c.content_type IN ('movie', 'tv')
              AND ck.keyword_normalized IS NOT NULL
              AND BTRIM(ck.keyword_normalized) <> ''
            ORDER BY ck.content_id, keyword
        """)
        keyword_rows = cur.fetchall()

    keyword_map = defaultdict(list)

    for row in keyword_rows:
        keyword_map[row["content_id"]].append(row["keyword"])

    for doc in documents:
        doc["keywords"] = keyword_map.get(doc["content_id"], [])
        doc["keyword_text"] = ", ".join(doc["keywords"])

    return documents


def inspect_overviews(documents):
    overviews = [
        d["overview"]
        for d in documents
        if d["overview"]
    ]

    lengths = [len(text) for text in overviews]
    counts = Counter(overviews)

    duplicate_groups = {
        text: count
        for text, count in counts.items()
        if count > 1
    }

    stats = {
        "total_documents": len(documents),
        "with_overview": len(overviews),
        "under_50_chars": sum(n < 50 for n in lengths),
        "50_to_99_chars": sum(50 <= n < 100 for n in lengths),
        "100_chars_or_more": sum(n >= 100 for n in lengths),
        "duplicate_overview_groups": len(duplicate_groups),
        "documents_in_duplicate_groups": sum(
            duplicate_groups.values()
        ),
        "overview_equals_title": sum(
            bool(d["overview"])
            and d["overview"].strip() == d["title"].strip()
            for d in documents
            if d["title"]
        ),
        "without_keywords_with_overview": sum(
            bool(d["overview"]) and not d["keywords"]
            for d in documents
        ),
    }

    print("\n[줄거리 품질]")
    for key, value in stats.items():
        print(f"{key}: {value:,}")

    return stats


def prepare_channel(documents, channel):
    records = []

    for doc in documents:
        text = (
            doc["keyword_text"]
            if channel == "keywords"
            else doc["overview"]
        )

        if not text or not text.strip():
            continue

        records.append({
            "content_id": doc["content_id"],
            "text": text.strip(),
        })

    return records


def cache_path(channel, records):
    digest = hashlib.sha256()

    settings = {
        "model": MODEL_NAME,
        "channel": channel,
        "prefix": "passage:",
        "max_length": MAX_LENGTH,
        "normalize_embeddings": True,
    }

    digest.update(
        json.dumps(settings, sort_keys=True).encode()
    )

    for record in records:
        digest.update(
            json.dumps(
                record,
                ensure_ascii=False,
                sort_keys=True,
            ).encode()
        )
        digest.update(b"\n")

    return CACHE_DIR / (
        f"{channel}_{digest.hexdigest()[:24]}.npy"
    )


def encode_channel(model, records, channel):
    if not records:
        raise ValueError(f"{channel}: 임베딩할 데이터가 없습니다.")

    path = cache_path(channel, records)

    if path.exists():
        matrix = np.load(path, mmap_mode="r")

        if matrix.shape == (len(records), 768):
            print(f"[{channel}] 캐시 재사용: {len(records):,}개")
            return matrix

        print(f"[{channel}] 캐시 크기 불일치, 재생성")

    print(f"\n[{channel}] 임베딩 시작: {len(records):,}개")

    matrix = np.empty(
        (len(records), 768),
        dtype=np.float32,
    )

    started = time.perf_counter()

    for start in range(0, len(records), BATCH_SIZE):
        batch = records[start:start + BATCH_SIZE]

        encoded = model.encode(
            ["passage: " + row["text"] for row in batch],
            batch_size=BATCH_SIZE,
            normalize_embeddings=True,
            show_progress_bar=False,
            convert_to_numpy=True,
        )

        end = start + len(batch)
        matrix[start:end] = encoded

        if (
            end % REPORT_EVERY < BATCH_SIZE
            or end == len(records)
        ):
            elapsed = time.perf_counter() - started
            speed = end / max(elapsed, 0.001)
            remaining = (len(records) - end) / max(speed, 0.001)

            print(
                f"[{channel}] {end:,}/{len(records):,} "
                f"| {speed:.1f}개/초 "
                f"| 남은 시간 약 {remaining / 60:.1f}분"
            )

    np.save(path, matrix)
    print(f"[{channel}] 캐시 저장: {path.name}")

    return matrix


def retrieve(
    channel,
    scope,
    records,
    vectors,
    query_vectors,
    queries,
    metadata,
    allowed_ids=None,
):
    ids = np.array(
        [r["content_id"] for r in records],
        dtype=np.int64,
    )

    if allowed_ids is None:
        indices = np.arange(len(records))
    else:
        indices = np.flatnonzero(
            np.isin(ids, list(allowed_ids))
        )

    if len(indices) == 0:
        return []

    # 공통/전체 코퍼스별로 후보 집합을 제한한다.
    selected_vectors = np.asarray(
        vectors[indices],
        dtype=np.float32,
    )

    scores = query_vectors @ selected_vectors.T

    rows = []

    for qi, query in enumerate(queries):
        order = np.argsort(scores[qi])[::-1]
        rank = 0

        for position in order:
            idx = indices[position]
            content_id = int(ids[idx])

            if content_id == CONTENT_ID:
                continue

            rank += 1
            doc = metadata[content_id]

            rows.append({
                "channel": channel,
                "scope": scope,
                "query": query,
                "query_rank": rank,
                "content_id": content_id,
                "title": doc["title"],
                "content_type": doc["content_type"],
                "release_year": doc["release_year"],
                "score": round(float(scores[qi, position]), 6),
                "has_keywords": bool(doc["keywords"]),
                "has_overview": bool(doc["overview"]),
                "keyword_count": len(doc["keywords"]),
            })

            if rank >= TOP_K:
                break

    return rows


def summarize(rows, label):
    by_content = defaultdict(list)

    for row in rows:
        by_content[row["content_id"]].append(row)

    ranked = sorted(
        by_content.items(),
        key=lambda pair: max(
            r["score"] for r in pair[1]
        ),
        reverse=True,
    )

    print(f"\n{'=' * 65}")
    print(label)
    print("=" * 65)
    print(f"토픽별 검색 행: {len(rows)}")
    print(f"중복 제거 작품: {len(by_content)}")
    print(
        "키워드 없는 작품: "
        f"{sum(not group[0]['has_keywords'] for group in by_content.values())}"
    )

    for i, (cid, group) in enumerate(ranked[:20], 1):
        best = max(group, key=lambda r: r["score"])
        print(
            f"{i:2}. {best['title']} "
            f"| sim={best['score']:.4f} "
            f"| 토픽 등장={len(group)}"
        )
        print(f"    {best['query']}")

    hubs = sorted(
        by_content.items(),
        key=lambda pair: (
            -len(pair[1]),
            -max(r["score"] for r in pair[1]),
        ),
    )

    print("\n[반복 등장 작품 TOP 10]")

    for cid, group in hubs[:10]:
        print(
            f"{group[0]['title']}: "
            f"{len(group)}/{len(set(r['query'] for r in rows))}개 토픽"
        )

    return set(by_content)


def save_csv(path, rows):
    if not rows:
        return

    with path.open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=list(rows[0]),
        )
        writer.writeheader()
        writer.writerows(rows)


def main():
    started = time.perf_counter()

    with psycopg.connect(DATABASE_URL) as conn:
        documents = load_documents(conn)
        queries = load_queries(conn)

    metadata = {
        d["content_id"]: d
        for d in documents
    }

    print(f"영화·드라마: {len(documents):,}편")
    print(f"LLM 토픽: {len(queries)}개")

    for i, query in enumerate(queries, 1):
        print(f"  {i}. {query}")

    quality = inspect_overviews(documents)

    keyword_records = prepare_channel(documents, "keywords")
    overview_records = prepare_channel(documents, "overview")

    keyword_ids = {
        r["content_id"] for r in keyword_records
    }
    overview_ids = {
        r["content_id"] for r in overview_records
    }

    common_ids = keyword_ids & overview_ids
    overview_only_ids = overview_ids - keyword_ids

    print("\n[검색 대상]")
    print(f"키워드 묶음: {len(keyword_ids):,}")
    print(f"줄거리: {len(overview_ids):,}")
    print(f"공통 대상: {len(common_ids):,}")
    print(f"줄거리만 존재: {len(overview_only_ids):,}")

    model = SentenceTransformer(MODEL_NAME)
    model.max_seq_length = MAX_LENGTH

    query_vectors = model.encode(
        ["query: " + q for q in queries],
        normalize_embeddings=True,
        show_progress_bar=False,
        convert_to_numpy=True,
    ).astype(np.float32)

    keyword_vectors = encode_channel(
        model, keyword_records, "keywords"
    )
    overview_vectors = encode_channel(
        model, overview_records, "overview"
    )

    experiments = [
        (
            "C_common",
            "keywords",
            keyword_records,
            keyword_vectors,
            common_ids,
        ),
        (
            "D_common",
            "overview",
            overview_records,
            overview_vectors,
            common_ids,
        ),
        (
            "D_all",
            "overview",
            overview_records,
            overview_vectors,
            None,
        ),
        (
            "D_no_keywords",
            "overview",
            overview_records,
            overview_vectors,
            overview_only_ids,
        ),
    ]

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate_sets = {}

    for label, channel, records, vectors, allowed in experiments:
        rows = retrieve(
            channel=channel,
            scope=label,
            records=records,
            vectors=vectors,
            query_vectors=query_vectors,
            queries=queries,
            metadata=metadata,
            allowed_ids=allowed,
        )

        candidate_sets[label] = summarize(rows, label)

        save_csv(
            RESULT_DIR / f"{timestamp}_05_{label}.csv",
            rows,
        )

    c_ids = candidate_sets["C_common"]
    d_ids = candidate_sets["D_common"]
    d_all = candidate_sets["D_all"]

    print(f"\n{'=' * 65}")
    print("[최종 비교]")
    print("=" * 65)
    print(f"C 공통 후보: {len(c_ids)}")
    print(f"D 공통 후보: {len(d_ids)}")
    print(f"C ∩ D 공통 후보: {len(c_ids & d_ids)}")
    print(f"D 전체 후보: {len(d_all)}")
    print(
        "D 전체 후보 중 키워드 없는 작품: "
        f"{sum(not metadata[cid]['keywords'] for cid in d_all)}"
    )

    settings = {
        "timestamp": timestamp,
        "content_id": CONTENT_ID,
        "prompt_version": PROMPT_VERSION,
        "model": MODEL_NAME,
        "query_prefix": "query:",
        "passage_prefix": "passage:",
        "max_seq_length": MAX_LENGTH,
        "batch_size": BATCH_SIZE,
        "top_k_per_query": TOP_K,
        "normalize_embeddings": True,
        "truncation": "model_default_truncation",
        "queries": queries,
        "corpus_sizes": {
            "keywords": len(keyword_ids),
            "overview": len(overview_ids),
            "common": len(common_ids),
            "overview_only": len(overview_only_ids),
        },
        "quality": quality,
        "elapsed_seconds": round(
            time.perf_counter() - started, 2
        ),
        "note": (
            "Read-only retrieval experiment. "
            "Similarity is candidate evidence, not a verified relation."
        ),
    }

    with (
        RESULT_DIR / f"{timestamp}_05_config.json"
    ).open("w", encoding="utf-8") as f:
        json.dump(
            settings,
            f,
            ensure_ascii=False,
            indent=2,
        )

    print(f"\n완료. 결과 저장: {RESULT_DIR}")


if __name__ == "__main__":
    main()
