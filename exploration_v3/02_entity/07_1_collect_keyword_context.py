
import argparse
import csv
import hashlib
import json
import random
import re
from collections import Counter, defaultdict
from pathlib import Path


SEED = 42
VERSION = "07_1_v3_1"

CONTEXT_FIELDS = [
    "term",
    "keyword_id",
    "content_id",
    "canonical_content_id",
    "content_type",
    "title",
    "release_year",
    "decade",
    "overview",
    "source_name",
    "keyword_name",
    "other_keywords",
    "other_keyword_count",
    "keyword_mention_count",
    "mention_snippets",
    "mention_method",
    "context_source",
    "sampling_method",
    "sampling_seed",
    "content_df",
    "sample_status",
]

SUMMARY_FIELDS = [
    "term",
    "candidate_count",
    "raw_content_count",
    "content_df",
    "selected_content_count",
    "with_overview_count",
    "with_title_count",
    "selected_overview_ratio",
    "min_overview_available",
    "total_keyword_mentions",
    "sample_status",
    "context_status",
    "sampling_method",
    "sampling_seed",
]


def clean(value):
    value = str(value or "").strip()

    if value.upper() in {"NULL", "NONE", "NAN"}:
        return ""

    return value


def read_csv(path, required):
    with path.open(
        encoding="utf-8-sig",
        newline="",
    ) as f:
        reader = csv.DictReader(f)

        missing = set(required) - set(
            reader.fieldnames or []
        )

        if missing:
            raise ValueError(
                f"{path}: 누락 컬럼 {sorted(missing)}"
            )

        return list(reader)


def write_csv(path, rows, fields):
    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as f:
        writer = csv.DictWriter(
            f,
            fieldnames=fields,
            extrasaction="ignore",
        )

        writer.writeheader()
        writer.writerows(rows)


def sha256(path):
    digest = hashlib.sha256()

    with path.open("rb") as f:
        for block in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            digest.update(block)

    return digest.hexdigest()


def file_info(path):
    return {
        "path": str(path.resolve()),
        "sha256": sha256(path),
    }


