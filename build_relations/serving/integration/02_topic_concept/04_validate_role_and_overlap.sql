\pset pager off
\timing on

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';


-- ============================================================
-- 1. 현재 역할 정책의 출처 확인
-- ============================================================

\echo '=== 현재 서비스 개념 뷰 정의 ==='

SELECT pg_get_viewdef(
    'serving_v1.concept'::regclass,
    true
);


\echo '=== 개념 역할 카탈로그 뷰 정의 ==='

SELECT pg_get_viewdef(
    'dictionary_v2.v_concept_role_catalogue_v1'::regclass,
    true
);


\echo '=== B03에 적용된 현재 개념 역할 및 버전 ==='

SELECT
    c.search_role,
    c.rule_version,
    COUNT(*) AS relations,
    COUNT(DISTINCT c.concept_id) AS concepts

FROM serving_integration_v1.topic_concept_link b

JOIN serving_v1.concept c
    ON c.concept_key = b.target_key

GROUP BY
    c.search_role,
    c.rule_version

ORDER BY 1, 2;


-- ============================================================
-- 2. 최신 역할 카탈로그와 일치하는지 검증
-- ============================================================

DO $$
DECLARE
    violations bigint;
BEGIN

    WITH target_concepts AS (

        SELECT DISTINCT concept_id

        FROM serving_integration_v1.topic_concept_link

    ),

    role_check AS (

        SELECT
            t.concept_id,

            COUNT(r.concept_id) AS role_rows,

            COUNT(*) FILTER (
                WHERE r.search_role = 'TOPIC'
            ) AS topic_rows

        FROM target_concepts t

        LEFT JOIN
            dictionary_v2.v_concept_role_catalogue_v1 r
            ON r.concept_id = t.concept_id

        GROUP BY t.concept_id

    )

    SELECT COUNT(*)
    INTO violations

    FROM role_check

    WHERE role_rows <> 1
       OR topic_rows <> 1;

    IF violations > 0 THEN

        RAISE EXCEPTION
            'Current role policy violations: %',
            violations;

    END IF;

    RAISE NOTICE
        'Role catalogue validation passed: 0 violations';

END $$;


-- ============================================================
-- 3. 작품별 확장 개념 뷰 보완
--
-- 기존 컬럼 유지
-- 중복 여부를 나타내는 컬럼만 추가
-- ============================================================

CREATE OR REPLACE VIEW
serving_integration_v1.topic_concept_membership AS

WITH memberships AS MATERIALIZED (

    SELECT
        content_id,
        content_type,

        'content:' || content_id::text
            AS source_key,

        target_key,

        concept_id,
        concept_label,

        COUNT(*) AS evidence_count,

        COUNT(DISTINCT topic_id)
            AS supporting_topic_count,

        ARRAY_AGG(
            DISTINCT topic_id
            ORDER BY topic_id
        ) AS supporting_topic_ids,

        'TOPIC_CONCEPT_LINKING'::text
            AS integration_source,

        integration_policy_version

    FROM serving_integration_v1.topic_concept_link

    WHERE integration_traversal_eligible IS TRUE

    GROUP BY
        content_id,
        content_type,
        target_key,
        concept_id,
        concept_label,
        integration_policy_version

),

existing AS MATERIALIZED (

    SELECT
        cc.content_id,
        cc.target_key,

        BOOL_OR(
            cc.traversal_eligible IS TRUE
        ) AS traversable

    FROM serving_v1.content_concept cc

    GROUP BY
        cc.content_id,
        cc.target_key

)

SELECT
    m.*,

    (e.content_id IS NOT NULL)
        AS already_in_content_concept,

    COALESCE(e.traversable, false)
        AS already_in_traversable_concept,

    (e.content_id IS NULL)
        AS is_new_membership,

    NOT COALESCE(e.traversable, false)
        AS is_new_traversable_membership

FROM memberships m

LEFT JOIN existing e
    ON e.content_id = m.content_id
   AND e.target_key = m.target_key;


-- ============================================================
-- 4. 중복 현황 확인
-- ============================================================

\echo '=== 기존 개념과의 중복 현황 ==='

SELECT
    content_type,

    COUNT(*) AS memberships,

    COUNT(*) FILTER (
        WHERE already_in_content_concept
    ) AS existing_overlap,

    COUNT(*) FILTER (
        WHERE already_in_traversable_concept
    ) AS traversable_overlap,

    COUNT(*) FILTER (
        WHERE already_in_content_concept
          AND NOT already_in_traversable_concept
    ) AS blocked_overlap,

    COUNT(*) FILTER (
        WHERE is_new_membership
    ) AS new_memberships,

    COUNT(*) FILTER (
        WHERE is_new_traversable_membership
    ) AS new_traversable_memberships

FROM serving_integration_v1.topic_concept_membership

GROUP BY content_type

ORDER BY content_type;


-- ============================================================
-- 5. 실제 중복 작품 확인
-- ============================================================

\echo '=== 기존 개념과 중복된 실제 작품 ==='

SELECT
    c.title,
    m.content_id,
    m.content_type,
    m.concept_label,
    m.already_in_content_concept,
    m.already_in_traversable_concept,
    m.supporting_topic_ids

FROM serving_integration_v1.topic_concept_membership m

JOIN serving_v1.content c
    ON c.content_id = m.content_id

WHERE m.already_in_content_concept IS TRUE

ORDER BY
    m.content_id,
    m.concept_id

LIMIT 50;


-- ============================================================
-- 6. 중복 제거 및 정책 무결성 검증
-- ============================================================

DO $$
DECLARE
    relation_count bigint;
    membership_count bigint;
    evidence_count_sum bigint;
    violations bigint;
BEGIN

    SELECT COUNT(*)
    INTO relation_count
    FROM serving_integration_v1.topic_concept_link;

    SELECT
        COUNT(*),
        COALESCE(SUM(evidence_count), 0)

    INTO
        membership_count,
        evidence_count_sum

    FROM serving_integration_v1.topic_concept_membership;

    IF relation_count <> evidence_count_sum THEN

        RAISE EXCEPTION
            'Original evidence count mismatch';

    END IF;

    SELECT COUNT(*)
    INTO violations

    FROM (

        SELECT content_id, concept_id

        FROM
            serving_integration_v1.topic_concept_membership

        GROUP BY content_id, concept_id

        HAVING COUNT(*) > 1

    ) d;

    IF violations > 0 THEN

        RAISE EXCEPTION
            'Duplicate memberships: %',
            violations;

    END IF;

    SELECT COUNT(*)
    INTO violations

    FROM serving_integration_v1.topic_concept_membership

    WHERE
        is_new_membership
            = already_in_content_concept

        OR is_new_traversable_membership
            = already_in_traversable_concept

        OR (
            already_in_traversable_concept
            AND NOT already_in_content_concept
        );

    IF violations > 0 THEN

        RAISE EXCEPTION
            'Overlap flag violations: %',
            violations;

    END IF;

    RAISE NOTICE
        'Original relations: %',
        relation_count;

    RAISE NOTICE
        'Unique memberships: %',
        membership_count;

    RAISE NOTICE
        'Integrity validation passed';

END $$;

COMMIT;