import hashlib
import json
from collections import defaultdict
from itertools import combinations
from pathlib import Path

import numpy as np
from transformers import AutoTokenizer


ROOT = Path(__file__).resolve().parents[3]

TOPIC_ROOT = (
    ROOT / "data/enrichment/enrichment_v2/embeddings/topics"
)

THRESHOLDS = [0.70, 0.75, 0.80, 0.85, 0.90]


# ==================================================
# 1. 최신 임베딩 스냅샷 로드
# ==================================================

def load_snapshot():
    snapshots = sorted(
        p for p in TOPIC_ROOT.iterdir()
        if p.is_dir()
        and (p / "metadata.json").exists()
        and (p / "topic_embeddings.npz").exists()
    )

    if not snapshots:
        raise RuntimeError("임베딩 스냅샷 없음")

    path = snapshots[-1]

    meta = json.loads(
        (path / "metadata.json").read_text()
    )

    vector_path = path / "topic_embeddings.npz"

    actual_hash = hashlib.sha256(
        vector_path.read_bytes()
    ).hexdigest()

    if actual_hash != meta["vector_sha256"]:
        raise ValueError("벡터 파일 해시 불일치")

    print("대상 스냅샷:", path.name)

    with np.load(
        vector_path, allow_pickle=False
    ) as data:
        arrays = {
            key: data[key]
            for key in data.files
        }

    return path, meta, arrays


# ==================================================
# 2. 토큰 길이 검사
# ==================================================

def check_token_lengths(meta, data):
    tokenizer = AutoTokenizer.from_pretrained(
        meta["model_id"],
        revision=meta["revision"],
        local_files_only=True,
    )

    max_length = meta["max_seq_length"]

    report = {}

    for key in ["names", "contexts", "anchors"]:
        texts = data[key].tolist()

        lengths = [
            len(tokenizer.encode(
                text,
                add_special_tokens=True,
                truncation=False,
            ))
            for text in texts
        ]

        lengths = np.array(lengths)

        exceeded = int(
            (lengths > max_length).sum()
        )

        result = {
            "count": len(lengths),
            "mean": round(float(lengths.mean()), 2),
            "max": int(lengths.max()),
            "exceeded": exceeded,
            "exceeded_pct": round(
                exceeded / len(lengths) * 100, 4
            ),
        }

        report[key] = result

        print(f"\n[{key.upper()}]")
        print(json.dumps(result, indent=2))

        if exceeded:
            indexes = np.flatnonzero(
                lengths > max_length
            )

            for i in indexes[:5]:
                print(
                    "잘림 후보:",
                    lengths[i],
                    "tokens |",
                    texts[i],
                )

    return report


# ==================================================
# 3. 동일 작품 내 토픽 비교
# ==================================================

def analyze_within_content(data):
    groups = defaultdict(list)

    for i, cid in enumerate(data["content_ids"]):
        groups[int(cid)].append(i)

    names = data["name_embeddings"].astype(
        np.float64
    )

    contexts = data["context_embeddings"].astype(
        np.float64
    )

    names /= np.linalg.norm(
        names, axis=1, keepdims=True
    )

    contexts /= np.linalg.norm(
        contexts, axis=1, keepdims=True
    )

    pairs = []

    for cid, indexes in groups.items():
        for i, j in combinations(indexes, 2):
            pairs.append({
                "content_id": cid,
                "topic_a_id": int(data["topic_ids"][i]),
                "topic_b_id": int(data["topic_ids"][j]),
                "topic_a": str(data["names"][i]),
                "topic_b": str(data["names"][j]),
                "name_similarity": float(
                    np.clip(names[i] @ names[j], -1, 1)
                ),
                "context_similarity": float(
                    np.clip(
                        contexts[i] @ contexts[j], -1, 1
                    )
                ),
            })

    print("\n=== 동일 작품 내부 비교 ===")
    print("작품 수:", len(groups))
    print("전체 비교 쌍:", len(pairs))
    print(
        "비교 가능한 작품:",
        sum(len(v) >= 2 for v in groups.values())
    )

    if not pairs:
        return {}, []

    report = {}

    for key in [
        "name_similarity",
        "context_similarity",
    ]:
        scores = np.array([
            p[key] for p in pairs
        ])

        result = {
            "pairs": len(scores),
            "mean": float(scores.mean()),
            "median": float(np.median(scores)),
            "p95": float(np.percentile(scores, 95)),
            "p99": float(np.percentile(scores, 99)),
            "max": float(scores.max()),
            "thresholds": {},
        }

        for threshold in THRESHOLDS:
            count = int(
                (scores >= threshold).sum()
            )

            result["thresholds"][str(threshold)] = {
                "count": count,
                "pct": round(
                    count / len(scores) * 100, 4
                ),
            }

        report[key] = result

        print(f"\n[{key}]")
        print(json.dumps(result, indent=2))

    print("\n=== 이름 유사도 상위 10쌍 ===")

    ranked = sorted(
        pairs,
        key=lambda p: p["name_similarity"],
        reverse=True,
    )

    for p in ranked[:10]:
        print(
            f"\n작품 ID: {p['content_id']}"
            f"\nA: {p['topic_a']}"
            f"\nB: {p['topic_b']}"
            f"\nName: {p['name_similarity']:.4f}"
            f" | Context: "
            f"{p['context_similarity']:.4f}"
        )

    return report, pairs


# ==================================================
# 4. 결과 저장
# ==================================================

def main():
    path, meta, data = load_snapshot()

    print("\n=== 토큰 길이 검사 ===")
    token_report = check_token_lengths(meta, data)

    similarity_report, pairs = (
        analyze_within_content(data)
    )

    report = {
        "snapshot": path.name,
        "vector_sha256": meta["vector_sha256"],
        "token_lengths": token_report,
        "within_content_similarity": similarity_report,
    }

    (path / "similarity_report.json").write_text(
        json.dumps(
            report, ensure_ascii=False, indent=2
        ),
        encoding="utf-8",
    )

    (path / "within_content_pairs.json").write_text(
        json.dumps(
            pairs, ensure_ascii=False, indent=2
        ),
        encoding="utf-8",
    )

    print("\n=== 검증 완료 ===")
    print("저장:", path)
    print("DB 변경 없음")
    print("LLM API 호출 없음")


if __name__ == "__main__":
    main()