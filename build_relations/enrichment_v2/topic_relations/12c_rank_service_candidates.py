
import os
import json
import math
import uuid
import hashlib
import argparse
import statistics

from pathlib import Path
from datetime import datetime, timezone
from collections import Counter, defaultdict


ROOT = Path(__file__).resolve().parents[3]

SNAPSHOT_ROOT = (
    ROOT
    / "data/enrichment/enrichment_v2/embeddings/topics"
)

RULE_VERSION = "service-topic-ranking-v1"
RISK_DIRECTORY = "risk_screening_v3"

MIN_SCORE = -3.0
TOP_K = 5
WORK_PREVIEW_K = 10

ALLOWED_DECISION = "NO_RULE_TRIGGER"

KNOWN_DECISIONS = {
    "NO_RULE_TRIGGER",
    "SAME_CREATOR_ONLY",
    "REVIEW_FLAG_ONLY",
    "HOLD",
}


# =========================================================
# 1. 공통 함수
# =========================================================

def utc_now():
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path):

    h = hashlib.sha256()

    with path.open("rb") as f:

        for chunk in iter(
            lambda: f.read(1024 * 1024),
            b"",
        ):
            h.update(chunk)

    return h.hexdigest()


def read_json(path):

    return json.loads(
        path.read_text(encoding="utf-8")
    )


def read_jsonl(path):

    with path.open(encoding="utf-8") as f:

        for line_no, line in enumerate(f, 1):

            if not line.strip():
                continue

            try:
                yield json.loads(line)

            except json.JSONDecodeError as exc:

                raise ValueError(
                    f"{path.name}:{line_no} JSON 오류"
                ) from exc


def write_json(path, value):

    with path.open("w", encoding="utf-8") as f:

        json.dump(
            value,
            f,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )

        f.flush()
        os.fsync(f.fileno())


def write_jsonl(path, rows):

    with path.open("w", encoding="utf-8") as f:

        for row in rows:

            f.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    allow_nan=False,
                ) + "\n"
            )

        f.flush()
        os.fsync(f.fileno())


def pair_key(row):

    a = int(row["topic_a"])
    b = int(row["topic_b"])

    if a >= b:
        raise ValueError(
            f"잘못된 토픽 쌍 순서: {a}, {b}"
        )

    return a, b


def work_key(a, b):

    return min(a, b), max(a, b)


def load_index(path):

    result = {}

    for row in read_jsonl(path):

        key = pair_key(row)

        if key in result:

            raise ValueError(
                f"{path.name}: 중복 후보 {key}"
            )

        result[key] = row

    return result


# =========================================================
# 2. 입력 파일 결합 및 무결성 검증
# =========================================================

def load_inputs(base):

    paths = {
        "candidates": (
            base / "candidates.jsonl"
        ),

        "scores": (
            base
            / "cross_encoder_v1"
            / "scored_candidates.jsonl"
        ),

        "score_summary": (
            base
            / "cross_encoder_v1"
            / "summary.json"
        ),

        "risks": (
            base
            / RISK_DIRECTORY
            / "topic_pair_risks.jsonl"
        ),
    }

    for path in paths.values():

        if not path.is_file():
            raise FileNotFoundError(path)

    hashes = {
        name: sha256_file(path)
        for name, path in paths.items()
    }

    score_summary = read_json(
        paths["score_summary"]
    )

    if (
        score_summary["output_sha256"]
        != hashes["scores"]
    ):
        raise RuntimeError(
            "Cross-Encoder 결과 해시 불일치"
        )

    print("후보 파일 로드 중...")
    candidates = load_index(paths["candidates"])

    print("점수 파일 로드 중...")
    scores = load_index(paths["scores"])

    print("위험 검사 파일 로드 중...")
    risks = load_index(paths["risks"])

    if candidates.keys() != scores.keys():

        raise RuntimeError(
            "후보와 점수의 토픽 쌍 불일치"
        )

    if candidates.keys() != risks.keys():

        raise RuntimeError(
            "후보와 위험 검사의 토픽 쌍 불일치"
        )

    if len(scores) != score_summary["scored_count"]:

        raise RuntimeError(
            "점수 계산 건수 불일치"
        )

    for name, path in paths.items():

        if sha256_file(path) != hashes[name]:

            raise RuntimeError(
                f"입력 파일 변경 감지: {path}"
            )

    return candidates, scores, risks, hashes


