
import importlib.util
from collections import Counter
from pathlib import Path


SCRIPT = Path(__file__).with_name("14_extract_mapping_context.py")

spec = importlib.util.spec_from_file_location(
    "mapping_context", SCRIPT
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

sample_works = module.sample_works


def make_work(content_id, content_type="movie", source="kmdb"):
    # 14번 SQL 결과의 7개 열 순서와 일치
    return (
        content_id,
        content_type,
        f"작품 {content_id}",
        source,
        "테스트 키워드",
        "",
        "테스트 줄거리",
    )


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"PASS  {message}")


def test_boundary():
    works20 = [make_work(i) for i in range(20)]
    works21 = [make_work(i) for i in range(21)]

    sample20, method20 = sample_works(
        works20, "테스트", 42, 20
    )
    sample21, method21 = sample_works(
        works21, "테스트", 42, 20
    )

    check(
        method20 == "ALL" and len(sample20) == 20,
        "df=20 → ALL"
    )
    check(
        method21 == "STRATIFIED" and len(sample21) == 20,
        "df=21 → STRATIFIED"
    )


def test_mixed_strata():
    works = (
        [make_work(i, "movie", "kmdb") for i in range(1, 81)]
        + [make_work(i, "movie", "tmdb") for i in range(81, 121)]
        + [make_work(i, "tv", "tmdb") for i in range(121, 141)]
        + [make_work(141, "tv", "kmdb")]
    )

    sampled, method = sample_works(
        works, "테스트", 42, 20
    )

    ids = [w[0] for w in sampled]
    population_ids = {w[0] for w in works}

    check(method == "STRATIFIED", "혼합 데이터 층화 실행")
    check(len(sampled) == 20, "표본 수 20개")
    check(len(set(ids)) == 20, "표본 중복 없음")
    check(set(ids) <= population_ids, "모두 모집단에 속함")

    counts = Counter((w[1], w[3]) for w in sampled)

    print("층별 추출 결과:")
    for key, count in sorted(counts.items()):
        print(f"  {key}: {count}")

    check(
        len(counts) == 4,
        "4개 층 모두 포함"
    )
    check(
        counts[("tv", "kmdb")] == 1,
        "작은 층(1개)도 포함"
    )


def test_seed():
    works = [make_work(i) for i in range(100)]

    a, _ = sample_works(works, "테스트", 42, 20)
    b, _ = sample_works(works, "테스트", 42, 20)
    c, _ = sample_works(works, "테스트", 99, 20)

    check(
        [w[0] for w in a] == [w[0] for w in b],
        "동일 시드 → 동일 표본"
    )
    check(
        [w[0] for w in a] != [w[0] for w in c],
        "다른 시드 → 다른 표본"
    )


if __name__ == "__main__":
    test_boundary()
    test_mixed_strata()
    test_seed()
    print("\n모든 테스트 통과")
