from pathlib import Path

source = Path(
    "build_relations/serving/19_b_ranking_evaluation.sql"
)

dest = Path(
    "build_relations/ranking/03_scoring/01_baseline.sql"
)

text = source.read_text()

start_marker = "policy_scores AS MATERIALIZED ("
end_marker = "-- 15."

assert text.count(start_marker) == 1
assert text.count(end_marker) == 1

start = text.index(start_marker)
end = text.index(end_marker, start)

# 기존 점수식, 목적지 중복 제거,
# 도서 경로 제한, 후보 필터, 순위 계산 유지

core = text[start:end].rstrip()

assert core.endswith(",")
core = core[:-1]

assert "limited_paths AS MATERIALIZED" in core
assert "V1_CANDIDATE" in core
assert "ranked AS" in core
assert "traversal_eligible" not in core

sql = """
CREATE TEMP TABLE baseline_ranked AS

WITH scored AS MATERIALIZED (
    SELECT *
    FROM ranking_paths
),

"""

sql += core

sql += """
,

path_metrics AS (
    SELECT
        l.experiment,
        l.seed_id,
        l.content_id,

        COUNT(*) AS contribution_count,

        BOOL_OR(p.is_hub) AS has_hub,

        COUNT(*) FILTER (
            WHERE p.is_hub
        ) AS hub_contributions

    FROM limited_paths l

    JOIN ranking_paths p
      ON p.seed_id = l.seed_id
     AND p.content_id = l.content_id
     AND p.src = l.src
     AND p.dst = l.dst
     AND p.mode = l.mode

    GROUP BY
        l.experiment,
        l.seed_id,
        l.content_id
)

SELECT
    r.*,

    m.contribution_count,

    (
        m.contribution_count = 1
        AND m.has_hub
    ) AS hub_only,

    m.hub_contributions

FROM ranked r

JOIN path_metrics m
    USING (experiment, seed_id, content_id);

CREATE INDEX ON baseline_ranked
    (experiment, seed_id, content_type, rank);
"""

dest.write_text(sql)

print("기존 기준선 SQL 생성:", dest)
