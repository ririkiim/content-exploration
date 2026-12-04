\set ON_ERROR_STOP on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SELECT pg_advisory_xact_lock(
    hashtext('build_temporal_roles_v3')
);

-- ==========================================
-- 1. 사전 조건 확인
-- ==========================================

DO $$
BEGIN
    IF to_regclass('dictionary_v2.era_build_v1') IS NULL THEN
        RAISE EXCEPTION 'STEP 06 실제 적재 필요';
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM dictionary_v2.era_build_v1
        WHERE build_id = '20261127T095456Z_b8187880'
          AND policy_version = 'era-dictionary-v1.2'
    ) THEN
        RAISE EXCEPTION '시대 사전 구축 버전 불일치';
    END IF;

    IF (SELECT COUNT(*) FROM dictionary_v2.concept_role_v2)
        <> 19443 THEN
        RAISE EXCEPTION '기존 개념 수 불일치';
    END IF;

    IF (SELECT COUNT(*) FROM dictionary_v2.concept_relation_v2)
        <> 40640 THEN
        RAISE EXCEPTION '기존 관계 수 불일치';
    END IF;
END $$;


-- ==========================================
-- 2. 역할 변경 목록 보존
-- ==========================================

CREATE TABLE dictionary_v2.concept_role_changes_v3 AS

SELECT
    b.build_id,
    j.value ->> 'concept_id' AS concept_id,
    j.value ->> 'concept_label' AS concept_label,
    j.value ->> 'old_role' AS old_role,
    j.value ->> 'new_role' AS new_role,
    j.value ->> 'era_code' AS era_code,
    j.value ->> 'reason' AS reason,
    j.value AS payload

FROM dictionary_v2.era_build_v1 b

CROSS JOIN LATERAL
    jsonb_array_elements(b.role_changes) j(value)

WHERE b.build_id = '20261127T095456Z_b8187880';


ALTER TABLE dictionary_v2.concept_role_changes_v3
    ADD PRIMARY KEY (concept_id);


DO $$
BEGIN
    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept_role_changes_v3
    ) <> 71 THEN
        RAISE EXCEPTION '역할 변경 수 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM dictionary_v2.concept_role_changes_v3 c

        LEFT JOIN dictionary_v2.concept_role_v2 r
            USING (concept_id)

        LEFT JOIN dictionary_v2.concept_era_v1 m
            USING (concept_id)

        LEFT JOIN dictionary_v2.era_node_v1 e
            ON e.era_code = m.era_code

        WHERE c.old_role IS DISTINCT FROM 'TOPIC'
           OR c.new_role IS DISTINCT FROM 'SETTING'
           OR r.search_role IS DISTINCT FROM 'TOPIC'
           OR m.era_code IS DISTINCT FROM c.era_code
           OR e.era_kind IS NULL
           OR e.era_kind = 'EVENT'
    ) THEN
        RAISE EXCEPTION '잘못된 역할 변경 후보';
    END IF;
END $$;


-- ==========================================
-- 3. 역할 v3 생성
-- ==========================================

CREATE TABLE dictionary_v2.concept_role_v3
    (LIKE dictionary_v2.concept_role_v2 INCLUDING ALL);

INSERT INTO dictionary_v2.concept_role_v3
SELECT *
FROM dictionary_v2.concept_role_v2;


UPDATE dictionary_v2.concept_role_v3 r
SET
    search_role = 'SETTING',
    role_basis = 'ERA_DICTIONARY',
    matched_rule = c.reason,
    rule_version = 'era-role-v3',
    created_at = now()

FROM dictionary_v2.concept_role_changes_v3 c

WHERE r.concept_id = c.concept_id;


COMMENT ON TABLE dictionary_v2.concept_role_v3 IS
    'Base: concept_role_v2; era build: 20261127T095456Z_b8187880';


-- ==========================================
-- 4. 관계 v3 생성
-- ==========================================

CREATE TABLE dictionary_v2.concept_relation_v3
    (LIKE dictionary_v2.concept_relation_v2 INCLUDING ALL);

INSERT INTO dictionary_v2.concept_relation_v3
SELECT *
FROM dictionary_v2.concept_relation_v2;


UPDATE dictionary_v2.concept_relation_v3 r

SET
    role_a = a.search_role,
    role_b = b.search_role,

    role_group = CASE

        WHEN r.role_group IN (
            'TOPIC_TOPIC',
            'SETTING_TOPIC',
            'SETTING_SETTING'
        )
        THEN CASE

            WHEN a.search_role = 'SETTING'
             AND b.search_role = 'SETTING'
                THEN 'SETTING_SETTING'

            WHEN a.search_role = 'SETTING'
              OR b.search_role = 'SETTING'
                THEN 'SETTING_TOPIC'

            ELSE 'TOPIC_TOPIC'

        END

        ELSE r.role_group

    END

FROM dictionary_v2.concept_role_v3 a,
     dictionary_v2.concept_role_v3 b

