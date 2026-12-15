
BEGIN;

CREATE SCHEMA IF NOT EXISTS serving_v1;


-- ============================================================
-- 1. 대표 판본 중복 사전 검증
-- ============================================================

DO $$
BEGIN
    IF EXISTS (
        SELECT be.content_id
        FROM public.book_edition be
        JOIN public.content c USING (content_id)
        WHERE c.merge_status = 'ACTIVE'
          AND c.content_type = 'book'
          AND be.is_representative = true
        GROUP BY be.content_id
        HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION
            'Multiple representative editions detected';
    END IF;
END $$;


-- ============================================================
-- 2. 도서 판본 조회 뷰
-- ============================================================

CREATE VIEW serving_v1.book_edition AS

SELECT
    be.book_edition_id,
    'book_edition:' || be.book_edition_id::text AS edition_key,

    be.content_id,
    'content:' || be.content_id::text AS content_key,

    be.isbn13,
    be.yes24_product_id,
    be.publisher,
    be.pub_year,
    be.contributors,
    be.is_representative,

    NULLIF(btrim(be.description), '') AS description,
    be.description_source,

    CASE
        WHEN btrim(s.metadata ->> 'image_url') ~* '^https?://'
        THEN btrim(s.metadata ->> 'image_url')
        ELSE NULL
    END AS image_url,

    CASE
        WHEN btrim(s.metadata ->> 'image_url') ~* '^https?://'
        THEN 'edition_state'
        ELSE NULL
    END AS image_source

FROM public.book_edition be

JOIN public.content c
    ON c.content_id = be.content_id

LEFT JOIN book_ingestion.edition_state s
    ON s.book_edition_id = be.book_edition_id

WHERE c.merge_status = 'ACTIVE'
  AND c.content_type = 'book';


-- ============================================================
-- 3. 콘텐츠 통합 조회 뷰
-- ============================================================

CREATE VIEW serving_v1.content AS

WITH base AS (
    SELECT
        c.content_id,
        'content:' || c.content_id::text AS content_key,

        c.content_type,
        c.title,
        c.original_title,
        c.normalized_title,
        c.release_year,
        c.merge_status,

        CASE c.content_type
            WHEN 'movie' THEN NULLIF(btrim(m.overview), '')
            WHEN 'tv' THEN NULLIF(btrim(t.overview), '')
            WHEN 'book' THEN be.description
        END AS overview,

        CASE c.content_type
            WHEN 'movie' THEN NULLIF(btrim(m.poster_path), '')
            WHEN 'tv' THEN NULLIF(btrim(t.poster_path), '')
            ELSE NULL
        END AS poster_path,

        CASE c.content_type
            WHEN 'movie' THEN m.genres
            WHEN 'tv' THEN t.genres
            ELSE NULL
        END AS genres,

        be.book_edition_id AS representative_edition_id,
        be.isbn13 AS representative_isbn13,
        be.publisher,
        be.pub_year,
        be.contributors,
        be.description_source,

        be.image_url AS book_image_url,
        be.image_source AS book_image_source

    FROM public.content c

    LEFT JOIN public.movie_detail m
        ON m.content_id = c.content_id
       AND c.content_type = 'movie'

    LEFT JOIN public.tv_detail t
        ON t.content_id = c.content_id
       AND c.content_type = 'tv'

    LEFT JOIN serving_v1.book_edition be
        ON be.content_id = c.content_id
       AND be.is_representative = true

    WHERE c.merge_status = 'ACTIVE'
      AND c.content_type IN ('movie', 'tv', 'book')
),

with_image AS (
    SELECT
        base.*,

        CASE
            WHEN content_type = 'book'
                THEN book_image_url

            WHEN poster_path ~* '^https?://'
                THEN poster_path

            WHEN poster_path ~ '^/[^/]+$'
                THEN 'https://image.tmdb.org/t/p/w500'
                     || poster_path

            ELSE NULL
        END AS image_url,

        CASE
            WHEN content_type = 'book'
                THEN book_image_source

            WHEN poster_path ~ '^/[^/]+$'
                THEN 'tmdb'

            WHEN poster_path ~* '^https?://'
                THEN 'external_url'

            ELSE NULL
        END AS image_source

    FROM base
)

SELECT
    content_id,
    content_key,
    content_type,
    title,
    original_title,
    normalized_title,
    release_year,
    merge_status,

    overview,
    genres,

    representative_edition_id,
    representative_isbn13,
    publisher,
    pub_year,
    contributors,
    description_source,

    poster_path,
    image_url,
    image_source,

    (image_url IS NOT NULL) AS has_image,
    (overview IS NOT NULL) AS has_overview

FROM with_image;


-- ============================================================
-- 4. 외부 출처 ID 조회 뷰
-- ============================================================

CREATE VIEW serving_v1.content_source_map AS

SELECT
    sm.*,
    'content:' || sm.content_id::text AS content_key

FROM public.content_source_map sm

JOIN serving_v1.content c
    ON c.content_id = sm.content_id;


COMMIT;
