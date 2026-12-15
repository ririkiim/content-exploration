
\timing on

BEGIN ISOLATION LEVEL REPEATABLE READ;

SET LOCAL statement_timeout = '300s';
SET LOCAL lock_timeout = '10s';
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '64MB';


DO $$
BEGIN
    IF to_regclass(
        'serving_integration_v1.topic_concept_link_p8_snapshot'
    ) IS NOT NULL
    OR pg_get_viewdef(
        'serving_v1.topic_concept'::regclass, true
    ) LIKE '%policy_id = 8%'
    THEN
        RAISE EXCEPTION 'Policy 8 already connected';
    END IF;
END $$;

\echo === 1. 기존 서비스 관계 보관 ===

CREATE TEMP TABLE before_edges AS
SELECT
    edge_group,
    source_key,
    target_key,
    general_semantic_eligible AS semantic
FROM serving_v2.edge
WHERE edge_group IN (
    'CONTENT_CONCEPT',
    'TOPIC_CONCEPT'
);

CREATE INDEX ON before_edges(
    edge_group, source_key, target_key
);

ANALYZE before_edges;

SELECT edge_group, count(*)
FROM before_edges
GROUP BY edge_group;

\echo === 2. Policy 8 연결 ===

DO $$
DECLARE
    definition text;
    condition text :=
        'd.policy_id = 3 AND d.evidence_run_id = 2';
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM enrichment.concept_link_policy
        WHERE policy_id = 8
          AND parent_policy_id = 5
          AND policy_version =
              'b03-cumulative-access-aligned-v1-policy5'
    ) THEN
        RAISE EXCEPTION 'Policy mismatch';
    END IF;

    definition := pg_get_viewdef(
        'serving_v1.topic_concept'::regclass,
        true
    );

    IF strpos(definition, condition) = 0 THEN
        RAISE EXCEPTION 'Original view mismatch';
    END IF;

    EXECUTE
        'CREATE OR REPLACE VIEW serving_v1.topic_concept AS '
        || replace(
            definition,
            condition,
            'd.policy_id = 8'
        );
END $$;

CREATE TEMP TABLE b03_raw AS
SELECT *
FROM serving_v1.topic_concept;

CREATE INDEX ON b03_raw(source_key);
ANALYZE b03_raw;

\echo === 3. 중간 데이터 물리화 ===

CREATE TEMP TABLE b03_topics AS
SELECT
    topic_key, content_key,
    content_id, content_type
FROM serving_v1.topic;

CREATE INDEX ON b03_topics(topic_key);
ANALYZE b03_topics;

CREATE TEMP TABLE b03_contents AS
SELECT DISTINCT content_id
FROM serving_v1.content;

CREATE UNIQUE INDEX ON b03_contents(content_id);
ANALYZE b03_contents;

CREATE TEMP TABLE b03_ct AS
SELECT DISTINCT
    source_key, target_key, content_id
FROM serving_v1.content_topic
WHERE traversal_eligible IS TRUE;

CREATE INDEX ON b03_ct(target_key, content_id);
ANALYZE b03_ct;

CREATE TEMP TABLE b03_nodes AS
SELECT
    native_id::text AS concept_id,
    node_key,
    display_label,
    properties->>'search_role' AS search_role
FROM serving_v2.node
WHERE node_type::text = 'CONCEPT';

CREATE UNIQUE INDEX ON b03_nodes(concept_id);
ANALYZE b03_nodes;

CREATE TEMP TABLE b03_mapping AS
SELECT concept_id, canonical_concept_id
FROM dictionary_quality_v1.active_mapping;

CREATE UNIQUE INDEX ON b03_mapping(concept_id);
ANALYZE b03_mapping;

CREATE TEMP TABLE b03_access AS
SELECT DISTINCT concept_id, action
FROM dictionary_quality_v1.active_access_policy;

CREATE INDEX ON b03_access(concept_id);
ANALYZE b03_access;

\echo === 4. 서비스 역할 및 접근 정책 적용 ===

