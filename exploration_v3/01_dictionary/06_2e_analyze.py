
import csv
import os
from collections import defaultdict
from pathlib import Path

import psycopg
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = ROOT.parent.parent

load_dotenv(PROJECT_ROOT / ".env")

DSN = os.getenv("PG_DSN") or os.getenv("DATABASE_URL")

CSV_PATH = (
    ROOT / "outputs" / "step06_2"
    / "eval_labels.csv"
)

VALID = {
    "SAME",
    "SIMILAR",
    "BROADER",
    "NARROWER",
    "PART_OF",
    "HAS_PART",
    "RELATED",
}

STRICT = VALID - {"RELATED"}


def read_labels():
    with CSV_PATH.open(
        encoding="utf-8-sig", newline=""
    ) as f:
        rows = list(csv.DictReader(f))

    return {
        r["sample_id"]: r
        for r in rows
        if r["stratum"] in ("J1", "J5")
    }


def read_features():
    sql = """
        SELECT
            sample_id,
            stratum,
            is_cross_lingual,
            script_a,
            script_b,
            lexical_overlap,
            short_term_risk,
            label_len_a,
            label_len_b,
            incoming_count_a,
            incoming_count_b,
            max_similarity
        FROM dictionary_v2.eval_sample_v2
        WHERE stratum IN ('J1', 'J5')
    """

    with psycopg.connect(DSN) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(sql)
            columns = [
                d.name for d in cur.description
            ]
            return [
                dict(zip(columns, row))
                for row in cur.fetchall()
            ]


def add_features(labels, features):
    merged = []

    for f in features:
        sid = f["sample_id"]

        if sid not in labels:
            continue

        r = {**f, **labels[sid]}

        r["valid"] = (
            r["canonical_relation_label"] in VALID
        )
        r["strict"] = (
            r["canonical_relation_label"] in STRICT
        )
        r["related_other"] = (
            r["canonical_relation_label"] == "RELATED"
            and r["relation_kind"] == "OTHER"
        )

        r["max_incoming"] = max(
            r["incoming_count_a"] or 0,
            r["incoming_count_b"] or 0,
        )

        # 기존 표본의 허브 위험 기준
        r["hub100"] = r["max_incoming"] >= 100

        r["crosslingual"] = bool(
            r["is_cross_lingual"]
        )

        r["short_risk"] = bool(
            r["short_term_risk"]
        )

        r["overlap"] = bool(
            r["lexical_overlap"]
        )

        r["safe_basic"] = (
            not r["hub100"]
            and not r["short_risk"]
        )

        merged.append(r)

    return merged


def summarize(rows, field, minimum=1):
    groups = defaultdict(list)

    for r in rows:
        groups[str(r[field])].append(r)

    print(
        f"\n{'조건':<23}"
        f"{'n':>5}"
        f"{'유효%':>10}"
        f"{'엄격%':>10}"
        f"{'OTHER%':>10}"
    )

    print("-" * 60)

    for name, group in sorted(groups.items()):
        n = len(group)

        if n < minimum:
            continue

        valid = sum(r["valid"] for r in group)
        strict = sum(r["strict"] for r in group)
        other = sum(r["related_other"] for r in group)

        print(
            f"{name:<23}"
            f"{n:>5}"
            f"{valid/n*100:>9.1f}%"
            f"{strict/n*100:>9.1f}%"
            f"{other/n*100:>9.1f}%"
        )


def main():
    if not DSN:
        raise RuntimeError(
            "PG_DSN 또는 DATABASE_URL 없음"
        )

    if not CSV_PATH.exists():
        raise FileNotFoundError(CSV_PATH)

    labels = read_labels()
    features = read_features()
    rows = add_features(labels, features)

    print(f"전체 분석 대상: {len(rows)}쌍")

    for stratum in ("J1", "J5"):
        subset = [
            r for r in rows
            if r["stratum"] == stratum
        ]

        print("\n" + "=" * 60)
        print(f"{stratum}: {len(subset)}쌍")
        print("=" * 60)

        for field, name in [
            ("hub100", "허브 여부"),
            ("crosslingual", "교차 언어 여부"),
            ("short_risk", "짧은 키워드 위험"),
            ("overlap", "문자 겹침"),
            ("safe_basic", "비허브 + 짧은 단어 위험 없음"),
        ]:
            print(f"\n[{name}]")
            summarize(subset, field)

        print("\n[교차 언어 + 비허브 + 짧은 단어 위험 없음]")

        subset2 = [
            r for r in subset
            if r["crosslingual"] and r["safe_basic"]
        ]

        if subset2:
            summarize(
                subset2, "crosslingual"
            )
        else:
            print("해당 표본 없음")

        print("\n[교차 언어 표기 조합]")

        scripts = defaultdict(list)

        for r in subset:
            if not r["crosslingual"]:
                continue

            key = tuple(sorted((
                str(r["script_a"]),
                str(r["script_b"]),
            )))

            scripts[str(key)].append(r)

        for key, group in sorted(scripts.items()):
            n = len(group)
            count = sum(r["valid"] for r in group)

            print(
                f"{key}: {count}/{n}"
                f" ({count/n:.1%})"
            )

    print("\n분석 완료: DB 수정 및 API 호출 없음")


if __name__ == "__main__":
    main()
