"""작품 그룹 v2 를 로컬 DB 의 book_ingestion.work_group_v2 에 적재한다.

content, book_edition, raw 테이블은 건드리지 않는다. 이 표는 검색·추천에서 같은 작품을 접어 보여 주고,
추출이 끝난 뒤 실제 병합(book_edition 이동)의 계획표로 쓴다. 재실행하면 같은 rule_version 행을 교체한다.
"""
import sys
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from build_relations.enrichment_book_v2.input_builder import load_dsn  # noqa: E402
from build_relations.enrichment_book_v2.work_groups import build_groups  # noqa: E402

RULE_VERSION = "work-group-v2.0"
DDL = """
CREATE TABLE IF NOT EXISTS book_ingestion.work_group_v2 (
    content_id bigint PRIMARY KEY REFERENCES public.content(content_id),
    work_group_id bigint NOT NULL,
    representative_content_id bigint NOT NULL REFERENCES public.content(content_id),
    group_size int NOT NULL,
    core_title text,
    author_key text,
    rule_version text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS work_group_v2_group_idx ON book_ingestion.work_group_v2 (work_group_id);
COMMENT ON TABLE book_ingestion.work_group_v2 IS
  '같은 작품의 번역본·판본·권 묶음(규칙 기반). content/book_edition 은 변경하지 않음. 병합 계획표로 사용.';
"""

dsn = load_dsn(ROOT / ".env")
if ":5433/" not in dsn:
    sys.exit("로컬 DB(5433)가 아니라서 중단합니다.")
with psycopg.connect(dsn, row_factory=dict_row) as conn:
    rows, groups, reps = build_groups(conn)
    with conn.transaction():
        conn.execute(DDL)
        conn.execute("DELETE FROM book_ingestion.work_group_v2 WHERE rule_version = %s", (RULE_VERSION,))
        with conn.cursor().copy("COPY book_ingestion.work_group_v2 (content_id, work_group_id, representative_content_id, "
                                "group_size, core_title, author_key, rule_version) FROM STDIN") as cp:
            for r in rows:
                g, rep, n = reps[r["content_id"]]
                cp.write_row((r["content_id"], g, rep, n, r["core"], r["ak"], RULE_VERSION))
    print(conn.execute("""SELECT count(*) books, count(DISTINCT work_group_id) works,
                                 count(*) FILTER (WHERE group_size > 1) books_in_multi
                          FROM book_ingestion.work_group_v2""").fetchone())
