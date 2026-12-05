BEGIN;

SET LOCAL statement_timeout = '120s';

\pset pager off
\timing on


CREATE VIEW serving_integration_v1.content_entity_v2 AS

WITH mapped_persons AS (

    SELECT DISTINCT entity_id

    FROM public.screen_person_identity_map

    WHERE NULLIF(BTRIM(kmdb_person_id), '') IS NOT NULL
       OR NULLIF(BTRIM(tmdb_person_id), '') IS NOT NULL

),

-- 앞서 검토한 기존 원작 출판본 및 각색 도서
-- 신규 도서에 자동으로 확대 적용하지 않음

reviewed_existing_books AS (

    SELECT
        v.work_id,
        UNNEST(v.content_ids) AS content_id

    FROM (

        VALUES

        (54807, ARRAY[107773]::bigint[]),

        (54835, ARRAY[111450]::bigint[]),

        (54843, ARRAY[
            106869, 106870, 106871,
            106876, 106877, 106878
        ]::bigint[]),

        (54846, ARRAY[109538]::bigint[]),

        (54968, ARRAY[
            108323, 108324, 108325, 108328,
            108330, 108332, 108334, 108335,
            108898, 108904,
            109226, 109227, 109235, 109236,
            109244, 109245
        ]::bigint[]),

        (54969, ARRAY[115714]::bigint[]),

        (54971, ARRAY[106456]::bigint[])

    ) AS v(work_id, content_ids)

),

-- 기존 도서 관계도 원작자와 도서 저자 교차 확인

approved_existing_books AS (

    SELECT DISTINCT

        b.work_id,
        b.content_id

    FROM reviewed_existing_books b

    JOIN serving_v1.entity_relation r

      ON r.canonical_from_entity_id = b.work_id

     AND r.relation_type = 'WRITTEN_BY'

    JOIN serving_v1.entity p

      ON p.entity_id = r.canonical_to_entity_id

    JOIN serving_v1.content_author a

      ON a.content_id = b.content_id

     AND a.author_role IN (
         'author',
         'original_author',
         'comic_creator'
     )

    WHERE LOWER(
        REGEXP_REPLACE(
            p.entity_name,
            '[[:space:]]+',
            '',
            'g'
        )
    ) = LOWER(
        REGEXP_REPLACE(
            a.author_name,
            '[[:space:]]+',
            '',
            'g'
        )
    )

    AND NULLIF(BTRIM(p.entity_name), '') IS NOT NULL

),

existing_relations AS (

    SELECT

        e.source_key,
        e.target_key,

        e.content_id,
        e.content_type,
        e.title,

        e.canonical_entity_id,
        e.entity_name,
        e.entity_type,

        e.relation_type,

        e.status,
        e.status_origin,

        e.fact_status,
        e.evidence_status,
        e.relation_basis,

        e.score,
        e.source_layer,
        e.rule_version,
        e.evidence,

        e.next_hop_eligible,
        e.traversal_eligible,

        CASE

            WHEN e.traversal_eligible
                THEN 'PRESERVE_EXISTING_TRAVERSAL'

            WHEN e.entity_type = 'PERSON'

             AND e.relation_type IN (
                 'DIRECTOR',
                 'SCREENWRITER'
             )

             AND e.relation_basis = 'source_fact'

             AND m.entity_id IS NOT NULL

                THEN 'SOURCE_ID_CREATOR'

            WHEN e.content_type = 'book'

             AND e.relation_type IN (
                 'REPRESENTS_WORK',
                 'BASED_ON'
             )

             AND b.content_id IS NOT NULL

                THEN 'CURATED_EXISTING_BOOK'

            WHEN e.relation_type = 'CAST'
                THEN 'DEFER_CAST_WEIGHTING'

            WHEN e.relation_type = 'GENRE'
                THEN 'FILTER_ONLY'

            ELSE 'PRESERVE_INACTIVE'

        END AS exploration_policy

    FROM serving_v1.content_entity e

    LEFT JOIN mapped_persons m
      ON m.entity_id = e.entity_id

    LEFT JOIN approved_existing_books b

      ON b.work_id = e.canonical_entity_id

     AND b.content_id = e.content_id

),

existing_with_policy AS (

    SELECT

        *,

        exploration_policy IN (

            'PRESERVE_EXISTING_TRAVERSAL',
            'SOURCE_ID_CREATOR',
            'CURATED_EXISTING_BOOK'

        ) AS explicit_exploration_eligible

    FROM existing_relations

),

new_relations AS (

    SELECT

        c.content_key AS source_key,

        e.entity_key AS target_key,

        r.content_id,

        c.content_type::text,

        c.title,

        r.work_id AS canonical_entity_id,

        e.entity_name,

        e.entity_type::text,

        r.relation_type,

        'proposed'::text AS status,

        'original_book_review_v1'::text
            AS status_origin,

        'proposed'::text AS fact_status,

        'unchecked'::text AS evidence_status,

        'semantic_inference'::text
            AS relation_basis,

        NULL::double precision AS score,

        'original_book_integration'::text
            AS source_layer,

        r.policy_version AS rule_version,

        TO_JSONB(r) AS evidence,

        false AS next_hop_eligible,

        false AS traversal_eligible,

        r.review_status AS exploration_policy,

        r.explicit_exploration_eligible

    FROM serving_integration_v1.original_book_review_v1 r

    JOIN serving_v1.content c
      ON c.content_id = r.content_id

    JOIN serving_v1.entity e
      ON e.entity_id = r.work_id

),

combined AS (

    SELECT * FROM existing_with_policy

    UNION ALL

    SELECT * FROM new_relations

)