def decade_of(year):
    try:
        year = int(clean(year))
        return str((year // 10) * 10)

    except ValueError:
        return "UNKNOWN"


def mention_info(term, title, overview, limit=5):
    """
    제목과 줄거리에서 키워드의 정확한
    문자열 언급을 찾는다.

    주의:
    - 번역어와 동의어는 검색하지 않는다.
    - 단어 내부 부분 일치도 포함될 수 있다.
    - 의미 일치 여부를 검증하지 않는다.
    """

    if not term:
        return 0, [], "EXACT_SURFACE"

    pattern = re.compile(
        re.escape(term),
        re.IGNORECASE,
    )

    count = 0
    snippets = []

    for field, value in [
        ("title", title),
        ("overview", overview),
    ]:
        if not value:
            continue

        for match in pattern.finditer(value):
            count += 1

            if len(snippets) < limit:
                start = max(
                    0,
                    match.start() - 70,
                )

                end = min(
                    len(value),
                    match.end() + 70,
                )

                snippets.append({
                    "field": field,
                    "text": value[start:end].replace(
                        "\n", " "
                    ),
                })

    return count, snippets, "EXACT_SURFACE"


def stable_seed(term, seed):
    value = hashlib.sha256(
        f"{seed}:{term}".encode("utf-8")
    ).digest()

    return int.from_bytes(
        value[:8],
        "big",
    )


def stratified_sample(rows, limit, seed, term):
    """
    출처 × 콘텐츠 유형 × 연대 기준 층화 추출.

    - 작품 수가 limit 이하면 전부 사용
    - limit 초과면 시드 고정 추출
    - 각 층을 순환하면서 선택
    - 동일 입력과 시드에서는 같은 결과 생성

    source_name이 복수이면 조합 자체를
    하나의 층 구분값으로 사용한다.
    """

    if len(rows) <= limit:
        return list(rows), "ALL_CONTENTS"

    groups = defaultdict(list)

    for row in rows:
        source_group = (
            row["source_name"] or "UNKNOWN"
        )

        key = (
            source_group,
            row["content_type"] or "UNKNOWN",
            row["decade"],
        )

        groups[key].append(row)

    rng = random.Random(
        stable_seed(term, seed)
    )

    for group in groups.values():
        group.sort(
            key=lambda x: x["canonical_content_id"]
        )

        rng.shuffle(group)

    keys = sorted(groups)
    rng.shuffle(keys)

    selected = []

    while len(selected) < limit:
        progressed = False

        for key in keys:
            if groups[key]:
                selected.append(
                    groups[key].pop()
                )

                progressed = True

                if len(selected) >= limit:
                    break

        if not progressed:
            break

    return (
        selected,
        "SEEDED_STRATIFIED_ROUND_ROBIN",
    )


def load_canonical_map(path):
    """
    선택적 정식 카탈로그 매핑 CSV.

    필수 컬럼:
    source_name,content_id,canonical_content_id

    해당 파일이 없으면 DB의 전역 content_id를
    기준으로 동일 작품을 판단한다.

    정식 매핑 파일을 사용하는 경우,
    동일 content_id에 서로 다른 canonical ID가
    부여되면 오류를 발생시킨다.
    """

    if not path:
        return {}

    rows = read_csv(
        path,
        {
            "source_name",
            "content_id",
            "canonical_content_id",
        },
    )

    mapping = {}
    canonical_by_content = {}

    for row in rows:
        source = clean(row["source_name"])
        cid = clean(row["content_id"])
        canonical = clean(
            row["canonical_content_id"]
        )

        if not source or not cid or not canonical:
            continue

        key = (source, cid)

        if (
            key in mapping
            and mapping[key] != canonical
        ):
            raise ValueError(
                f"서로 다른 canonical ID: {key}"
            )

        if (
            cid in canonical_by_content
            and canonical_by_content[cid] != canonical
        ):
            raise ValueError(
                f"동일 content_id의 canonical ID 충돌: "
                f"{cid}"
            )

        mapping[key] = canonical
        canonical_by_content[cid] = canonical

    return canonical_by_content


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--candidates",
        required=True,
    )

    parser.add_argument(
        "--keywords",
        required=True,
    )

    parser.add_argument(
        "--metadata",
        required=True,
    )

    parser.add_argument(
        "--canonical-map",
    )

    parser.add_argument(
        "--output-dir",
        default="staging/entity/07_1",
    )

    parser.add_argument(
        "--max-contexts",
        type=int,
        default=20,
    )

    parser.add_argument(
        "--max-other-keywords",
        type=int,
        default=20,
    )

    parser.add_argument(
        "--seed",
        type=int,
        default=SEED,
    )

    args = parser.parse_args()

    if args.max_contexts < 1:
        parser.error(
            "--max-contexts는 1 이상이어야 합니다."
        )

    if args.max_other_keywords < 0:
        parser.error(
            "--max-other-keywords는 0 이상이어야 합니다."
        )

    candidate_path = Path(
        args.candidates
    )

    keyword_path = Path(
        args.keywords
    )

    metadata_path = Path(
        args.metadata
    )

    map_path = (
        Path(args.canonical_map)
        if args.canonical_map
        else None
    )

    out = Path(
        args.output_dir
    )

    # --------------------------------------------------
    # 1. 입력 파일 읽기
    # --------------------------------------------------

    candidates = read_csv(
        candidate_path,
        {"term", "qid"},
    )

    keywords = read_csv(
        keyword_path,
        {
            "keyword_id",
            "content_id",
            "source_name",
            "keyword_name",
            "keyword_normalized",
        },
    )

    metadata = read_csv(
        metadata_path,
        {
            "content_id",
            "content_type",
            "title",
            "release_year",
            "overview",
        },
    )

    canonical_map = load_canonical_map(
        map_path
    )

    # --------------------------------------------------
    # 2. 조사 대상 키워드 추출
    # --------------------------------------------------

    candidate_counts = Counter(
        clean(row["term"])
        for row in candidates
        if clean(row["term"])
    )

    target_terms = set(
        candidate_counts
    )

    # --------------------------------------------------
    # 3. 메타데이터 구성
    # --------------------------------------------------

    metadata_by_id = {}

    for row in metadata:
        cid = clean(
            row["content_id"]
        )

        if not cid:
            continue

        if cid in metadata_by_id:
            raise ValueError(
                f"중복 메타데이터 content_id: {cid}"
            )

        metadata_by_id[cid] = row

    # --------------------------------------------------
    # 4. 키워드 데이터 구성
    # --------------------------------------------------

    # 같은 content_id의 모든 출처 키워드 통합
    keywords_by_content_id = defaultdict(set)

    # 대상 키워드와 연결된 원본 행
    target_links = defaultdict(list)

    # 콘텐츠별 키워드 출처
    sources_by_id = defaultdict(set)

    # 동일 원본 행 중복 방지
    seen_links = set()

    for row in keywords:
        cid = clean(
            row["content_id"]
        )

        source = clean(
            row["source_name"]
        )

        term = clean(
            row["keyword_normalized"]
        )

        kid = clean(
            row["keyword_id"]
        )

        if not cid or not source or not term:
            continue

        # 중요:
        # source_name과 상관없이 content_id로 묶음
        keywords_by_content_id[cid].add(
            term
        )

        sources_by_id[cid].add(
            source
        )

        if term not in target_terms:
            continue

        link_key = (
            term,
            source,
            cid,
            kid,
        )

        if link_key in seen_links:
            continue

        seen_links.add(
            link_key
        )

        target_links[term].append(
            row
        )

    # --------------------------------------------------
    # 5. 전체 문맥 생성
    # --------------------------------------------------

    all_contexts = []
    sampled_contexts = []
    summaries = []

    distribution = Counter()
    status_counts = Counter()
    sampling_counts = Counter()

    for term in sorted(target_terms):
        links = target_links.get(
            term,
            [],
        )

        grouped = defaultdict(list)

        for link in links:
            cid = clean(
                link["content_id"]
            )

            # 정식 매핑이 없는 경우:
            # content_id가 전역 고유하므로
            # 출처를 붙이지 않고 하나로 통합
            canonical = canonical_map.get(
                cid,
                f"CONTENT:{cid}",
            )

            grouped[canonical].append(
                link
            )

        term_rows = []

        for canonical, content_links in grouped.items():

            # ------------------------------------------
            # 5-1. 대표 콘텐츠 행
            # ------------------------------------------

            representative = sorted(
                content_links,
                key=lambda x: (
                    clean(x["content_id"]),
                    clean(x["source_name"]),
                ),
            )[0]

            cid = clean(
                representative["content_id"]
            )

            meta = metadata_by_id.get(
                cid,
                {},
            )

            # ------------------------------------------
            # 5-2. 원본 출처 보존
            # ------------------------------------------

            source_names = sorted({
                clean(x["source_name"])
                for x in content_links
                if clean(x["source_name"])
            })

            keyword_ids = sorted({
                clean(x["keyword_id"])
                for x in content_links
                if clean(x["keyword_id"])
            })

            keyword_names = sorted({
                clean(x["keyword_name"])
                for x in content_links
                if clean(x["keyword_name"])
            })

            # ------------------------------------------
            # 5-3. 동일 콘텐츠의 동반 키워드 통합
            # ------------------------------------------

            all_other = set()

            # 같은 canonical 작품에 포함된
            # 모든 content_id의 키워드 수집
            for link in content_links:
                linked_cid = clean(
                    link["content_id"]
                )

                all_other.update(
                    keywords_by_content_id[linked_cid]
                )

            # 대상 키워드 자체는 제외
            all_other.discard(
                term
            )

            other_sorted = sorted(
                all_other
            )

            # ------------------------------------------
            # 5-4. 메타데이터
            # ------------------------------------------

            title = clean(
                meta.get("title")
            )

            overview = clean(
                meta.get("overview")
            )

            content_type = clean(
                meta.get("content_type")
            )

            release_year = clean(
                meta.get("release_year")
            )

            # ------------------------------------------
            # 5-5. 직접 언급 추출
            # ------------------------------------------

            mentions, snippets, method = mention_info(
                term,
                title,
                overview,
            )

            # ------------------------------------------
            # 5-6. 문맥 행 생성
            # ------------------------------------------

            term_rows.append({
                "term": term,
                "keyword_id": "|".join(
                    keyword_ids
                ),
                "content_id": cid,
                "canonical_content_id": canonical,
                "content_type": content_type,
                "title": title,
                "release_year": release_year,
                "decade": decade_of(
                    release_year
                ),
                "overview": overview,
                "source_name": "|".join(
                    source_names
                ),
                "keyword_name": "|".join(
                    keyword_names
                ),
                "other_keywords": json.dumps(
                    other_sorted[
                        :args.max_other_keywords
                    ],
                    ensure_ascii=False,
                ),
                "other_keyword_count": len(
                    all_other
                ),
                "keyword_mention_count": mentions,
                "mention_snippets": json.dumps(
                    snippets,
                    ensure_ascii=False,
                ),
                "mention_method": method,
                "context_source": (
                    "KEYWORDS_AND_METADATA"
                    if meta
                    else "KEYWORDS_ONLY"
                ),
                "sampling_method": "",
                "sampling_seed": args.seed,
                "content_df": len(
                    grouped
                ),
                "sample_status": (
                    "LOW_SAMPLE"
                    if len(grouped) < 3
                    else "SUFFICIENT_COUNT"
                ),
            })

        # ----------------------------------------------
        # 6. 층화 추출
        # ----------------------------------------------

        term_rows.sort(
            key=lambda x: x[
                "canonical_content_id"
            ]
        )

        selected, method = stratified_sample(
            term_rows,
            args.max_contexts,
            args.seed,
            term,
        )

        for row in term_rows:
            row["sampling_method"] = method

        all_contexts.extend(
            term_rows
        )

        sampled_contexts.extend(
            selected
        )

        # ----------------------------------------------
        # 7. 키워드 단위 요약
        # ----------------------------------------------

        df = len(
            term_rows
        )

        overview_count = sum(
            bool(row["overview"])
            for row in selected
        )

        title_count = sum(
            bool(row["title"])
            for row in selected
        )

        if df == 0:
            bucket = "0"

        elif df == 1:
            bucket = "1"

        elif df == 2:
            bucket = "2"

        elif df < 10:
            bucket = "3-9"

        else:
            bucket = "10+"

        distribution[bucket] += 1

        sample_status = (
            "LOW_SAMPLE"
            if df < 3
            else "SUFFICIENT_COUNT"
        )

        if not selected:
            context_status = "NO_CONTEXT"

        elif overview_count:
            context_status = "TEXT_CONTEXT_AVAILABLE"

        elif title_count:
            context_status = "TITLE_AND_KEYWORDS"

        else:
            context_status = "KEYWORDS_ONLY"

        summaries.append({
            "term": term,
            "candidate_count": candidate_counts[term],

            # 중복 제거 전의 원본 연결 수
            "raw_content_count": len({
                (
                    clean(x["source_name"]),
                    clean(x["content_id"]),
                )
                for x in links
            }),

            # 중복 제거 후 독립 콘텐츠 수
            "content_df": df,

            "selected_content_count": len(
                selected
            ),

            "with_overview_count": overview_count,
            "with_title_count": title_count,

            "selected_overview_ratio": (
                round(
                    overview_count / len(selected),
                    4,
                )
                if selected
                else 0
            ),

            "min_overview_available": int(
                bool(selected)
                and all(
                    bool(x["overview"])
                    for x in selected
                )
            ),

            "total_keyword_mentions": sum(
                x["keyword_mention_count"]
                for x in selected
            ),

            "sample_status": sample_status,
            "context_status": context_status,
            "sampling_method": method,
            "sampling_seed": args.seed,
        })

        status_counts[
            sample_status
        ] += 1

        sampling_counts[
            method
        ] += 1

    # --------------------------------------------------
    # 8. 결과 CSV 저장
    # --------------------------------------------------

    write_csv(
        out / "07_1_all_contexts.csv",
        all_contexts,
        CONTEXT_FIELDS,
    )

    write_csv(
        out / "07_1_keyword_contexts.csv",
        sampled_contexts,
        CONTEXT_FIELDS,
    )

    write_csv(
        out / "07_1_term_summary.csv",
        summaries,
        SUMMARY_FIELDS,
    )

    # --------------------------------------------------
    # 9. 출처 및 중복 현황
    # --------------------------------------------------

    multi_source_ids = {
        cid: sorted(sources)
        for cid, sources in sources_by_id.items()
        if len(sources) > 1
    }

    total_raw_links = sum(
        x["raw_content_count"]
        for x in summaries
    )

    total_unique_contexts = sum(
        x["content_df"]
        for x in summaries
    )

    # --------------------------------------------------
    # 10. 리포트 생성
    # --------------------------------------------------

    report = {
        "pipeline_step": "07_1",
        "version": VERSION,

        "inputs": {
            "candidates": file_info(
                candidate_path
            ),
            "keywords": file_info(
                keyword_path
            ),
            "metadata": file_info(
                metadata_path
            ),
            "canonical_map": (
                file_info(map_path)
                if map_path
                else None
            ),
        },

        "content_identity_policy": (
            "CANONICAL_MAP"
            if canonical_map
            else "GLOBAL_CONTENT_ID"
        ),

        "input_candidates": len(
            candidates
        ),

        "target_terms": len(
            target_terms
        ),

        "input_keyword_rows": len(
            keywords
        ),

        "all_context_rows": len(
            all_contexts
        ),

        "sampled_context_rows": len(
            sampled_contexts
        ),

        "terms_with_context": sum(
            x["content_df"] > 0
            for x in summaries
        ),

        "terms_with_overview": sum(
            x["with_overview_count"] > 0
            for x in summaries
        ),

        "sampled_overview_ratio": (
            round(
                sum(
                    x["with_overview_count"]
                    for x in summaries
                ) / len(sampled_contexts),
                4,
            )
            if sampled_contexts
            else 0
        ),

        "min_selected_overview_ratio": min(
            (
                x["selected_overview_ratio"]
                for x in summaries
            ),
            default=0,
        ),

        "content_df_distribution": {
            key: distribution[key]
            for key in (
                "0",
                "1",
                "2",
                "3-9",
                "10+",
            )
        },

        "sample_status_counts": dict(
            status_counts
        ),

        "sampling_method_counts": dict(
            sampling_counts
        ),

        "sampling_seed": args.seed,

        "max_contexts": args.max_contexts,

        "max_other_keywords": (
            args.max_other_keywords
        ),

        "canonical_mapping_provided": bool(
            map_path
        ),

        # ID 충돌이 아니라 동일 콘텐츠에
        # 여러 키워드 출처가 연결된 개수
        "multi_keyword_source_content_count": len(
            multi_source_ids
        ),

        "multi_keyword_source_content_examples": dict(
            list(
                sorted(multi_source_ids.items())
            )[:20]
        ),

        "raw_source_content_links": (
            total_raw_links
        ),

        "unique_term_content_contexts": (
            total_unique_contexts
        ),

        "merged_duplicate_source_links": (
            total_raw_links
            - total_unique_contexts
        ),

        # 현재 단계에서는 이전 리포트와
        # 해시 연결을 검증하지 않음
        "hash_chain_verified": False,
        "hash_chain_status": "NOT_CHECKED",

        "llm_calls": 0,
        "auto_approved_qids": 0,
    }

    out.mkdir(
        parents=True,
        exist_ok=True,
    )

    report_path = (
        out / "07_1_report.json"
    )

    with report_path.open(
        "w",
        encoding="utf-8",
    ) as f:
        json.dump(
            report,
            f,
            ensure_ascii=False,
            indent=2,
        )

    # --------------------------------------------------
    # 11. 실행 결과 출력
    # --------------------------------------------------

    print("\n=== 07-1 v3.1 문맥 수집 ===")

    print(
        "QID 후보:",
        len(candidates),
    )

    print(
        "키워드:",
        len(target_terms),
    )

    print(
        "전체 문맥:",
        len(all_contexts),
    )

    print(
        "검증용 문맥:",
        len(sampled_contexts),
    )

    print(
        "DF 분포:",
        dict(distribution),
    )

    print(
        "샘플 상태:",
        dict(status_counts),
    )

    print(
        "줄거리 확보율:",
        report["sampled_overview_ratio"],
    )

    print(
        "여러 출처가 연결된 콘텐츠:",
        len(multi_source_ids),
    )

    print(
        "통합된 중복 출처 연결:",
        report["merged_duplicate_source_links"],
    )

    print(
        "해시 체인:",
        report["hash_chain_status"],
    )

    print(
        "저장:",
        out.resolve(),
    )


if __name__ == "__main__":
    main()