CREATE TEMP TABLE b03_checked AS
SELECT
    b.*,
    t.content_id,
    t.content_type,
    n.concept_id AS canonical_concept_id,
    n.node_key AS canonical_target_key,
    n.display_label AS canonical_label,
    n.search_role,
    CASE
        WHEN t.topic_key IS NULL
            THEN 'MISSING_TOPIC'
        WHEN w.content_id IS NULL
            THEN 'MISSING_CONTENT'
        WHEN ct.target_key IS NULL
            THEN 'INELIGIBLE_CONTENT_TOPIC'
        WHEN n.concept_id IS NULL
            THEN 'MISSING_CONCEPT'
        WHEN EXISTS (
            SELECT 1
            FROM b03_access a
            WHERE a.concept_id IN (
                b.concept_id, n.concept_id
            )
              AND a.action = 'BLOCK'
        ) THEN 'BLOCK'
        WHEN n.search_role IS DISTINCT FROM 'TOPIC'
            THEN 'NON_TOPIC'
        WHEN EXISTS (
            SELECT 1
            FROM b03_access a
            WHERE a.concept_id = b.concept_id
              AND a.action = 'EXPLICIT_ONLY'
        ) AND NOT EXISTS (
            SELECT 1
            FROM b03_access a
            WHERE a.concept_id = n.concept_id
              AND a.action = 'EXPLICIT_ONLY'
        ) THEN 'ACCESS_MAPPING_MISMATCH'
        WHEN EXISTS (
            SELECT 1
            FROM b03_access a
            WHERE a.concept_id = n.concept_id
              AND a.action = 'EXPLICIT_ONLY'
        ) THEN 'EXPLICIT_ONLY'
        ELSE 'GENERAL'
    END AS service_class
FROM b03_raw b
LEFT JOIN b03_topics t
    ON t.topic_key = b.source_key
LEFT JOIN b03_contents w
    ON w.content_id = t.content_id
LEFT JOIN b03_ct ct
    ON ct.target_key = t.topic_key
   AND ct.source_key = t.content_key
   AND ct.content_id = t.content_id
LEFT JOIN b03_mapping m
    ON m.concept_id = b.concept_id
LEFT JOIN b03_nodes n
    ON n.concept_id = COALESCE(
        m.canonical_concept_id,
        b.concept_id
    );

DO $$
BEGIN
    IF (SELECT count(*) FROM b03_raw) <> 13306
       OR (SELECT count(*) FROM b03_checked) <> 13306
       OR (
           SELECT count(*) FROM b03_checked
           WHERE service_class = 'NON_TOPIC'
       ) <> 14
       OR (
           SELECT count(*) FROM b03_checked
           WHERE service_class = 'EXPLICIT_ONLY'
       ) <> 28
       OR EXISTS (
           SELECT 1 FROM b03_checked
           WHERE service_class NOT IN (
               'GENERAL', 'EXPLICIT_ONLY', 'NON_TOPIC'
           )
       )
    THEN
        RAISE EXCEPTION 'Unexpected service classification';
    END IF;
END $$;

\echo === 5. B03 서비스 스냅샷 생성 ===

CREATE TABLE
serving_integration_v1.topic_concept_link_p8_snapshot AS
SELECT *
FROM serving_integration_v1.topic_concept_link
WITH NO DATA;

INSERT INTO
serving_integration_v1.topic_concept_link_p8_snapshot
SELECT
    source_key,
    canonical_target_key,
    topic_id,
    canonical_concept_id,
    content_id,
    content_type,
    canonical_label,
    search_role,
    relation_type,
    status,
    status_origin,
    traversal_eligible,
    policy_is_active,
    true,
    'TOPIC_CONCEPT_LINKING',
    'topic-concept-integration-v2-policy8',
    policy_id,
    evidence_run_id,
    decision_id,
    candidate_id,
    rule_id,
    rule_version,
    snapshot_id,
    reason,
    evidence || jsonb_build_object(
        'original_concept_id', concept_id,
        'canonical_concept_id', canonical_concept_id,
        'service_class', service_class
    )
FROM b03_checked
WHERE service_class IN (
    'GENERAL', 'EXPLICIT_ONLY'
);

ALTER TABLE
serving_integration_v1.topic_concept_link_p8_snapshot
ADD PRIMARY KEY (topic_id, concept_id);

CREATE INDEX ON
serving_integration_v1.topic_concept_link_p8_snapshot
(content_id, concept_id);

ANALYZE
serving_integration_v1.topic_concept_link_p8_snapshot;

CREATE OR REPLACE VIEW
serving_integration_v1.topic_concept_link AS
SELECT *
FROM serving_integration_v1.topic_concept_link_p8_snapshot;

\echo === 6. 도서 BROAD 추천 제한 적용 ===

DO $$
DECLARE
    definition text;
    select_columns text;