# =========================================================
# 3. 작품 및 토픽 정보
# =========================================================

def register_metadata(
    candidate,
    contents,
    topics,
):

    for side in ("a", "b"):

        content_id = int(
            candidate[f"content_{side}"]
        )

        topic_id = int(
            candidate[f"topic_{side}"]
        )

        content = {
            "content_id": content_id,

            "title": candidate[
                f"title_{side}"
            ],

            "content_type": candidate[
                f"content_type_{side}"
            ],

            "release_year": candidate[
                f"release_year_{side}"
            ],
        }

        topic = {
            "topic_id": topic_id,
            "content_id": content_id,

            "topic_name": candidate[
                f"topic_name_{side}"
            ],

            "context": candidate[
                f"context_{side}"
            ],
        }

        if (
            content_id in contents
            and contents[content_id] != content
        ):
            raise RuntimeError(
                f"작품 정보 불일치: {content_id}"
            )

        if (
            topic_id in topics
            and topics[topic_id] != topic
        ):
            raise RuntimeError(
                f"토픽 정보 불일치: {topic_id}"
            )

        contents[content_id] = content
        topics[topic_id] = topic


# =========================================================
# 4. 위험 필터 + Cross-Encoder 점수 필터
# =========================================================

def filter_candidates(
    candidates,
    scores,
    risks,
):

    stats = Counter()
    excluded_risks = Counter()

    eligible = []

    contents = {}
    topics = {}

    work_decisions = {}

    for key, candidate in candidates.items():

        score = scores[key]
        risk = risks[key]

        stats["input_pairs"] += 1

        register_metadata(
            candidate,
            contents,
            topics,
        )

        # 세 파일이 동일한 작품을 참조하는지 확인

        for field in (
            "content_a",
            "content_b",
        ):

            if (
                int(candidate[field])
                != int(score[field])
                or int(candidate[field])
                != int(risk[field])
            ):
                raise RuntimeError(
                    f"작품 ID 불일치: {key}"
                )

        content_a = int(candidate["content_a"])
        content_b = int(candidate["content_b"])

        if content_a == content_b:

            raise RuntimeError(
                f"동일 작품 연결 발견: {key}"
            )

        # 점수 유효성 확인

        ab = float(score["cross_encoder_ab"])
        ba = float(score["cross_encoder_ba"])

        ce = float(
            score["cross_encoder_score"]
        )

        if not all(
            math.isfinite(x)
            for x in (ab, ba, ce)
        ):
            raise ValueError(
                f"유효하지 않은 점수: {key}"
            )

        if not math.isclose(
            ce,
            (ab + ba) / 2,
            abs_tol=1e-6,
        ):
            raise RuntimeError(
                f"양방향 평균 점수 불일치: {key}"
            )

        # 작품 쌍 위험 검사 결과

        decision = risk["work_pair_decision"]

        if decision not in KNOWN_DECISIONS:

            raise ValueError(
                f"알 수 없는 위험 판정: {decision}"
            )

        wk = work_key(content_a, content_b)

        if (
            wk in work_decisions
            and work_decisions[wk] != decision
        ):
            raise RuntimeError(
                f"동일 작품 쌍 위험 판정 불일치: {wk}"
            )

        work_decisions[wk] = decision

        # S1 등급과 실제 점수 조건의 일관성 확인

        is_s1 = ce > MIN_SCORE

        if is_s1 != (
            score["score_band"] == "S1"
        ):
            raise RuntimeError(
                f"S1 등급 불일치: {key}"
            )

        if is_s1:

            stats["s1_pairs"] += 1

        if decision == ALLOWED_DECISION:

            stats["risk_pass_pairs"] += 1

        if not is_s1:

            stats["excluded_low_score"] += 1

            continue

        if decision != ALLOWED_DECISION:

            stats["excluded_s1_risk"] += 1
            excluded_risks[decision] += 1

            continue

        # 위험 조건과 점수 조건 모두 통과

        row = {
            **candidate,
            **score,

            "work_pair_decision": decision,

            "work_pair_hold_reasons": risk.get(
                "work_pair_hold_reasons", []
            ),

            "work_pair_review_flags": risk.get(
                "work_pair_review_flags", []
            ),

            "risk_screening_status": "SCREENED",

            "semantic_exploration_eligible": True,

            "ranking_rule_version": RULE_VERSION,
        }

        eligible.append(row)

        stats["eligible_pairs"] += 1

        if score["high_direction_difference"]:

            stats[
                "eligible_high_direction_difference"
            ] += 1

    return (
        eligible,
        contents,
        topics,
        stats,
        excluded_risks,
    )


