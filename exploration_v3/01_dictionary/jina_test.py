
import numpy as np
import torch
from sentence_transformers import SentenceTransformer

MODEL_ID = "jinaai/jina-embeddings-v5-text-small-text-matching"

device = "mps" if torch.backends.mps.is_available() else "cpu"

model = SentenceTransformer(
    MODEL_ID,
    trust_remote_code=True,
    device=device,
)
model.max_seq_length = min(model.max_seq_length, 128)

# 비교할 키워드
words = [
    "의기투합",
    "협력",
    "단결",
    "연대",
    "뜻을 모으다",
    "의가사제대",
    "적개심",
    "의적단",
    "의인화",
    "약수터",
    "복수",
    "revenge",
]

# 테스트용 의미 설명
# 실제 전체 사전에 적용한 정의는 아님
definitions = {
    "의기투합": "여러 사람이 뜻을 모아 함께 협력하는 것",
    "협력": "서로 힘을 합쳐 공동의 목표를 이루는 것",
    "단결": "여러 사람이 하나로 뭉치는 것",
    "연대": "공동의 목적을 위해 서로 협력하고 지지하는 것",
    "뜻을 모으다": "여러 사람이 같은 목표를 위해 의견을 합치는 것",
    "의가사제대": "군 복무 중 질병이나 가정 사정 등의 이유로 전역하는 것",
    "적개심": "상대에 대한 강한 적대감과 미움",
    "의적단": "부당한 권력에 맞서거나 어려운 사람을 돕는 도적 집단",
    "의인화": "사람이 아닌 대상에 사람의 성질을 부여하는 것",
    "약수터": "사람들이 샘물을 마시거나 길어 가는 장소",
    "복수": "자신이 입은 피해나 원한을 되갚는 행위",
    "revenge": "retaliation against someone for a wrong or injury",
}

def make_inputs(mode):
    if mode == "A":
        return words

    if mode == "B":
        return [
            f"영화, 드라마, 도서의 주제 또는 소재를 "
            f"나타내는 키워드: {w}"
            for w in words
        ]

    if mode == "C":
        return [
            f"{w}: {definitions[w]}"
            for w in words
        ]

def run_test(mode):
    inputs = make_inputs(mode)

    vectors = model.encode(
        inputs,
        batch_size=16,
        normalize_embeddings=True,
        convert_to_numpy=True,
        show_progress_bar=False,
    )

    # 기존 STEP 03과 동일한 방식
    vectors = np.asarray(vectors, dtype=np.float64)
    vectors /= np.linalg.norm(
        vectors, axis=1, keepdims=True
    )

    scores = vectors @ vectors.T

    print("\n" + "=" * 45)
    print(f"MODE {mode}")
    print("=" * 45)

    for target in ["의기투합", "복수"]:
        i = words.index(target)
        order = np.argsort(-scores[i])

        print(f"\n[{target}] 유사도 순위")

        rank = 0
        for j in order:
            if i == j:
                continue

            rank += 1
            print(
                f"{rank:2d}. "
                f"{words[j]:12s} "
                f"{scores[i, j]:.4f}"
            )

    return scores


results = {}

for mode in ["A", "B", "C"]:
    results[mode] = run_test(mode)


# 주요 단어 쌍의 순위 비교
print("\n" + "=" * 55)
print("주요 비교")
print("=" * 55)

compare_pairs = [
    ("의기투합", "협력"),
    ("의기투합", "단결"),
    ("의기투합", "의가사제대"),
    ("의기투합", "적개심"),
    ("복수", "revenge"),
]

for a, b in compare_pairs:
    i = words.index(a)
    j = words.index(b)

    values = [
        f"{results[m][i, j]:.4f}"
        for m in ["A", "B", "C"]
    ]

    print(
        f"{a} ↔ {b} | "
        f"A={values[0]} "
        f"B={values[1]} "
        f"C={values[2]}"
    )