WHERE a.concept_id = r.concept_a
  AND b.concept_id = r.concept_b

  AND (
      r.role_a IS DISTINCT FROM a.search_role
      OR r.role_b IS DISTINCT FROM b.search_role
  );


COMMENT ON TABLE dictionary_v2.concept_relation_v3 IS
    'Base: concept_relation_v2; role metadata updated to v3';


-- ==========================================
-- 5. 시대 포함 관계
-- ==========================================

CREATE VIEW dictionary_v2.era_temporal_within_v1 AS

-- 명시적인 상위 시대
SELECT
    era_code AS child_era_code,
    parent_era_code AS parent_era_code,
    'EXPLICIT_PARENT'::text AS relation_basis

FROM dictionary_v2.era_node_v1
WHERE parent_era_code IS NOT NULL

UNION

-- 숫자로 확정된 범위의 포함 관계
SELECT
    a.era_code,
    b.era_code,
    'NUMERIC_CONTAINMENT'::text

FROM dictionary_v2.era_node_v1 a
JOIN dictionary_v2.era_node_v1 b
    ON a.era_code <> b.era_code

WHERE a.precision IN ('YEAR', 'DECADE', 'CENTURY')
  AND b.precision IN ('YEAR', 'DECADE', 'CENTURY')

  AND a.start_year >= b.start_year
  AND a.end_year_exclusive <= b.end_year_exclusive

  AND (
      a.start_year > b.start_year
      OR a.end_year_exclusive < b.end_year_exclusive
  );


-- ==========================================
-- 6. 기존 시대 관계의 정합성 분류
-- ==========================================

CREATE VIEW dictionary_v2.concept_temporal_relation_v1 AS

WITH RECURSIVE hierarchy AS (

    SELECT
        child_era_code,
        parent_era_code

    FROM dictionary_v2.era_temporal_within_v1

    UNION

    SELECT
        h.child_era_code,
        p.parent_era_code

    FROM hierarchy h

    JOIN dictionary_v2.era_temporal_within_v1 p
        ON h.parent_era_code = p.child_era_code

),

classified AS (

    SELECT
        r.concept_a,
        r.concept_b,
        r.rule_id,
        r.weight,
        r.usage_scope,

        a.era_code AS era_a,
        b.era_code AS era_b,

        CASE

            WHEN a.era_code IS NULL
              OR b.era_code IS NULL
                THEN 'UNRESOLVED'

            WHEN a.mapping_status = 'PROVISIONAL_SCOPE_RELATED'
              OR b.mapping_status = 'PROVISIONAL_SCOPE_RELATED'
                THEN 'SCOPE_RELATED'

            WHEN a.era_code = b.era_code
                THEN 'SAME_ERA_CODE'

            WHEN EXISTS (
                SELECT 1
                FROM hierarchy h
                WHERE h.child_era_code = a.era_code
                  AND h.parent_era_code = b.era_code
            )
                THEN 'A_WITHIN_B'

            WHEN EXISTS (
                SELECT 1
                FROM hierarchy h
                WHERE h.child_era_code = b.era_code
                  AND h.parent_era_code = a.era_code
            )
                THEN 'B_WITHIN_A'

            WHEN ea.precision IN ('YEAR', 'DECADE', 'CENTURY')
             AND eb.precision IN ('YEAR', 'DECADE', 'CENTURY')

            THEN CASE

                WHEN ea.end_year_exclusive <= eb.start_year
                  OR eb.end_year_exclusive <= ea.start_year
                    THEN 'DISJOINT'

                WHEN ea.start_year = eb.start_year
                 AND ea.end_year_exclusive = eb.end_year_exclusive
                    THEN 'SAME_NUMERIC_RANGE'

                ELSE 'OVERLAP'

            END

            ELSE 'UNRESOLVED'

        END AS temporal_relation

    FROM dictionary_v2.concept_relation_v3 r

    LEFT JOIN dictionary_v2.concept_era_v1 a
        ON r.concept_a = a.concept_id

    LEFT JOIN dictionary_v2.concept_era_v1 b
        ON r.concept_b = b.concept_id

    LEFT JOIN dictionary_v2.era_node_v1 ea
        ON a.era_code = ea.era_code

    LEFT JOIN dictionary_v2.era_node_v1 eb
        ON b.era_code = eb.era_code

    WHERE r.role_a = 'SETTING'
      AND r.role_b = 'SETTING'

)

SELECT
    *,

    (
        temporal_relation = 'DISJOINT'
    ) AS block_direct_temporal_hop,

    (
        usage_scope = 'GENERAL'
        AND temporal_relation IN (
            'SAME_ERA_CODE',
            'SAME_NUMERIC_RANGE',
            'A_WITHIN_B',
            'B_WITHIN_A'
        )
    ) AS temporal_traversal_eligible

FROM classified;


-- ==========================================
-- 7. 최종 정합성 검증
-- ==========================================