# =========================================================
# 5. 방향별 탐색 후보 생성
# =========================================================

def make_directed_edge(
    row,
    source_side,
    snapshot_id,
):

    target_side = (
        "b" if source_side == "a" else "a"
    )

    source_topic = int(
        row[f"topic_{source_side}"]
    )

    target_topic = int(
        row[f"topic_{target_side}"]
    )

    source_content = int(
        row[f"content_{source_side}"]
    )

    target_content = int(
        row[f"content_{target_side}"]
    )

    if source_side == "a":

        forward_score = row["cross_encoder_ab"]
        reverse_score = row["cross_encoder_ba"]

    else:

        forward_score = row["cross_encoder_ba"]
        reverse_score = row["cross_encoder_ab"]

    return {
        "edge_id": (
            f"{snapshot_id}:"
            f"{source_topic}:{target_topic}"
        ),

        "snapshot_id": snapshot_id,

        "relation_type": "SIMILAR_TOPIC_CANDIDATE",

        "source_topic_id": source_topic,
        "target_topic_id": target_topic,

        "source_content_id": source_content,
        "target_content_id": target_content,

        "source_title": row[
            f"title_{source_side}"
        ],

        "target_title": row[
            f"title_{target_side}"
        ],

        "source_topic_name": row[
            f"topic_name_{source_side}"
        ],

        "target_topic_name": row[
            f"topic_name_{target_side}"
        ],

        "source_context": row[
            f"context_{source_side}"
        ],

        "target_context": row[
            f"context_{target_side}"
        ],

        "score": row["cross_encoder_score"],

        "forward_score": forward_score,
        "reverse_score": reverse_score,

        "directional_difference": row[
            "directional_difference"
        ],

        "high_direction_difference": row[
            "high_direction_difference"
        ],

        "name_similarity": row[
            "name_similarity"
        ],

        "name_context_similarity": row[
            "name_context_similarity"
        ],

        "shared_anchors": row.get(
            "shared_anchors", []
        ),

        "shared_anchor_count": row[
            "shared_anchor_count"
        ],

        "shared_b03_concepts": row.get(
            "shared_b03_concepts", []
        ),

        "shared_b03_concept_count": row[
            "shared_b03_concept_count"
        ],

        "b03_coverage": row["b03_coverage"],

        "discovery_methods": row.get(
            "discovery_methods", []
        ),

        "work_pair_decision": row[
            "work_pair_decision"
        ],

        "score_band": row["score_band"],

        "ranking_rule_version": RULE_VERSION,

        "semantic_exploration_eligible": True,

        "selected_for_service": True,

        # 서비스 후보 선정과 사실 검증은 구분
        "relation_accepted": False,
        "service_activated": False,

        "status": "RANKED_CANDIDATE",
    }


def edge_sort_key(row):

    return (
        -row["score"],
        row["target_content_id"],
        row["target_topic_id"],
    )


# =========================================================
# 6. 출발 토픽별 Top 5 선정
# =========================================================

def rank_topics(eligible, snapshot_id):

    grouped = defaultdict(list)

    for row in eligible:

        for side in ("a", "b"):

            edge = make_directed_edge(
                row,
                side,
                snapshot_id,
            )

            grouped[
                edge["source_topic_id"]
            ].append(edge)

    selected = []

    stats = Counter()

    stats["directed_eligible_edges"] = (
        2 * len(eligible)
    )

    for source_topic_id in sorted(grouped):

        candidates = sorted(
            grouped[source_topic_id],
            key=edge_sort_key,
        )

        # 동일 출발 토픽에서
        # 동일 대상 작품으로 연결되는 후보 중
        # 가장 높은 점수의 토픽 관계 하나 선택

        best_by_target_work = {}

        for edge in candidates:

            target_content = edge[
                "target_content_id"
            ]

            if target_content in best_by_target_work:

                stats[
                    "removed_same_target_work"
                ] += 1

                continue

            best_by_target_work[
                target_content
            ] = edge

        unique_candidates = list(
            best_by_target_work.values()
        )

        top = unique_candidates[:TOP_K]

        stats["removed_by_top_k"] += (
            len(unique_candidates) - len(top)
        )

        for rank, edge in enumerate(top, 1):

            edge["source_topic_rank"] = rank

            selected.append(edge)

    stats["selected_directed_edges"] = len(
        selected
    )

    return selected, stats