BEGIN
    definition := regexp_replace(
        pg_get_viewdef(
            'serving_v2.edge_pre_review'::regclass,
            true
        ),
        ';[[:space:]]*$',
        ''
    );

    SELECT string_agg(
        CASE
            WHEN attname = 'usage_scope' THEN
                'CASE WHEN restriction.is_broad
                 THEN ''EVIDENCE''::text
                 ELSE e.usage_scope END AS usage_scope'

            WHEN attname = 'candidate_tier' THEN
                'CASE WHEN restriction.is_broad
                 THEN ''NONE''::text
                 ELSE e.candidate_tier END AS candidate_tier'

            WHEN attname = 'graph_export_eligible' THEN
                'CASE WHEN restriction.is_broad
                 THEN true ELSE e.graph_export_eligible
                 END AS graph_export_eligible'

            WHEN attname IN (
                'general_semantic_eligible',
                'explicit_exploration_eligible',
                'traversal_eligible',
                'next_hop_eligible',
                'filter_eligible',
                'rag_eligible'
            ) THEN format(
                'CASE WHEN restriction.is_broad
                 THEN false ELSE e.%1$I END AS %1$I',
                attname
            )

            ELSE format('e.%I', attname)
        END,
        ', ' ORDER BY attnum
    )
    INTO select_columns
    FROM pg_attribute
    WHERE attrelid =
        'serving_v2.edge_pre_review'::regclass
      AND attnum > 0
      AND NOT attisdropped;

    EXECUTE
        'CREATE OR REPLACE VIEW serving_v2.edge_pre_review AS '
        || 'SELECT ' || select_columns
        || ' FROM (' || definition || ') e '
        || $body$
        CROSS JOIN LATERAL (
            SELECT (
                e.edge_group = 'CONTENT_CONCEPT'
                AND e.properties->>'membership_origin'
                    = 'B03_ONLY'
                AND e.properties #>>
                    '{source_evidence,b03,content_type}'
                    = 'book'
                AND EXISTS (
                    SELECT 1
                    FROM dictionary_v2.book_broad_effective_v1 p
                    WHERE p.concept_id =
                        e.properties #>>
                        '{source_evidence,b03,concept_id}'
                )
            ) AS is_broad
        ) restriction
        $body$;
END $$;


\echo === 6-1. BROAD 최종 정책 표기 수정 ===

DO $patch$
DECLARE
    original_sql text;
    columns_sql text;
BEGIN
    original_sql := rtrim(
        pg_get_viewdef('serving_v2.edge'::regclass, true),
        E' \n\r\t;'
    );

    SELECT string_agg(
        CASE attname
            WHEN 'usage_scope' THEN
                'CASE WHEN restriction.is_broad
                 THEN ''EVIDENCE''::text
                 ELSE e.usage_scope END AS usage_scope'
            WHEN 'candidate_tier' THEN
                'CASE WHEN restriction.is_broad
                 THEN ''NONE''::text
                 ELSE e.candidate_tier END AS candidate_tier'
            WHEN 'properties' THEN
                'CASE WHEN restriction.is_broad
                 THEN e.properties || jsonb_build_object(
                     ''book_broad_restricted'', true
                 )
                 ELSE e.properties END AS properties'
            ELSE format('e.%I', attname)
        END,
        ', ' ORDER BY attnum
    )
    INTO columns_sql
    FROM pg_attribute
    WHERE attrelid = 'serving_v2.edge'::regclass
      AND attnum > 0
      AND NOT attisdropped;

    EXECUTE format(
        $view$
        CREATE OR REPLACE VIEW serving_v2.edge AS
        SELECT %s
        FROM (%s) e
        CROSS JOIN LATERAL (
            SELECT (
                e.edge_group = 'CONTENT_CONCEPT'
                AND e.properties->>'membership_origin'
                    = 'B03_ONLY'
                AND e.properties #>>
                    '{source_evidence,b03,content_type}'
                    = 'book'
                AND EXISTS (
                    SELECT 1
                    FROM dictionary_v2.book_broad_effective_v1 b
                    WHERE e.target_key =
                        'concept:' || b.concept_id
                )
                AND e.graph_export_eligible IS TRUE
                AND e.general_semantic_eligible IS FALSE
                AND e.explicit_exploration_eligible IS FALSE
                AND e.usage_scope IN ('INACTIVE', 'EVIDENCE')
            ) AS is_broad
        ) restriction
        $view$,
        columns_sql,
        original_sql
    );
END
$patch$;

\echo === 7. 최종 서비스 관계 계산 ===

