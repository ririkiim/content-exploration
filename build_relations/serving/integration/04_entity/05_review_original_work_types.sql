BEGIN READ ONLY;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on


\echo '=== 1. 원천 원작 유형 분포 ==='

SELECT
    original_type,
    original_parse_status,

    COUNT(*) AS credits,

    COUNT(DISTINCT original_title)
        AS original_titles

FROM public.kmdb_credit

WHERE link_role = 'original_author'

GROUP BY 1, 2

ORDER BY credits DESC;


\echo '=== 2. 원작 유형 및 도서 소개 검토 ==='

WITH candidates(work_id, content_id) AS (

    VALUES

        (54845, 86942),   -- 술 권하는 사회
        (54972, 87431),   -- 파과
        (54885, 106321),  -- 계시록
        (54811, 87380),   -- 망내인
        (54834, 87430),   -- 아가미
        (54884, 88029),   -- 퇴마록 외전
        (54884, 88030),
        (54884, 88031),
        (54917, 88517),   -- 남한산성
        (54864, 89833),   -- 댓글부대
        (54892, 86471),   -- 무진기행
        (54793, 86292),   -- 채식주의자
        (54913, 88075),   -- 살인자의 기억법
        (54923, 87295),   -- 최선의 삶
        (54855, 86585),   -- 한국이 싫어서
        (54969, 113430),  -- 전천당
        (54969, 114849),
        (54838, 87589),   -- 미키7
        (54784, 86944),   -- 흑산도
        (54806, 86129)    -- 핑거스미스

),

originals AS (

    SELECT

        canonical_entity_id AS work_id,

        MIN(entity_name) AS original_title,

        ARRAY_AGG(DISTINCT title)
            AS screen_titles

    FROM serving_v1.content_entity

    WHERE relation_type = 'ORIGINAL_STORY'
      AND fact_status = 'verified'

    GROUP BY canonical_entity_id

),

raw_original_types AS MATERIALIZED (

    SELECT

        LOWER(
            REGEXP_REPLACE(
                BTRIM(original_title),
                '[[:space:]]+',
                '',
                'g'
            )
        ) AS title_key,

        ARRAY_AGG(DISTINCT original_type)
            FILTER (
                WHERE original_type IS NOT NULL
            ) AS original_types

    FROM public.kmdb_credit

    WHERE link_role = 'original_author'
      AND original_parse_status = 'parsed'
      AND original_title IS NOT NULL

    GROUP BY 1

)

SELECT jsonb_pretty(

    jsonb_build_object(

        'work_id', c.work_id,

        'content_id', c.content_id,

        'original_title', o.original_title,

        'screen_titles', o.screen_titles,

        'raw_title_matched_types',
            t.original_types,

        'book_title', b.title,

        'publisher', b.publisher,

        'pub_year', b.pub_year,

        'isbn13', b.representative_isbn13,

        'contributors', b.contributors,

        'overview', LEFT(b.overview, 600)

    )

)

FROM candidates c

JOIN originals o
  ON o.work_id = c.work_id

JOIN serving_v1.content b
  ON b.content_id = c.content_id
 AND b.content_type = 'book'

LEFT JOIN raw_original_types t
  ON t.title_key = LOWER(
      REGEXP_REPLACE(
          BTRIM(o.original_title),
          '[[:space:]]+',
          '',
          'g'
      )
  )

ORDER BY c.work_id, c.content_id;


\echo '=== 3. 기존 도서 원작 관계 유형 ==='

SELECT

    relation_type,
    fact_status,
    evidence_status,

    COUNT(*) AS relations,

    COUNT(DISTINCT canonical_entity_id)
        AS original_works

FROM serving_v1.content_entity

WHERE content_type = 'book'
  AND entity_type = 'WORK'

GROUP BY 1, 2, 3

ORDER BY relations DESC;


\echo '=== 4. 원천 ID 미확보 인물 ==='

WITH missing AS (

    SELECT
        e.entity_id,
        e.entity_name

    FROM serving_v1.entity e

    WHERE e.entity_type = 'PERSON'

      AND NOT EXISTS (

          SELECT 1
          FROM public.screen_person_identity_map p

          WHERE p.entity_id = e.entity_id

            AND (
                NULLIF(BTRIM(p.kmdb_person_id), '')
                    IS NOT NULL

                OR NULLIF(BTRIM(p.tmdb_person_id), '')
                    IS NOT NULL
            )

      )

)

SELECT

    (SELECT COUNT(*) FROM missing)
        AS unmapped_persons,

    COUNT(*) FILTER (
        WHERE e.relation_type = 'ORIGINAL_AUTHOR'
    ) AS original_author_relations,

    COUNT(DISTINCT e.entity_id) FILTER (
        WHERE e.relation_type = 'ORIGINAL_AUTHOR'
    ) AS original_author_entities

FROM serving_v1.content_entity e

JOIN missing m
  ON m.entity_id = e.entity_id;


ROLLBACK;