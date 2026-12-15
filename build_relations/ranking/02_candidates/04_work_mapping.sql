
-- 원본 콘텐츠 → 서비스 대표 작품
-- 영화와 TV는 기존 ID 유지
-- 도서는 서비스 범위 ON 및 대표 작품 정책 적용

CREATE TEMP TABLE work_map AS

SELECT
    content_id,
    content_id AS work_id,
    media

FROM content
WHERE media IN ('movie', 'tv')

UNION ALL

SELECT
    c.content_id,
    g.representative_content_id AS work_id,
    c.media

FROM content c

JOIN public.book_service_scope_v1 s
    ON s.content_id = c.content_id
    AND s.service_status = 'ON'

JOIN public.book_service_group_v2 g
    ON g.content_id = c.content_id

JOIN content representative
    ON representative.content_id =
       g.representative_content_id
    AND representative.media = 'book'

JOIN public.book_service_group_v2 rg
    ON rg.content_id = g.representative_content_id
    AND rg.representative_content_id =
        g.representative_content_id
    AND rg.is_visible IS TRUE

JOIN public.book_service_scope_v1 rs
    ON rs.content_id = g.representative_content_id
    AND rs.service_status = 'ON'

WHERE c.media = 'book';

CREATE UNIQUE INDEX ON work_map (content_id);
CREATE INDEX ON work_map (work_id);


-- 대표 작품 유효성 검사

DO $$
BEGIN

    IF EXISTS (

        SELECT 1

        FROM work_map m

        LEFT JOIN work_map r
            ON r.content_id = m.work_id
            AND r.work_id = m.work_id

        WHERE r.content_id IS NULL

    ) THEN

        RAISE EXCEPTION
            'Invalid representative mapping';

    END IF;

END
$$;


-- 대표 작품 단위 DF 계산
-- 여러 판본이 같은 개념을 보유해도 1회만 집계

CREATE TEMP TABLE work_membership AS

SELECT DISTINCT
    w.work_id,
    w.media,
    m.concept_id

FROM membership m

JOIN work_map w
    ON w.content_id = m.content_id;

CREATE UNIQUE INDEX ON work_membership
    (work_id, concept_id);

CREATE INDEX ON work_membership
    (media, concept_id);


CREATE TEMP TABLE work_population AS

SELECT
    media,
    COUNT(DISTINCT work_id) AS n

FROM work_membership

GROUP BY media;

CREATE UNIQUE INDEX ON work_population (media);