CREATE TEMP TABLE after_edges AS
SELECT
    edge_group,
    source_key,
    target_key,
    usage_scope,
    graph_export_eligible AS export,
    general_semantic_eligible AS semantic,
    explicit_exploration_eligible AS explicit,
    traversal_eligible AS traversal,
    next_hop_eligible AS next_hop,
    filter_eligible AS filter_allowed,
    rag_eligible AS rag,
    semantic_expansion_eligible AS expansion,
    temporal_traversal_eligible AS temporal,
    topic_candidate_eligible AS topic_candidate,
    properties->>'membership_origin' AS origin
FROM serving_v2.edge
WHERE edge_group IN (
    'CONTENT_CONCEPT',
    'TOPIC_CONCEPT'
);

CREATE INDEX ON after_edges(
    edge_group, source_key, target_key
);

ANALYZE after_edges;

SELECT
    edge_group,
    count(*) AS total,
    count(*) FILTER (WHERE semantic) AS semantic,
    count(*) FILTER (WHERE explicit) AS explicit,
    count(*) FILTER (WHERE export) AS exported
FROM after_edges
GROUP BY edge_group;

\echo === 8. 신규 관계의 정책 분류 ===

CREATE TEMP TABLE expected_memberships AS
SELECT DISTINCT
    'content:' || content_id::text AS source_key,
    canonical_target_key AS target_key,
    content_type,
    CASE
        WHEN service_class = 'EXPLICIT_ONLY'
            THEN 'EXPLICIT_ONLY'
        WHEN content_type = 'book'
             AND EXISTS (
                 SELECT 1
                 FROM dictionary_v2.book_broad_effective_v1 p
                 WHERE p.concept_id =
                     b03_checked.canonical_concept_id
             )
            THEN 'BROAD'
        ELSE 'GENERAL'
    END AS expected_class
FROM b03_checked
WHERE service_class IN (
    'GENERAL', 'EXPLICIT_ONLY'
);

CREATE TEMP TABLE new_expected AS
SELECT m.*
FROM expected_memberships m
WHERE NOT EXISTS (
    SELECT 1
    FROM before_edges b
    WHERE b.edge_group = 'CONTENT_CONCEPT'
      AND b.source_key = m.source_key
      AND b.target_key = m.target_key
);

SELECT
    m.content_type,
    m.expected_class,
    count(*) AS expected_count,
    count(*) FILTER (
        WHERE e.source_key IS NOT NULL
    ) AS actual_count,
    count(*) FILTER (WHERE e.semantic) AS semantic,
    count(*) FILTER (WHERE e.explicit) AS explicit,
    count(*) FILTER (WHERE e.export) AS exported
FROM new_expected m
LEFT JOIN after_edges e
    ON e.edge_group = 'CONTENT_CONCEPT'
   AND e.source_key = m.source_key
   AND e.target_key = m.target_key
GROUP BY 1,2
ORDER BY 1,2;

\echo === 9. 기존 관계 손실 검사 ===

SELECT
    b.source_key,
    b.target_key,
    b.semantic AS previously_semantic
FROM before_edges b
LEFT JOIN after_edges e
    ON e.edge_group = b.edge_group
   AND e.source_key = b.source_key
   AND e.target_key = b.target_key
WHERE b.edge_group = 'CONTENT_CONCEPT'
  AND e.source_key IS NULL
LIMIT 30;

\echo === 10. 최종 정책 위반 검사 ===

CREATE TEMP TABLE final_checks AS

SELECT
    'NEW_RELATION_MISSING' AS check_name,
    count(*) AS violations
FROM new_expected m
WHERE NOT EXISTS (
    SELECT 1
    FROM after_edges e
    WHERE e.edge_group = 'CONTENT_CONCEPT'
      AND e.source_key = m.source_key
      AND e.target_key = m.target_key
)

UNION ALL

SELECT
    'BROAD_POLICY_BYPASS',
    count(*)
FROM new_expected m
JOIN after_edges e
    ON e.edge_group = 'CONTENT_CONCEPT'
   AND e.source_key = m.source_key
   AND e.target_key = m.target_key
WHERE m.expected_class = 'BROAD'
  AND (
      e.semantic OR e.explicit OR e.traversal
      OR e.next_hop OR e.filter_allowed OR e.rag
      OR e.expansion OR e.temporal OR e.topic_candidate
      OR e.export IS DISTINCT FROM true
  )

UNION ALL

SELECT
    'EXPLICIT_POLICY_BYPASS',
    count(*)
