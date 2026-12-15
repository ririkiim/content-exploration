
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;

SET LOCAL statement_timeout = '1200s';

SELECT jsonb_pretty(
    jsonb_build_object(

        'snapshot', jsonb_build_object(
            'manifest_version', '1.0',
            'serving_schema', 'serving_v1',
            'observed_at', transaction_timestamp(),
            'database', current_database(),
            'snapshot_type', 'INTERMEDIATE',
            'validation_status', 'PENDING_STEP_16'
        ),

        'contents', (
            SELECT jsonb_object_agg(
                content_type, total
            )
            FROM (
                SELECT content_type, count(*) AS total
                FROM serving_v1.content
                GROUP BY content_type
            ) s
        ),

        'nodes', jsonb_build_object(
            'content', (
                SELECT count(*) FROM serving_v1.content
            ),
            'concept', (
                SELECT count(*) FROM serving_v1.concept
            ),
            'topic', (
                SELECT count(*) FROM serving_v1.topic
            ),
            'entity', (
                SELECT count(*) FROM serving_v1.entity
            ),
            'author_candidate', (
                SELECT count(*) FROM serving_v1.author
            ),
            'era', (
                SELECT count(*) FROM serving_v1.era
            )
        ),

        'relations', (
            SELECT jsonb_object_agg(
                relation_name,
                jsonb_build_object(
                    'total', total,
                    'traversal_eligible', allowed
                )
            )
            FROM (

                SELECT
                    'content_concept' AS relation_name,
                    count(*) AS total,
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    ) AS allowed
                FROM serving_v1.content_concept

                UNION ALL

                SELECT
                    'concept_relation',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.concept_relation

                UNION ALL

                SELECT
                    'content_topic',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.content_topic

                UNION ALL

                SELECT
                    'topic_concept',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.topic_concept

                UNION ALL

                SELECT
                    'topic_relation',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.topic_relation

                UNION ALL

                SELECT
                    'content_entity',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.content_entity

                UNION ALL

                SELECT
                    'entity_relation',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.entity_relation

                UNION ALL

                SELECT
                    'content_author',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.content_author

                UNION ALL

                SELECT
                    'content_era',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.content_era

                UNION ALL

                SELECT
                    'era_relation',
                    count(*),
                    count(*) FILTER (
                        WHERE traversal_eligible IS TRUE
                    )
                FROM serving_v1.era_relation

            ) relations
        ),

        'catalogue', jsonb_build_object(
            'book_editions', (
                SELECT count(*)
                FROM serving_v1.book_edition
            ),
            'source_mappings', (
                SELECT count(*)
                FROM serving_v1.content_source_map
            ),
            'book_concept_settings', (
                SELECT count(*)
                FROM serving_v1.book_concept_setting
            )
        ),

        'llm', jsonb_build_object(
            'active_releases', (
                SELECT COALESCE(
                    jsonb_agg(
                        to_jsonb(s)
                        ORDER BY content_type, release_version
                    ),
                    '[]'::jsonb
                )
                FROM (
                    SELECT
                        release_version,
                        content_type,
                        count(DISTINCT content_id) AS contents,
                        count(*) AS topics
                    FROM enrichment.active_topics
                    GROUP BY 1, 2
                ) s
            ),

            'extraction_jobs', (
                SELECT jsonb_object_agg(status, total)
                FROM (
                    SELECT status, count(*) AS total
                    FROM enrichment.extraction_job
                    GROUP BY status
                ) s
            )
        ),

        'era', jsonb_build_object(
            'dictionary_versions', (
                SELECT jsonb_agg(to_jsonb(s))
                FROM (
                    SELECT
                        build_id,
                        policy_version,
                        count(*) AS eras
                    FROM serving_v1.era
                    GROUP BY 1, 2
                ) s
            ),

            'usage_policy', (
                SELECT jsonb_agg(
                    to_jsonb(s) ORDER BY content_type
                )
                FROM (
                    SELECT
                        content_type,
                        count(*) AS total,

                        count(*) FILTER (
                            WHERE bibliographic_noise_risk
                        ) AS noise_risk,

                        count(*) FILTER (
                            WHERE graph_export_eligible
                        ) AS graph_allowed,

                        count(*) FILTER (
                            WHERE rag_text_eligible
                        ) AS rag_allowed,

                        count(*) FILTER (
                            WHERE setting_filter_eligible
                        ) AS setting_allowed

                    FROM serving_v1.content_era
                    GROUP BY content_type
                ) s
            )
        ),

        'rag', jsonb_build_object(
            'storage_type', 'MATERIALIZED VIEW',

            'total_size_bytes',
                pg_total_relation_size(
                    'serving_v1.rag_document'
                ),

            'coverage', (
                SELECT jsonb_agg(
                    to_jsonb(s)
                    ORDER BY content_type, document_version
                )
                FROM (
                    SELECT
                        document_version,
                        content_type,
                        count(*) AS documents,

                        count(*) FILTER (
                            WHERE has_overview
                        ) AS with_overview,

                        count(*) FILTER (
                            WHERE concept_count > 0
                        ) AS with_concepts,

                        count(*) FILTER (
                            WHERE topic_count > 0
                        ) AS with_topics,

                        sum(topic_count) AS topics

                    FROM serving_v1.rag_document
                    GROUP BY 1, 2
                ) s
            )
        ),

        'schema', (
            SELECT jsonb_agg(
                jsonb_build_object(
                    'name', c.relname,
                    'type', CASE c.relkind
                        WHEN 'v' THEN 'VIEW'
                        WHEN 'm' THEN 'MATERIALIZED VIEW'
                    END
                )
                ORDER BY c.relname
            )
            FROM pg_class c
            JOIN pg_namespace n
                ON c.relnamespace = n.oid
            WHERE n.nspname = 'serving_v1'
              AND c.relkind IN ('v', 'm')
        )

    )
);

COMMIT;