# =========================================================
# 7. 토픽별 탐색 목록
# =========================================================

def build_topic_groups(
    selected,
    topics,
):

    grouped = defaultdict(list)

    for edge in selected:

        grouped[
            edge["source_topic_id"]
        ].append(edge)

    result = []

    # 연결 후보가 없는 토픽도 보존

    for topic_id, topic in sorted(
        topics.items()
    ):

        edges = sorted(
            grouped.get(topic_id, []),
            key=lambda x: x["source_topic_rank"],
        )

        result.append({
            **topic,

            "connection_count": len(edges),

            "connections": [
                {
                    "edge_id": edge["edge_id"],

                    "rank": edge[
                        "source_topic_rank"
                    ],

                    "target_content_id": edge[
                        "target_content_id"
                    ],

                    "target_title": edge[
                        "target_title"
                    ],

                    "target_topic_id": edge[
                        "target_topic_id"
                    ],

                    "target_topic_name": edge[
                        "target_topic_name"
                    ],

                    "score": edge["score"],
                }
                for edge in edges
            ],
        })

    return result


# =========================================================
# 8. 작품 단위 UI 미리보기
# =========================================================

def build_work_previews(
    selected,
    contents,
):

    grouped = defaultdict(
        lambda: defaultdict(list)
    )

    for edge in selected:

        grouped[
            edge["source_content_id"]
        ][
            edge["target_content_id"]
        ].append(edge)

    result = []

    for content_id, content in sorted(
        contents.items()
    ):

        target_groups = grouped.get(
            content_id, {}
        )

        previews = []

        for target_id, paths in target_groups.items():

            paths = sorted(
                paths,
                key=lambda x: (
                    -x["score"],
                    x["source_topic_id"],
                    x["target_topic_id"],
                ),
            )

            best = paths[0]

            previews.append({
                "target_content_id": target_id,

                "target_title": best[
                    "target_title"
                ],

                "best_score": best["score"],

                "path_count": len(paths),

                "best_source_topic": best[
                    "source_topic_name"
                ],

                "best_target_topic": best[
                    "target_topic_name"
                ],

                # 다른 토픽 경로도 모두 보존
                "paths": [
                    {
                        "edge_id": edge["edge_id"],

                        "source_topic_id": edge[
                            "source_topic_id"
                        ],

                        "target_topic_id": edge[
                            "target_topic_id"
                        ],

                        "source_topic_name": edge[
                            "source_topic_name"
                        ],

                        "target_topic_name": edge[
                            "target_topic_name"
                        ],

                        "score": edge["score"],
                    }
                    for edge in paths
                ],
            })

        # 최고 점수 우선
        # 동점일 때 연결 토픽 수 우선

        previews.sort(
            key=lambda x: (
                -x["best_score"],
                -x["path_count"],
                x["target_content_id"],
            )
        )

        total = len(previews)

        top = previews[:WORK_PREVIEW_K]

        for rank, preview in enumerate(top, 1):

            preview["rank"] = rank

        result.append({
            **content,

            "total_connected_works": total,

            "preview_count": len(top),

            "preview_only": True,

            "connections": top,
        })

    return result


# =========================================================
# 9. 결과 정합성 검증
# =========================================================

