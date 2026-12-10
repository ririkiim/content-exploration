import argparse
import hashlib
import importlib
import json
import random
import tempfile
import time

from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

import numpy as np
import torch
from sentence_transformers import SentenceTransformer

original = importlib.import_module(
    "build_relations.enrichment_v2.embedding.01_embed_topics"
)

ROOT = original.ROOT

BASE = original.OUTPUT_ROOT

CHANNELS = {
    "NAME": ("names", "name_embeddings"),
    "NAME_CONTEXT": ("contexts", "context_embeddings"),
    "ANCHOR": ("anchors", "anchor_embeddings"),
}

SAMPLE_SIZE = 50
MIN_COSINE = 0.9999


def sha256(path):
    h = hashlib.sha256()

    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024**2), b""):
            h.update(chunk)

    return h.hexdigest()


def write_json(path, obj):
    path.write_text(
        json.dumps(
            obj,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )


def validate_vectors(vectors, count):
    assert vectors.shape == (count, original.DIMENSION)
    assert vectors.dtype == np.float32
    assert np.isfinite(vectors).all()

    norms = np.linalg.norm(vectors, axis=1)

    assert np.allclose(
        norms, 1.0, atol=2e-5, rtol=0
    ), "벡터 정규화 오류"


def make_cache(texts, vectors):
    cache = {}

    for i, text in enumerate(texts):
        text = str(text)

        if text in cache:
            assert np.array_equal(
                vectors[cache[text]].view(np.uint32),
                vectors[i].view(np.uint32)
            ), "동일 텍스트의 기존 벡터 불일치"
        else:
            cache[text] = i

    return cache


def main():
    from build_relations.enrichment_v2.pipeline.snapshot import validate_snapshot
    from build_relations.enrichment_v2.pipeline.incremental.sync_extraction import connect_local

    parser = argparse.ArgumentParser()
    parser.add_argument("--parent", required=True)
    parser.add_argument("--snapshot", type=Path, required=True)
    args = parser.parse_args()

    PARENT = args.parent
    OLD = BASE / PARENT

    with connect_local() as conn:
        conn.execute(
            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
        )
        _, manifest = validate_snapshot(
            conn, args.snapshot, "embedding"
        )
        releases = conn.execute("""
            SELECT DISTINCT release_id
            FROM dictionary_quality_v1.active_mapping
        """).fetchall()

    assert len(releases) == 1
    dictionary_release = releases[0][0]
    assert manifest["selection"] == "FULL"

    SNAPSHOT = manifest["run_id"]
    SOURCE = args.snapshot / "topics.jsonl"
    OUT = BASE / SNAPSHOT

    assert OLD != OUT

    start = time.perf_counter()

    if OUT.exists():
        raise FileExistsError(OUT)

    print("=== 1. 입력 및 기존 파일 검증 ===")

    source_hash = sha256(SOURCE)

    frozen_topics = [
        json.loads(line)
        for line in SOURCE.read_text(
            encoding="utf-8"
        ).splitlines()
        if line.strip()
    ]

    canonical_topic_hash = hashlib.sha256(
        json.dumps(
            frozen_topics,
            ensure_ascii=False,
            sort_keys=True,
            default=str
        ).encode()
    ).hexdigest()

    assert source_hash == manifest["input_sha256"]
    assert len(frozen_topics) == manifest["topic_count"]
    del frozen_topics

    print("B03 데이터 해시:", canonical_topic_hash)
    print("JSONL 파일 해시:", source_hash)
    print("공통 스냅샷 PASS")

    meta = json.loads(
        (OLD / "metadata.json").read_text()
    )

    for filename, key in [
        ("topics.json", "input_sha256"),
        ("topic_embeddings.npz", "vector_sha256")
    ]:
        assert sha256(OLD / filename) == meta[key]
        print(filename, "PASS")

    expected = {
        "model_id": original.MODEL_ID,
        "revision": original.REVISION,
        "embedding_dimension": original.DIMENSION,
        "embedding_dtype": "float32",
        "normalize_embeddings": True,
        "max_seq_length": original.MAX_SEQ_LENGTH,
        "batch_size": original.BATCH_SIZE,
        "topic_name_field": "original_name",
        "anchor_name_field": "normalized_name",
        "device": "mps",
    }

    for key, value in expected.items():
        assert meta.get(key) == value, (
            key, meta.get(key), value
        )

    assert meta["context_format"] in {
        "name\\ncontext", "name\ncontext"
    }

    with SOURCE.open() as f:
        topics = [
            json.loads(line)
            for line in f
            if line.strip()
        ]

    topics.sort(key=lambda t: int(t["topic_id"]))

    assert len(topics) == manifest["topic_count"]

    topic_ids = np.array(
        [t["topic_id"] for t in topics],
        dtype=np.int64
    )

    content_ids = np.array(
        [t["content_id"] for t in topics],
        dtype=np.int64
    )

    release_ids = np.array(
        [t["release_id"] for t in topics],
        dtype=np.int64
    )

    assert len(set(topic_ids.tolist())) == len(topics)
    assert len(set(content_ids.tolist())) == manifest["content_count"]

    names, contexts, anchors, anchor_topic_ids = (
        original.build_inputs(topics)
    )

    inputs = {
        "NAME": names,
        "NAME_CONTEXT": contexts,
        "ANCHOR": anchors,
    }

    print("Topics:", len(topics))
    print("Contents:", len(set(content_ids.tolist())))
    print("Anchors:", len(anchors))
    print("공통 스냅샷 및 모델 설정 PASS")

    print("\n=== 2. 기존 벡터 캐시 구축 ===")

    old_vectors = {}
    caches = {}

    with np.load(
        OLD / "topic_embeddings.npz",
        allow_pickle=False
    ) as z:

        old_topic_ids = z["topic_ids"]

        current_index = {
            int(tid): i
            for i, tid in enumerate(topic_ids)
        }

        assert len(old_topic_ids) == meta["topic_count"]

        parent_indices = np.array([
            i for i, tid in enumerate(old_topic_ids)
            if int(tid) in current_index
        ], dtype=np.int64)

        common_indices = np.array([
            current_index[int(old_topic_ids[i])]
            for i in parent_indices
        ], dtype=np.int64)

        assert np.array_equal(
            content_ids[common_indices],
            z["content_ids"][parent_indices]
        )

        assert np.array_equal(
            release_ids[common_indices],
            z["release_ids"][parent_indices]
        )

        unchanged = {}

        for channel, texts, key in [
            ("NAME", names, "names"),
            ("NAME_CONTEXT", contexts, "contexts")
        ]:
            mask = (
                np.asarray(texts)[common_indices]
                == z[key][parent_indices]
            )
            unchanged[channel] = (
                common_indices[mask],
                parent_indices[mask]
            )

        print("기존 토픽:", len(old_topic_ids))
        print("유지 토픽:", len(common_indices))
        print("신규 토픽:", len(topics)-len(common_indices))
        print("제외 토픽:", len(old_topic_ids)-len(common_indices))

        for channel, (text_key, vector_key) in CHANNELS.items():
            texts = z[text_key]
            vectors = z[vector_key]

            validate_vectors(vectors, len(texts))

            old_vectors[channel] = vectors
            caches[channel] = make_cache(texts, vectors)

    stats = {}

    for channel, texts in inputs.items():
        cache = caches[channel]
        unique = list(dict.fromkeys(texts))

        stats[channel] = {
            "total_rows": len(texts),
            "unique_texts": len(unique),
            "reused_unique_texts": sum(
                t in cache for t in unique
            ),
            "new_unique_texts": sum(
                t not in cache for t in unique
            ),
            "reused_rows": sum(
                t in cache for t in texts
            ),
        }

        print(channel, stats[channel])

    print("\n=== 3. 기존 벡터와 모델 호환성 검증 ===")

    assert torch.backends.mps.is_available(), (
        "기존 MPS 실행 환경을 사용할 수 없음"
    )

    model = SentenceTransformer(
        original.MODEL_ID,
        revision=original.REVISION,
        device="mps",
        local_files_only=True
    )

    model.float()
    model.max_seq_length = original.MAX_SEQ_LENGTH
    model.eval()

    rng = random.Random(20261204)
    sample_results = {}

    for channel in CHANNELS:
        cache = caches[channel]

        sample = rng.sample(
            sorted(cache),
            min(SAMPLE_SIZE, len(cache))
        )

        calculated = original.encode(
            model,
            sample,
            f"{channel}_COMPATIBILITY_CHECK"
        ).astype(np.float64)

        saved = old_vectors[channel][
            [cache[t] for t in sample]
        ].astype(np.float64)

        cosine = (
            np.sum(saved * calculated, axis=1)
            / (
                np.linalg.norm(saved, axis=1)
                * np.linalg.norm(calculated, axis=1)
            )
        )

        result = {
            "sample_count": len(sample),
            "min_cosine": float(cosine.min()),
            "mean_cosine": float(cosine.mean()),
            "threshold": MIN_COSINE,
        }

        sample_results[channel] = result

        print(channel, result)

        assert np.all(cosine >= MIN_COSINE), (
            f"{channel} 기존 벡터 호환성 검사 실패"
        )

    print("\n=== 4. 신규 텍스트만 임베딩 ===")

    output_vectors = {}

    for channel, texts in inputs.items():
        cache = caches[channel]
        unique = list(dict.fromkeys(texts))

        missing = [
            t for t in unique
            if t not in cache
        ]

        new_vectors = (
            original.encode(
                model, missing, f"{channel}_INCREMENTAL"
            )
            if missing else
            np.empty((0, original.DIMENSION), dtype=np.float32)
        )

        validate_vectors(new_vectors, len(missing))

        new_index = {
            text: i
            for i, text in enumerate(missing)
        }

        vectors = np.empty(
            (len(texts), original.DIMENSION),
            dtype=np.float32
        )

        for i, text in enumerate(texts):
            if text in cache:
                vectors[i] = old_vectors[channel][cache[text]]
            else:
                vectors[i] = new_vectors[new_index[text]]

        validate_vectors(vectors, len(texts))

        output_vectors[channel] = vectors

        print(
            channel,
            "재사용 행:", stats[channel]["reused_rows"],
            "신규 계산:", len(missing)
        )

    del model
    torch.mps.empty_cache()

    print("\n=== 5. 기존 벡터 보존 검사 ===")

    for channel in CHANNELS:
        cache = caches[channel]
        vectors = output_vectors[channel]

        checked = 0

        for i, text in enumerate(inputs[channel]):
            if text not in cache:
                continue

            assert np.array_equal(
                vectors[i].view(np.uint32),
                old_vectors[channel][cache[text]].view(np.uint32)
            ), f"기존 벡터 변경: {channel}, {i}"

            checked += 1

        assert checked == stats[channel]["reused_rows"]

        print(channel, "비트 단위 일치:", checked)

    for channel in ["NAME", "NAME_CONTEXT"]:
        current_idx, parent_idx = unchanged[channel]

        assert np.array_equal(
            output_vectors[channel][current_idx].view(np.uint32),
            old_vectors[channel][parent_idx].view(np.uint32)
        )

        print(channel, "기존 벡터 보존:", len(current_idx))

    print("\n=== 6. 새 스냅샷 저장 ===")

    arrays = {
        "topic_ids": topic_ids,
        "content_ids": content_ids,
        "release_ids": release_ids,
        "names": np.asarray(names),
        "contexts": np.asarray(contexts),
        "anchors": np.asarray(anchors),
        "anchor_topic_ids": np.asarray(
            anchor_topic_ids,
            dtype=np.int64
        ),
        "name_embeddings": output_vectors["NAME"],
        "context_embeddings": output_vectors["NAME_CONTEXT"],
        "anchor_embeddings": output_vectors["ANCHOR"],
    }

    topic_set_hash = hashlib.sha256(
        json.dumps(
            sorted(topic_ids.tolist()),
            separators=(",", ":")
        ).encode()
    ).hexdigest()

    snapshot_at = datetime.strptime(
        SNAPSHOT, "%Y%m%dT%H%M%S%fZ"
    ).replace(tzinfo=timezone.utc)

    with tempfile.TemporaryDirectory(
        prefix=".b04_incremental_",
        dir=BASE
    ) as temp:

        temp = Path(temp)

        input_path = temp / "topics.json"
        vector_path = temp / "topic_embeddings.npz"

        write_json(input_path, topics)

        np.savez_compressed(
            vector_path,
            **arrays
        )

        with np.load(
            vector_path,
            allow_pickle=False
        ) as saved:

            assert set(saved.files) == set(arrays)

            for key, value in arrays.items():
                loaded = saved[key]

                if value.dtype == np.float32:
                    assert np.array_equal(
                        loaded.view(np.uint32),
                        value.view(np.uint32)
                    )
                else:
                    assert np.array_equal(
                        loaded, value
                    )

        result = {
            **expected,
            "context_format": meta["context_format"],
            "snapshot_id": SNAPSHOT,
            "parent_snapshot_id": PARENT,
            "snapshot_at": snapshot_at.isoformat(),
            "created_at": datetime.now(
                timezone.utc
            ).isoformat(),
            "content_count": len(set(content_ids.tolist())),
            "topic_count": len(topics),
            "anchor_count": len(anchors),
            "name_shape": list(arrays["name_embeddings"].shape),
            "context_shape": list(arrays["context_embeddings"].shape),
            "anchor_shape": list(arrays["anchor_embeddings"].shape),
            "input_sha256": sha256(input_path),
            "vector_sha256": sha256(vector_path),
            "source_topic_sha256": source_hash,
            "canonical_topic_sha256": canonical_topic_hash,
            "topic_id_set_sha256": topic_set_hash,
            "parent_vector_sha256": meta["vector_sha256"],
            "dictionary_release_id": dictionary_release,
            "content_policy_version": manifest["policy_version"],
            "retained_topic_count": len(common_indices),
            "new_topic_count": len(topics)-len(common_indices),
            "removed_topic_count": len(old_topic_ids)-len(common_indices),
            "embedding_mode": "INCREMENTAL_TEXT_CACHE",
            "reuse_statistics": stats,
            "compatibility_samples": sample_results,
            "torch_version": str(torch.__version__),
            "transformers_version": version("transformers"),
            "sentence_transformers_version": version(
                "sentence-transformers"
            ),
            "numpy_version": np.__version__,
            "original_encoder_sha256": sha256(
                Path(original.__file__)
            ),
            "incremental_code_sha256": sha256(
                Path(__file__)
            ),
            "unchanged_input_vectors_preserved": True,
            "db_changed": False,
            "llm_api_called": False,
            "elapsed_seconds": round(
                time.perf_counter() - start, 3
            ),
        }

        write_json(
            temp / "metadata.json",
            result
        )

        if OUT.exists():
            raise FileExistsError(OUT)

        temp.rename(OUT)

    print("\n=== 증분 임베딩 최종 결과 ===")

    print(json.dumps(
        result,
        ensure_ascii=False,
        indent=2
    ))

    print("저장:", OUT)
    print("기존 파일 변경 없음")
    print("DB 변경 없음")
    print("LLM API 호출 없음")
    print("PASS")


if __name__ == "__main__":
    main()
