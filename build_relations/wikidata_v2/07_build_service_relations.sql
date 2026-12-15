\set ON_ERROR_STOP on

BEGIN ISOLATION LEVEL REPEATABLE READ;

-- 1. 기존 관계 + Wikidata 근거 + 시대 정보

CREATE VIEW dictionary_v2.concept_relation_service_v1 AS

WITH wd AS (
    SELECT
        concept_a,
        concept_b,
        COUNT(*) AS evidence_count,
        ARRAY_AGG(DISTINCT from_qid) AS shared_qids

    FROM dictionary_v2.pair_evidence_wikidata

    WHERE evidence_kind = 'SHARED_QID'
      AND mapping_level_a = 'CANDIDATE'
      AND mapping_level_b = 'CANDIDATE'

    GROUP BY concept_a, concept_b
)

SELECT
    r.*,

    COALESCE(w.evidence_count, 0)
        AS wikidata_evidence_count,

    COALESCE(w.shared_qids, ARRAY[]::text[])
        AS wikidata_shared_qids,

    CASE
        WHEN w.evidence_count > 0
            THEN 'CANDIDATE_SUPPORT'
        ELSE 'NONE'
    END AS wikidata_support_status,

    t.temporal_relation,

    COALESCE(t.block_direct_temporal_hop, false)
        AS block_direct_temporal_hop,

    COALESCE(t.temporal_traversal_eligible, false)
        AS temporal_traversal_eligible,

    CASE
        WHEN r.usage_scope <> 'GENERAL'
            THEN false

        WHEN r.role_a = 'SETTING'
         AND r.role_b = 'SETTING'
            THEN COALESCE(
                t.temporal_traversal_eligible, false
            )

        ELSE true
    END AS general_traversal_eligible

FROM dictionary_v2.concept_relation_v3 r

LEFT JOIN wd w
    USING (concept_a, concept_b)

LEFT JOIN dictionary_v2.concept_temporal_relation_v1 t
    USING (concept_a, concept_b);


-- 2. 신규 Wikidata 후보 조회

CREATE VIEW dictionary_v2.wikidata_new_candidate_v1 AS

SELECT
    w.*,
    false AS relation_accepted,
    false AS service_eligible

FROM dictionary_v2.wikidata_graph_seed_pair_v1 w

LEFT JOIN dictionary_v2.concept_relation_v3 r
    USING (concept_a, concept_b)

WHERE w.evidence_registered
  AND r.concept_a IS NULL;


-- 3. 검증

DO $$
BEGIN

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept_relation_service_v1
    ) <> 40640 THEN
        RAISE EXCEPTION '전체 관계 수 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.concept_relation_service_v1
        WHERE wikidata_evidence_count > 0
    ) <> 57 THEN
        RAISE EXCEPTION 'Wikidata 보강 관계 수 불일치';
    END IF;

    IF (
        SELECT COUNT(*)
        FROM dictionary_v2.wikidata_new_candidate_v1
    ) <> 7 THEN
        RAISE EXCEPTION '신규 후보 수 불일치';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM dictionary_v2.concept_relation_service_v1
        WHERE temporal_relation = 'DISJOINT'
          AND general_traversal_eligible
    ) THEN
        RAISE EXCEPTION '시대 불일치 관계 통과';
    END IF;

    RAISE NOTICE '서비스 관계 검증 PASS';

END $$;


-- 4. 결과 집계

\echo '=== 전체 서비스 관계 ==='

SELECT
    COUNT(*) AS total_relations,

    COUNT(*) FILTER (
        WHERE general_traversal_eligible
    ) AS general_traversal,

    COUNT(*) FILTER (
        WHERE temporal_traversal_eligible
    ) AS temporal_traversal,

    COUNT(*) FILTER (
        WHERE usage_scope = 'GENERAL'
          AND NOT general_traversal_eligible
    ) AS temporal_held,

    COUNT(*) FILTER (
        WHERE wikidata_evidence_count > 0
    ) AS wikidata_supported

FROM dictionary_v2.concept_relation_service_v1;


\echo '=== 신규 Wikidata 후보 ==='

SELECT
    w.payload ->> 'surface_a' AS term_a,
    w.payload ->> 'surface_b' AS term_b,
    w.qid,
    w.service_eligible

FROM dictionary_v2.wikidata_new_candidate_v1 w;


\if :apply
    COMMIT;
    \echo '[COMMIT 완료] 서비스 관계 조회 뷰 생성'
\else
    ROLLBACK;
    \echo '[DRY RUN 완료]'
\endif