def validate_selection(selected):

    edges = set()
    per_topic = defaultdict(list)

    for row in selected:

        edge_key = (
            row["source_topic_id"],
            row["target_topic_id"],
        )

        if edge_key in edges:

            raise RuntimeError(
                f"중복 방향 관계: {edge_key}"
            )

        edges.add(edge_key)

        if row["score"] <= MIN_SCORE:

            raise RuntimeError(
                "점수 기준 미달 관계 존재"
            )

        if (
            row["work_pair_decision"]
            != ALLOWED_DECISION
        ):

            raise RuntimeError(
                "위험 필터 미통과 관계 존재"
            )

        if (
            row["source_content_id"]
            == row["target_content_id"]
        ):

            raise RuntimeError(
                "동일 작품 연결 존재"
            )

        per_topic[
            row["source_topic_id"]
        ].append(row)

    for topic_id, rows in per_topic.items():

        if len(rows) > TOP_K:

            raise RuntimeError(
                f"Top K 초과: {topic_id}"
            )

        targets = {
            row["target_content_id"]
            for row in rows
        }

        if len(targets) != len(rows):

            raise RuntimeError(
                f"대상 작품 중복: {topic_id}"
            )

        ranks = sorted(
            row["source_topic_rank"]
            for row in rows
        )

        if ranks != list(
            range(1, len(rows) + 1)
        ):

            raise RuntimeError(
                f"순위 불연속: {topic_id}"
            )


# =========================================================
# 10. 통계 생성
# =========================================================

def build_summary(
    selected,
    topic_groups,
    work_previews,
    filter_stats,
    rank_stats,
    excluded_risks,
):

    topic_pairs = {
        work_key(
            row["source_topic_id"],
            row["target_topic_id"],
        )
        for row in selected
    }

    work_pairs = {
        work_key(
            row["source_content_id"],
            row["target_content_id"],
        )
        for row in selected
    }

    directed_work_pairs = {
        (
            row["source_content_id"],
            row["target_content_id"],
        )
        for row in selected
    }

    connected_topics = {
        row["source_topic_id"]
        for row in selected
    }

    connected_works = {
        row["source_content_id"]
        for row in selected
    }

    incoming_works = Counter()

    for _, target in directed_work_pairs:

        incoming_works[target] += 1

    work_degrees = [
        row["total_connected_works"]
        for row in work_previews
    ]

    topic_degrees = [
        row["connection_count"]
        for row in topic_groups
    ]

    return {
        "created_at": utc_now(),

        "purpose": "SERVICE_TOPIC_RANKING",

        "rule_version": RULE_VERSION,

        "min_score_exclusive": MIN_SCORE,

        "topic_top_k": TOP_K,

        "work_preview_top_k": WORK_PREVIEW_K,

        "allowed_risk_decision": ALLOWED_DECISION,

        "filter_counts": dict(filter_stats),

        "excluded_s1_risks": dict(
            excluded_risks
        ),

        "ranking_counts": dict(rank_stats),

        "total_topics": len(topic_groups),

        "total_contents": len(work_previews),

        "selected_directed_topic_edges": len(
            selected
        ),

        "selected_unique_topic_pairs": len(
            topic_pairs
        ),

        "selected_unique_work_pairs": len(
            work_pairs
        ),

        "selected_directed_work_pairs": len(
            directed_work_pairs
        ),

        "connected_topics": len(
            connected_topics
        ),

        "connected_contents": len(
            connected_works
        ),

        "unconnected_topics": (
            len(topic_groups) - len(connected_topics)
        ),

        "unconnected_contents": (
            len(work_previews) - len(connected_works)
        ),

        "topic_coverage": (
            len(connected_topics)
            / max(len(topic_groups), 1)
        ),

        "content_coverage": (
            len(connected_works)
            / max(len(work_previews), 1)
        ),

        "topic_degree_distribution": dict(
            sorted(Counter(topic_degrees).items())
        ),

        "topic_degree_median": (
            statistics.median(topic_degrees)
            if topic_degrees else 0
        ),

        "work_degree_median": (
            statistics.median(work_degrees)
            if work_degrees else 0
        ),

        "work_degree_max": max(
            work_degrees, default=0
        ),

        "selected_high_direction_difference": sum(
            row["high_direction_difference"]
            for row in selected
        ),

        "top_incoming_works": [
            {
                "content_id": content_id,
                "incoming_work_count": count,
            }
            for content_id, count
            in incoming_works.most_common(20)
        ],

        "cross_encoder_completed": True,
        "risk_screening_completed": True,
        "ranking_completed": True,

        "quality_evaluation_completed": False,

        "service_activated": False,

        "db_changed": False,
        "llm_api_called": False,
        "model_inference_called": False,
    }


# =========================================================
# 11. 샘플 출력
# =========================================================

