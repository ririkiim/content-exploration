BEGIN;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on

CREATE TABLE serving_integration_v1.original_book_review_v1 AS

WITH decisions (
    work_id,
    content_id,
    relation_type,
    expected_original_author,
    expected_book_author,
    original_type,
    review_reason
) AS (

    VALUES

    -- 원작 출판본

    (54793, 86292, 'REPRESENTS_WORK',
     '한강', '한강', '소설',
     '제목 및 저자 일치'),

    (54806, 86129, 'REPRESENTS_WORK',
     '사라 워터스', '세라 워터스', '소설',
     '해당 원작에 한정한 저자 음역 표기 차이'),

    (54811, 87380, 'REPRESENTS_WORK',
     '찬호께이', '찬호께이', '소설',
     '부제 제거 후 제목 및 저자 일치'),

    (54834, 87430, 'REPRESENTS_WORK',
     '구병모', '구병모', '소설',
     '원작 소설 재출간본'),

    (54838, 87589, 'REPRESENTS_WORK',
     '에드워드 애슈턴', '에드워드 애슈턴', '소설',
     '미키 17 원작 소설'),

    (54855, 86585, 'REPRESENTS_WORK',
     '장강명', '장강명', '소설',
     '제목 및 저자 일치'),

    (54864, 89833, 'REPRESENTS_WORK',
     '장강명', '장강명', '소설',
     '제목 및 저자 일치'),

    (54885, 106321, 'REPRESENTS_WORK',
     '연상호', '연상호', '웹툰',
     '동일 웹툰의 만화 단행본'),

    (54913, 88075, 'REPRESENTS_WORK',
     '김영하', '김영하', '소설',
     '제목 및 저자 일치'),

    (54917, 88517, 'REPRESENTS_WORK',
     '김훈', '김훈', '소설',
     '원작 소설 개정판'),

    (54923, 87295, 'REPRESENTS_WORK',
     '임솔아', '임솔아', NULL,
     '제목 및 저자 일치, 소설 재출간본'),

    (54972, 87431, 'REPRESENTS_WORK',
     '구병모', '구병모', '소설',
     '원작 소설 재출간본'),


    -- 원작 수록 작품집 후보

    (54784, 86944, 'CONTAINS_WORK',
     '전광용', '전광용', '소설',
     '대표작 모음, 실제 수록 목차 확인 필요'),

    (54845, 86942, 'CONTAINS_WORK',
     '현진건', '현진건', '소설',
     '단편 작품집, 실제 수록 목차 확인 필요'),

    (54892, 86471, 'CONTAINS_WORK',
     '김승옥', '김승옥', '소설',
     '소설집, 실제 수록 목차 확인 필요'),


    -- 외전 및 후속 시리즈

    (54884, 88029, 'SAME_SERIES',
     '이우혁', '이우혁', '소설',
     '퇴마록 외전'),

    (54884, 88030, 'SAME_SERIES',
     '이우혁', '이우혁', '소설',
     '퇴마록 외전'),

    (54884, 88031, 'SAME_SERIES',
     '이우혁', '이우혁', '소설',
     '퇴마록 외전'),

    (54969, 113430, 'SAME_SERIES',
     '히로시마 레이코', '히로시마 레이코', '소설',
     '전천당 시즌2'),

    (54969, 114849, 'SAME_SERIES',
     '히로시마 레이코', '히로시마 레이코', '소설',
     '전천당 시즌2')

),

original_works AS (

    SELECT
        canonical_entity_id AS work_id,
        MIN(entity_name) AS original_title,
        ARRAY_AGG(DISTINCT content_id)
            AS screen_content_ids,
        ARRAY_AGG(DISTINCT title)
            AS screen_titles

    FROM serving_v1.content_entity

    WHERE entity_type = 'WORK'
      AND relation_type = 'ORIGINAL_STORY'
      AND fact_status = 'verified'

    GROUP BY canonical_entity_id

),

validated AS (

    SELECT
        d.*,

        o.original_title,
        o.screen_content_ids,
        o.screen_titles,

        b.title AS book_title,
        b.representative_isbn13 AS isbn13,
        b.publisher,
        b.pub_year,

        EXISTS (

            SELECT 1

            FROM serving_v1.entity_relation r

            JOIN serving_v1.entity p
              ON p.entity_id =
                 r.canonical_to_entity_id

            WHERE r.canonical_from_entity_id =
                  d.work_id

              AND r.relation_type = 'WRITTEN_BY'

              AND p.entity_name =
                  d.expected_original_author

        ) AS original_author_match,

        EXISTS (

            SELECT 1

            FROM serving_v1.content_author a

            WHERE a.content_id = d.content_id

              AND a.author_name =
                  d.expected_book_author

              AND a.author_role IN (
                  'author',
                  'original_author',
                  'comic_creator'
              )

        ) AS book_author_match,

        EXISTS (

            SELECT 1

            FROM serving_v1.content_entity e

            WHERE e.content_id = d.content_id

              AND e.canonical_entity_id = d.work_id

        ) AS already_exists

    FROM decisions d

    JOIN original_works o
      ON o.work_id = d.work_id

    JOIN serving_v1.content b
      ON b.content_id = d.content_id
     AND b.content_type = 'book'

)

SELECT

    'content:' || content_id AS source_key,

    'entity:' || work_id AS target_key,

    *,

    CASE

        WHEN relation_type = 'REPRESENTS_WORK'
            THEN 'CURATED_MATCH'

        WHEN relation_type = 'CONTAINS_WORK'
            THEN 'HOLD_CONTENTS_CONFIRMATION'

        ELSE 'CURATED_SERIES'

    END AS review_status,

    relation_type = 'REPRESENTS_WORK'
        AS explicit_exploration_eligible,

    false AS general_traversal_eligible,

    false AS service_activated,

    'original-book-integration-v1'
        AS policy_version,

    NOW() AS reviewed_at

FROM validated

WHERE original_author_match
  AND book_author_match
  AND NOT already_exists;


ALTER TABLE serving_integration_v1.original_book_review_v1
ADD PRIMARY KEY (work_id, content_id);


-- 잘못된 ID나 저자 불일치로 누락되는 경우
-- 전체 트랜잭션 중단

DO $$
DECLARE
    n BIGINT;
BEGIN

    SELECT COUNT(*)
    INTO n

    FROM serving_integration_v1.original_book_review_v1;

    IF n <> 20 THEN

        RAISE EXCEPTION
            'Expected 20 reviewed candidates, got %',
            n;

    END IF;

END $$;


\echo '=== 1. 신규 원작 관계 검토 결과 ==='

SELECT
    relation_type,
    review_status,
    explicit_exploration_eligible,

    COUNT(*) AS relations,

    COUNT(DISTINCT work_id)
        AS original_works

FROM serving_integration_v1.original_book_review_v1

GROUP BY 1, 2, 3
ORDER BY relations DESC;


\echo '=== 2. 신규 관계 상세 ==='

SELECT
    work_id,
    content_id,
    original_title,
    book_title,
    relation_type,
    expected_original_author,
    expected_book_author

FROM serving_integration_v1.original_book_review_v1

ORDER BY relation_type, original_title, content_id;


COMMIT;