FROM expected_memberships m
JOIN after_edges e
    ON e.edge_group = 'CONTENT_CONCEPT'
   AND e.source_key = m.source_key
   AND e.target_key = m.target_key
WHERE m.expected_class = 'EXPLICIT_ONLY'
  AND (
      e.semantic OR e.next_hop OR e.filter_allowed
      OR e.rag OR e.expansion OR e.temporal
      OR e.topic_candidate
  )

UNION ALL

SELECT
    'TOPIC_CONCEPT_SEMANTIC_BYPASS',
    count(*)
FROM after_edges
WHERE edge_group = 'TOPIC_CONCEPT'
  AND semantic

UNION ALL

SELECT
    'DUPLICATED_RELATION',
    count(*)
FROM (
    SELECT edge_group, source_key, target_key
    FROM after_edges
    GROUP BY 1,2,3
    HAVING count(*) > 1
) d

UNION ALL

SELECT
    'EXISTING_SEMANTIC_REGRESSION',
    count(*)
FROM before_edges b
LEFT JOIN after_edges e
    ON e.edge_group = b.edge_group
   AND e.source_key = b.source_key
   AND e.target_key = b.target_key
WHERE b.edge_group = 'CONTENT_CONCEPT'
  AND b.semantic
  AND e.semantic IS DISTINCT FROM true;

TABLE final_checks;


\echo === 11. 제외된 기존 FORM 관계 정확히 대조 ===

CREATE TEMP TABLE expected_removed AS
SELECT DISTINCT
    'content:' || content_id::text AS source_key,
    canonical_target_key AS target_key
FROM b03_checked
WHERE service_class = 'NON_TOPIC';

CREATE TEMP TABLE actual_removed AS
SELECT
    b.source_key,
    b.target_key
FROM before_edges b
WHERE b.edge_group = 'CONTENT_CONCEPT'
  AND NOT EXISTS (
      SELECT 1
      FROM after_edges e
      WHERE e.edge_group = b.edge_group
        AND e.source_key = b.source_key
        AND e.target_key = b.target_key
  );

CREATE TEMP TABLE removal_diff AS
(
    SELECT * FROM expected_removed
    EXCEPT
    SELECT * FROM actual_removed
)
UNION ALL
(
    SELECT * FROM actual_removed
    EXCEPT
    SELECT * FROM expected_removed
);

SELECT
    (SELECT count(*) FROM expected_removed)
        AS expected_removed,
    (SELECT count(*) FROM actual_removed)
        AS actual_removed,
    (SELECT count(*) FROM removal_diff)
        AS unexpected_difference;

\echo === 12. 실제 신규 관계 집합 확인 ===

CREATE TEMP TABLE actual_added AS
SELECT
    e.source_key,
    e.target_key
FROM after_edges e
WHERE e.edge_group = 'CONTENT_CONCEPT'
  AND NOT EXISTS (
      SELECT 1
      FROM before_edges b
      WHERE b.edge_group = e.edge_group
        AND b.source_key = e.source_key
        AND b.target_key = e.target_key
  );

CREATE TEMP TABLE addition_diff AS
(
    SELECT source_key, target_key
    FROM new_expected
    EXCEPT
    SELECT * FROM actual_added
)
UNION ALL
(
    SELECT * FROM actual_added
    EXCEPT
    SELECT source_key, target_key
    FROM new_expected
);

SELECT
    (SELECT count(*) FROM new_expected)
        AS expected_added,
    (SELECT count(*) FROM actual_added)
        AS actual_added,
    (SELECT count(*) FROM addition_diff)
        AS unexpected_difference;

\echo === 13. 최종 COMMIT 안전장치 ===