def print_samples(work_previews):

    titles = {
        "기생충",
        "미생",
        "명량",
        "암살",
        "D.P.",
        "서울의 봄",
        "살인의 추억",
        "변호인",
        "1987",
    }

    print("\n=== 주요 작품 탐색 경로 예시 ===")

    for row in work_previews:

        if row["title"] not in titles:
            continue

        print(
            f"\n[{row['title']}] "
            f"연결 작품 {row['total_connected_works']}개"
        )

        for item in row["connections"][:5]:

            print(
                f"  {item['rank']}. "
                f"{item['target_title']} | "
                f"{item['best_score']:.4f}"
            )

            print(
                f"     {item['best_source_topic']}"
                f" ↔ {item['best_target_topic']}"
            )

            print(
                f"     토픽 경로: "
                f"{item['path_count']}개"
            )


# =========================================================
# 12. MAIN
# =========================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--snapshot-id",
        required=True,
    )

    args = parser.parse_args()

    base = (
        SNAPSHOT_ROOT
        / args.snapshot_id
        / "service_topic_candidates_v3"
    )

    output_root = (
        base / "service_ranking_v1"
    )

    run_id = (
        datetime.now(timezone.utc)
        .strftime("%Y%m%dT%H%M%SZ")
        + "_"
        + uuid.uuid4().hex[:8]
    )

    output_root.mkdir(
        parents=True,
        exist_ok=True,
    )

    final_dir = output_root / run_id

    temp_dir = output_root / (
        "." + run_id + ".tmp"
    )

    temp_dir.mkdir(exist_ok=False)

    print("=== 서비스 토픽 순위 생성 ===")

    (
        candidates,
        scores,
        risks,
        input_hashes,
    ) = load_inputs(base)

    print(
        f"\n입력 후보: {len(candidates):,}쌍"
    )

    (
        eligible,
        contents,
        topics,
        filter_stats,
        excluded_risks,
    ) = filter_candidates(
        candidates,
        scores,
        risks,
    )

    print(
        f"위험·점수 조건 통과: {len(eligible):,}쌍"
    )

    selected, rank_stats = rank_topics(
        eligible,
        args.snapshot_id,
    )

    validate_selection(selected)

    topic_groups = build_topic_groups(
        selected,
        topics,
    )

    work_previews = build_work_previews(
        selected,
        contents,
    )

    summary = build_summary(
        selected,
        topic_groups,
        work_previews,
        filter_stats,
        rank_stats,
        excluded_risks,
    )

    summary["snapshot_id"] = args.snapshot_id
    summary["run_id"] = run_id

    # 결과 저장

    outputs = {
        "ranked_edges": (
            temp_dir / "ranked_topic_edges.jsonl"
        ),

        "topic_groups": (
            temp_dir / "topic_exploration_groups.jsonl"
        ),

        "work_previews": (
            temp_dir / "work_exploration_preview.jsonl"
        ),
    }

    write_jsonl(
        outputs["ranked_edges"],
        selected,
    )

    write_jsonl(
        outputs["topic_groups"],
        topic_groups,
    )

    write_jsonl(
        outputs["work_previews"],
        work_previews,
    )

    output_hashes = {
        name: sha256_file(path)
        for name, path in outputs.items()
    }

    summary["output_hashes"] = output_hashes

    write_json(
        temp_dir / "summary.json",
        summary,
    )

    manifest = {
        "run_id": run_id,

        "snapshot_id": args.snapshot_id,

        "rule_version": RULE_VERSION,

        "input_hashes": input_hashes,

        "output_hashes": output_hashes,

        "script_sha256": sha256_file(
            Path(__file__)
        ),

        "summary_sha256": sha256_file(
            temp_dir / "summary.json"
        ),

        "status": "SUCCESS",
    }

    write_json(
        temp_dir / "manifest.json",
        manifest,
    )

    # 모든 결과 저장이 완료된 뒤 공개
    os.replace(temp_dir, final_dir)

    print("\n=== 서비스 토픽 순위 생성 완료 ===")

    print(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
        )
    )

    print_samples(work_previews)

    print("\n저장:", final_dir)
    print("DB 변경 없음")
    print("LLM API 호출 없음")
    print("Cross-Encoder 재실행 없음")


if __name__ == "__main__":
    main()