DO $$
BEGIN

    -- 전체 개념 보존
    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept_role_v3
    ) <> 19443 THEN
        RAISE EXCEPTION 'v3 전체 개념 수 불일치';
    END IF;

    -- 정확히 71개만 역할 변경
    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept_role_v2 a
        JOIN dictionary_v2.concept_role_v3 b
            USING (concept_id)
        WHERE a.search_role IS DISTINCT FROM b.search_role
    ) <> 71 THEN
        RAISE EXCEPTION '역할 변경 수 불일치';
    END IF;

    -- 기존 SETTING 유지
    IF EXISTS (
        SELECT 1
        FROM dictionary_v2.concept_role_v2 a
        JOIN dictionary_v2.concept_role_v3 b
            USING (concept_id)
        WHERE a.search_role = 'SETTING'
          AND b.search_role <> 'SETTING'
    ) THEN
        RAISE EXCEPTION '기존 SETTING 변경 감지';
    END IF;

    -- SETTING 최종 수
    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept_role_v3
        WHERE search_role = 'SETTING'
    ) <> 129 THEN
        RAISE EXCEPTION 'SETTING 수 불일치';
    END IF;

    -- 관계 개수 유지
    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept_relation_v3
    ) <> 40640 THEN
        RAISE EXCEPTION '관계 수 불일치';
    END IF;

    -- 역할 관련 컬럼 이외 변경 금지
    IF EXISTS (
        SELECT 1
        FROM dictionary_v2.concept_relation_v2 a

        FULL JOIN dictionary_v2.concept_relation_v3 b
            USING (concept_a, concept_b)

        WHERE
            (
                to_jsonb(a)
                - ARRAY['role_a', 'role_b', 'role_group']
            )
            IS DISTINCT FROM
            (
                to_jsonb(b)
                - ARRAY['role_a', 'role_b', 'role_group']
            )
    ) THEN
        RAISE EXCEPTION '기존 관계 데이터 변경 감지';
    END IF;

    -- B03 역할 버전 유지
    IF NOT EXISTS (
        SELECT 1
        FROM enrichment.concept_link_policy
        WHERE policy_id = 3
          AND role_version = 'v2'
    ) THEN
        RAISE EXCEPTION 'B03 정책 버전 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM enrichment.concept_link_decision
        WHERE policy_id = 3
          AND status = 'ACCEPTED'
    ) <> 4350 THEN
        RAISE EXCEPTION 'B03 채택 수 불일치';
    END IF;

    -- B03 영향 관계 재확인
    IF EXISTS (
        SELECT 1
        FROM enrichment.concept_link_decision d

        JOIN enrichment.topic_concept_candidate c
            USING (candidate_id)

        JOIN dictionary_v2.concept_role_changes_v3 r
            USING (concept_id)

        WHERE d.policy_id = 3
          AND d.status = 'ACCEPTED'
    ) THEN
        RAISE EXCEPTION 'B03 영향 관계 발견';
    END IF;

    RAISE NOTICE '최종 정합성 검증 PASS';

END $$;


-- ==========================================
-- 8. 결과 출력
-- ==========================================

\echo '=== v3 역할 분포 ==='

SELECT search_role, COUNT(*)
FROM dictionary_v2.concept_role_v3
GROUP BY 1
ORDER BY 1;


\echo '=== 관계 역할 변경 ==='

SELECT
    COUNT(*) FILTER (
        WHERE a.role_a IS DISTINCT FROM b.role_a
           OR a.role_b IS DISTINCT FROM b.role_b
    ) AS endpoint_role_changed,

    COUNT(*) FILTER (
        WHERE a.role_group IS DISTINCT FROM b.role_group
    ) AS role_group_changed,

    COUNT(*) FILTER (
        WHERE a.usage_scope IS DISTINCT FROM b.usage_scope
    ) AS usage_scope_changed,

    COUNT(*) FILTER (
        WHERE a.weight IS DISTINCT FROM b.weight
    ) AS weight_changed

FROM dictionary_v2.concept_relation_v2 a
JOIN dictionary_v2.concept_relation_v3 b
    USING (concept_a, concept_b);


\echo '=== 시대 포함 관계 ==='

SELECT relation_basis, COUNT(*)
FROM dictionary_v2.era_temporal_within_v1
GROUP BY 1
ORDER BY 1;


\echo '=== 기존 시대 관계 분류 ==='

SELECT temporal_relation, COUNT(*)
FROM dictionary_v2.concept_temporal_relation_v1
GROUP BY 1
ORDER BY 1;


\echo '=== 숫자 시대 불일치 예시 ==='

SELECT
    a.concept_label AS term_a,
    b.concept_label AS term_b,
    r.temporal_relation

FROM dictionary_v2.concept_temporal_relation_v1 r

JOIN dictionary_v2.concept a
    ON r.concept_a = a.concept_id

JOIN dictionary_v2.concept b
    ON r.concept_b = b.concept_id

WHERE r.block_direct_temporal_hop

LIMIT 20;


-- ==========================================
-- 9. COMMIT 또는 ROLLBACK
-- ==========================================

\if :apply

    COMMIT;
    \echo '[COMMIT 완료] 역할 및 관계 v3 생성'

\else

    ROLLBACK;
    \echo '[DRY RUN 완료] 영구 DB 변경 없음'

\endif