DO $$
BEGIN
    IF (SELECT count(*) FROM final_checks) <> 6
       OR EXISTS (
           SELECT 1
           FROM final_checks
           WHERE violations IS DISTINCT FROM 0
       )
    THEN
        RAISE EXCEPTION 'Final policy check failed';
    END IF;

    IF (SELECT count(*) FROM expected_removed) <> 14
       OR (SELECT count(*) FROM actual_removed) <> 14
       OR EXISTS (SELECT 1 FROM removal_diff)
    THEN
        RAISE EXCEPTION 'Unexpected legacy relation removal';
    END IF;

    IF (SELECT count(*) FROM actual_added) <> 8480
       OR EXISTS (SELECT 1 FROM addition_diff)
    THEN
        RAISE EXCEPTION 'Unexpected new relation set';
    END IF;

    IF (
        SELECT count(*)
        FROM after_edges
        WHERE edge_group = 'CONTENT_CONCEPT'
    ) <> 370400
    OR (
        SELECT count(*)
        FROM after_edges
        WHERE edge_group = 'TOPIC_CONCEPT'
    ) <> 13292
    THEN
        RAISE EXCEPTION 'Final edge count mismatch';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM new_expected m
        JOIN after_edges e
          ON e.edge_group = 'CONTENT_CONCEPT'
         AND e.source_key = m.source_key
         AND e.target_key = m.target_key
        WHERE
            (
                m.expected_class = 'GENERAL'
                AND (
                    e.semantic IS DISTINCT FROM true
                    OR e.export IS DISTINCT FROM true
                )
            )
            OR
            (
                m.expected_class = 'EXPLICIT_ONLY'
                AND (
                    e.explicit IS DISTINCT FROM true
                    OR e.semantic IS DISTINCT FROM false
                    OR e.export IS DISTINCT FROM true
                )
            )
            OR
            (
                m.expected_class = 'BROAD'
                AND (
                    e.semantic IS DISTINCT FROM false
                    OR e.export IS DISTINCT FROM true
                    OR e.usage_scope
                        IS DISTINCT FROM 'EVIDENCE'
                )
            )
    ) THEN
        RAISE EXCEPTION 'New relation eligibility mismatch';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM after_edges
        WHERE edge_group = 'TOPIC_CONCEPT'
          AND (
              semantic IS DISTINCT FROM false
              OR export IS DISTINCT FROM true
          )
    ) THEN
        RAISE EXCEPTION 'Topic evidence policy mismatch';
    END IF;
END $$;

\echo === 모든 B03 적용 검사 통과 ===


\echo === 14. BROAD 최종 검증 ===

CREATE TEMP TABLE broad_scope_actual AS
SELECT *
FROM serving_v2.edge
WHERE edge_group = 'CONTENT_CONCEPT'
  AND properties->>'book_broad_restricted' = 'true';

CREATE TEMP TABLE broad_scope_diff AS
(
    SELECT source_key, target_key
    FROM new_expected
    WHERE expected_class = 'BROAD'
    EXCEPT
    SELECT source_key, target_key
    FROM broad_scope_actual
)
UNION ALL
(
    SELECT source_key, target_key
    FROM broad_scope_actual
    EXCEPT
    SELECT source_key, target_key
    FROM new_expected
    WHERE expected_class = 'BROAD'
);

SELECT usage_scope, candidate_tier, count(*) AS relations
FROM broad_scope_actual
GROUP BY 1, 2;

SELECT count(*) AS broad_set_difference
FROM broad_scope_diff;

DO $$
BEGIN
    IF (SELECT count(*) FROM broad_scope_actual) <> 147
       OR EXISTS (SELECT 1 FROM broad_scope_diff)
    THEN
        RAISE EXCEPTION 'BROAD relation set mismatch';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM broad_scope_actual
        WHERE usage_scope IS DISTINCT FROM 'EVIDENCE'
           OR candidate_tier IS DISTINCT FROM 'NONE'
           OR graph_export_eligible IS DISTINCT FROM true
           OR general_semantic_eligible IS DISTINCT FROM false
           OR explicit_exploration_eligible IS DISTINCT FROM false
           OR traversal_eligible IS DISTINCT FROM false
           OR next_hop_eligible IS DISTINCT FROM false
           OR filter_eligible IS DISTINCT FROM false
           OR rag_eligible IS DISTINCT FROM false
           OR semantic_expansion_eligible IS DISTINCT FROM false
           OR temporal_traversal_eligible IS DISTINCT FROM false
           OR topic_candidate_eligible IS DISTINCT FROM false
    )
    THEN
        RAISE EXCEPTION 'BROAD final policy mismatch';
    END IF;

    IF (
        SELECT count(*) FROM after_edges
        WHERE edge_group = 'CONTENT_CONCEPT'
          AND semantic IS TRUE
    ) <> 350688
    OR (
        SELECT count(*) FROM after_edges
        WHERE edge_group = 'CONTENT_CONCEPT'
          AND explicit IS TRUE
    ) <> 556
    OR (
        SELECT count(*) FROM after_edges
        WHERE edge_group = 'CONTENT_CONCEPT'
          AND export IS TRUE
    ) <> 351391
    THEN
        RAISE EXCEPTION 'Final eligibility count changed';
    END IF;
END $$;

\echo === BROAD 최종 검증 통과 ===

COMMIT;

\echo === B03 Policy 8 실제 서비스 반영 완료 ===

