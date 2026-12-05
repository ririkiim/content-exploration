BEGIN READ ONLY;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on


\echo '=== 1. 원천 인물 ID 매핑 현황 ==='

SELECT
    CASE
        WHEN kmdb_person_id IS NOT NULL
         AND tmdb_person_id IS NOT NULL
            THEN 'KMDB_AND_TMDB'

        WHEN kmdb_person_id IS NOT NULL
            THEN 'KMDB_ONLY'

        WHEN tmdb_person_id IS NOT NULL
            THEN 'TMDB_ONLY'

        ELSE 'NO_SOURCE'
    END AS identity_source,

    COUNT(*) AS mappings,

    COUNT(DISTINCT entity_id) AS entities

FROM public.screen_person_identity_map

GROUP BY 1
ORDER BY mappings DESC;


\echo '=== 2. 동일 원천 ID가 복수 엔터티에 연결된 사례 ==='

WITH source_ids AS (

    SELECT
        'KMDB' AS source,
        kmdb_person_id AS person_id,
        entity_id

    FROM public.screen_person_identity_map

    WHERE NULLIF(BTRIM(kmdb_person_id), '') IS NOT NULL

    UNION ALL

    SELECT
        'TMDB',
        tmdb_person_id,
        entity_id

    FROM public.screen_person_identity_map

    WHERE NULLIF(BTRIM(tmdb_person_id), '') IS NOT NULL

)

SELECT
    source,
    person_id,
    COUNT(DISTINCT entity_id) AS entity_count,

    ARRAY_AGG(DISTINCT entity_id) AS entity_ids

FROM source_ids

GROUP BY source, person_id

HAVING COUNT(DISTINCT entity_id) > 1

ORDER BY entity_count DESC

LIMIT 30;


\echo '=== 3. 인물 관계의 원천 ID 확보 범위 ==='

WITH mapped_persons AS (

    SELECT DISTINCT entity_id

    FROM public.screen_person_identity_map

    WHERE NULLIF(BTRIM(kmdb_person_id), '') IS NOT NULL
       OR NULLIF(BTRIM(tmdb_person_id), '') IS NOT NULL

)

SELECT
    e.content_type,
    e.relation_type,

    COUNT(*) AS total_relations,

    COUNT(*) FILTER (
        WHERE p.entity_id IS NOT NULL
    ) AS source_id_supported,

    COUNT(*) FILTER (
        WHERE p.entity_id IS NULL
    ) AS source_id_missing

FROM serving_v1.content_entity e

LEFT JOIN mapped_persons p
    ON p.entity_id = e.entity_id

WHERE e.entity_type = 'PERSON'

GROUP BY e.content_type, e.relation_type

ORDER BY e.content_type, total_relations DESC;


\echo '=== 4. 출연 순서 및 원작 파싱 상태 ==='

SELECT
    link_role,
    original_parse_status,

    COUNT(*) AS credits,

    COUNT(billing_order) AS billing_available,

    COUNT(*) FILTER (
        WHERE billing_order BETWEEN 0 AND 2
    ) AS top3_billing,

    COUNT(DISTINCT original_title)
        AS original_titles

FROM public.kmdb_credit

GROUP BY link_role, original_parse_status

ORDER BY credits DESC;


\echo '=== 5. 동일 저자 후보의 복수 작품 연결 ==='

SELECT
    author_candidate_id,

    MIN(author_name) AS author_name,

    COUNT(*) AS evidence_rows,

    COUNT(DISTINCT content_id) AS works,

    COUNT(DISTINCT book_edition_id) AS editions,

    COUNT(DISTINCT isbn13) AS isbns,

    ARRAY_AGG(DISTINCT identity_risk)
        AS identity_risks

FROM serving_v1.content_author

WHERE author_candidate_id IS NOT NULL
  AND author_role = 'author'

GROUP BY author_candidate_id

HAVING COUNT(DISTINCT content_id) > 1

ORDER BY works DESC

LIMIT 30;


\echo '=== 6. 로마인 이야기 및 유홍준 데이터 확인 ==='

SELECT
    content_id,
    book_edition_id,
    isbn13,
    book_title,
    author_name,
    author_candidate_id

FROM serving_v1.content_author

WHERE author_name IN (
    '시오노 나나미',
    '유홍준'
)

ORDER BY author_name, content_id, book_edition_id

LIMIT 100;


\echo '=== 7. 원작 엔터티와 도서 제목 정확 일치 후보 ==='

WITH original_works AS MATERIALIZED (

    SELECT DISTINCT

        canonical_entity_id,
        entity_name,

        LOWER(
            REGEXP_REPLACE(
                BTRIM(entity_name),
                '[[:space:]]+',
                '',
                'g'
            )
        ) AS title_key

    FROM serving_v1.content_entity

    WHERE entity_type = 'WORK'
      AND relation_type = 'ORIGINAL_STORY'
      AND fact_status = 'verified'

),

books AS MATERIALIZED (

    SELECT
        content_id,
        title,

        LOWER(
            REGEXP_REPLACE(
                BTRIM(title),
                '[[:space:]]+',
                '',
                'g'
            )
        ) AS title_key

    FROM serving_v1.content

    WHERE content_type = 'book'

),

matches AS (

    SELECT
        w.canonical_entity_id,
        w.entity_name AS original_title,

        b.content_id AS book_content_id,
        b.title AS book_title

    FROM original_works w

    JOIN books b
      ON b.title_key = w.title_key

    WHERE w.title_key <> ''

)

SELECT

    m.*,

    ARRAY(

        SELECT DISTINCT a.author_name

        FROM serving_v1.content_author a

        WHERE a.content_id = m.book_content_id

          AND a.author_role IN (
              'author',
              'original_author',
              'comic_creator'
          )

    ) AS book_authors,

    ARRAY(

        SELECT DISTINCT p.entity_name

        FROM serving_v1.entity_relation r

        JOIN serving_v1.entity p

          ON p.entity_id =
             r.canonical_to_entity_id

        WHERE r.canonical_from_entity_id =
              m.canonical_entity_id

          AND r.relation_type = 'WRITTEN_BY'

    ) AS original_author_candidates,

    EXISTS (

        SELECT 1

        FROM serving_v1.content_entity e

        WHERE e.content_id = m.book_content_id

          AND e.canonical_entity_id =
              m.canonical_entity_id

    ) AS already_linked

FROM matches m

ORDER BY original_title, book_content_id;


\echo '=== 8. 주요 원작 도서 보유 여부 ==='

SELECT
    content_id,
    title,
    publisher,
    pub_year,
    contributors

FROM serving_v1.content

WHERE content_type = 'book'

AND (

       title ILIKE '%채식주의자%'
    OR title ILIKE '%소수의견%'
    OR title ILIKE '%핑거 스미스%'
    OR title ILIKE '%핑거스미스%'
    OR title ILIKE '%망내인%'
    OR title ILIKE '%마지막 손님%'
    OR title ILIKE '%임금님의 사건수첩%'
    OR title ILIKE '%뒤틀린 집%'

)

ORDER BY title, content_id

LIMIT 100;


ROLLBACK;