SELECT

    *,

    false AS general_semantic_eligible,

    explicit_exploration_eligible
        AS graph_export_eligible,

    false AS service_activated,

    'entity-serving-integration-v2'::text
        AS integration_policy_version

FROM combined;


-- 그래프 적재 시 동일 관계 중복 방지
-- 원본 근거는 content_entity_v2에 그대로 보존

CREATE VIEW serving_integration_v1.content_entity_pair_v2 AS

SELECT

    source_key,
    target_key,

    content_id,
    content_type,
    canonical_entity_id,

    relation_type,

    MIN(title) AS title,

    MIN(entity_name) AS entity_name,

    MIN(entity_type) AS entity_type,

    COUNT(*) AS evidence_count,

    ARRAY_AGG(DISTINCT exploration_policy)
        AS exploration_policies,

    ARRAY_AGG(DISTINCT source_layer)
        AS source_layers,

    BOOL_OR(traversal_eligible)
        AS traversal_eligible,

    BOOL_OR(explicit_exploration_eligible)
        AS explicit_exploration_eligible,

    BOOL_OR(general_semantic_eligible)
        AS general_semantic_eligible,

    BOOL_OR(graph_export_eligible)
        AS graph_export_eligible,

    false AS service_activated

FROM serving_integration_v1.content_entity_v2

GROUP BY

    source_key,
    target_key,
    content_id,
    content_type,
    canonical_entity_id,
    relation_type;


\echo '=== 1. 통합 관계 현황 ==='

SELECT

    COUNT(*) AS total_relations,

    COUNT(*) FILTER (
        WHERE traversal_eligible
    ) AS legacy_traversal,

    COUNT(*) FILTER (
        WHERE explicit_exploration_eligible
    ) AS explicit_exploration,

    COUNT(*) FILTER (
        WHERE general_semantic_eligible
    ) AS general_semantic,

    COUNT(*) FILTER (
        WHERE graph_export_eligible
    ) AS graph_export,

    COUNT(*) FILTER (
        WHERE service_activated
    ) AS activated

FROM serving_integration_v1.content_entity_v2;


\echo '=== 2. 활용 정책별 분포 ==='

SELECT

    exploration_policy,

    COUNT(*) AS relations,

    COUNT(*) FILTER (
        WHERE explicit_exploration_eligible
    ) AS explicit_allowed

FROM serving_integration_v1.content_entity_v2

GROUP BY exploration_policy

ORDER BY relations DESC;


\echo '=== 3. 관계 유형별 탐색 허용 ==='

SELECT

    relation_type,

    COUNT(*) AS relations,

    COUNT(*) FILTER (
        WHERE explicit_exploration_eligible
    ) AS explicit_allowed

FROM serving_integration_v1.content_entity_pair_v2

GROUP BY relation_type

ORDER BY relations DESC;


\echo '=== 4. 매체 간 원작 탐색 가능 범위 ==='

WITH work_groups AS (

    SELECT

        canonical_entity_id,

        BOOL_OR(
            content_type IN ('movie', 'tv')

            AND relation_type = 'ORIGINAL_STORY'

            AND explicit_exploration_eligible

        ) AS has_screen,

        COUNT(DISTINCT content_id) FILTER (

            WHERE content_type = 'book'

              AND explicit_exploration_eligible

        ) AS linked_books

    FROM serving_integration_v1.content_entity_pair_v2

    WHERE entity_type = 'WORK'

    GROUP BY canonical_entity_id

)

SELECT

    COUNT(*) FILTER (

        WHERE has_screen
          AND linked_books > 0

    ) AS explorable_cross_media_works,

    SUM(linked_books) FILTER (
        WHERE has_screen
    ) AS explorable_book_links

FROM work_groups;


\echo '=== 5. 통합 무결성 검사 ==='

DO $$
DECLARE

    result RECORD;

BEGIN

    SELECT

        COUNT(*) AS total,

        COUNT(*) FILTER (
            WHERE traversal_eligible
        ) AS legacy,

        COUNT(*) FILTER (
            WHERE explicit_exploration_eligible
        ) AS explicit_count,

        COUNT(*) FILTER (
            WHERE exploration_policy =
                  'SOURCE_ID_CREATOR'
        ) AS creators,

        COUNT(*) FILTER (
            WHERE exploration_policy =
                  'CURATED_EXISTING_BOOK'
        ) AS existing_books,

        COUNT(*) FILTER (
            WHERE exploration_policy =
                  'CURATED_MATCH'
        ) AS new_books,

        COUNT(*) FILTER (
            WHERE general_semantic_eligible
               OR service_activated
        ) AS unintended_activation,

        COUNT(*) FILTER (
            WHERE relation_type IN (
                'CAST',
                'SAME_SERIES'
            )
            AND explicit_exploration_eligible
        ) AS unexpected_allowed

    INTO result

    FROM serving_integration_v1.content_entity_v2;

    IF result.total <> 299713
       OR result.legacy <> 139
       OR result.creators <> 57272
       OR result.existing_books <> 27
       OR result.new_books <> 12
       OR result.explicit_count <> 57450
       OR result.unintended_activation <> 0
       OR result.unexpected_allowed <> 0

    THEN

        RAISE EXCEPTION
            'Entity integration validation failed: %',
            result;

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1.content_entity_v2 r

        LEFT JOIN serving_v1.content c

          ON c.content_id = r.content_id
         AND c.content_key = r.source_key

        LEFT JOIN serving_v1.entity e

          ON e.entity_id = r.canonical_entity_id
         AND e.entity_key = r.target_key

        WHERE c.content_id IS NULL
           OR e.entity_id IS NULL

    ) THEN

        RAISE EXCEPTION
            'Missing or inconsistent graph endpoint';

    END IF;

    RAISE NOTICE
        'Entity integration validation passed';

END $$;


COMMIT;