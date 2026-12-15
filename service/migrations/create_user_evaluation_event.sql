-- Create the user evaluation event table. Apply once on R09 as an administrator.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
DO $$ BEGIN
    IF current_database() <> 'content_exploration_r09' THEN
        RAISE EXCEPTION 'Wrong database: %', current_database();
    END IF;
END $$;

CREATE TABLE public.user_evaluation_event (
    event_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_uuid UUID NOT NULL UNIQUE,
    user_id BIGINT NOT NULL REFERENCES public.user_profile(user_id) ON DELETE CASCADE,
    session_id UUID NOT NULL,
    exploration_id UUID,
    event_type VARCHAR(30) NOT NULL CHECK (event_type IN (
        'session_start', 'search', 'search_select', 'exploration_start',
        'node_select', 'node_expand', 'path_change', 'detail_view',
        'rag_request', 'rag_success', 'rag_failure', 'rag_view', 'exploration_end'
    )),
    root_key TEXT CHECK (char_length(root_key) <= 512),
    target_key TEXT CHECK (char_length(target_key) <= 512),
    hop_depth SMALLINT CHECK (hop_depth BETWEEN 0 AND 10),
    path JSONB CHECK (jsonb_typeof(path) = 'object' AND octet_length(path::text) <= 65536),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object' AND octet_length(metadata::text) <= 8192),
    client_created_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX idx_uee_user_session_time ON public.user_evaluation_event (user_id, session_id, client_created_at);
CREATE INDEX idx_uee_created_at ON public.user_evaluation_event (created_at);
COMMENT ON TABLE public.user_evaluation_event IS '사용자 평가용 행동 로그. 개인화 학습용 상호작용과 분리하여 관리.';
COMMENT ON COLUMN public.user_evaluation_event.path IS '탐색 경로의 노드 및 관계 참조 정보';
COMMENT ON COLUMN public.user_evaluation_event.metadata IS '이벤트별 평가 및 분석에 필요한 부가 정보';

GRANT SELECT, INSERT ON public.user_evaluation_event TO service_write_login;
GRANT SELECT ON public.user_evaluation_event TO service_deploy_um;
GRANT INSERT (external_user_key), UPDATE (updated_at) ON public.user_profile TO service_write_login;
GRANT INSERT (user_id, preference_type, preference_value, target_content_type, preference_weight, preference_source),
      UPDATE (preference_weight, updated_at) ON public.user_preference TO service_write_login;
-- UI-07: 상호작용 저장 및 평가 결과 조회 권한
GRANT INSERT (
    user_id,
    session_id,
    parent_event_id,
    event_type,
    target_type,
    entity_id,
    content_id,
    source_content_id,
    selected_entity_id
)
ON TABLE public.user_interaction
TO service_write_login;

GRANT SELECT ON TABLE public.user_interaction
TO service_deploy_um;
COMMIT;

-- Single result set, after commit. No data writes.
SELECT current_database() AS database_name,
    to_regclass('public.user_evaluation_event') IS NOT NULL AS log_table_exists,
    has_table_privilege('service_write_login', 'public.user_evaluation_event', 'INSERT') AS can_insert_log,
    has_table_privilege('service_write_login', 'public.user_evaluation_event', 'SELECT') AS can_select_log,
    has_table_privilege('service_deploy_um', 'public.user_evaluation_event', 'SELECT') AS can_export_log,
    has_column_privilege('service_write_login', 'public.user_profile', 'external_user_key', 'INSERT') AS can_create_profile,
    has_column_privilege('service_write_login', 'public.user_profile', 'updated_at', 'UPDATE') AS can_update_profile,
    has_column_privilege('service_write_login', 'public.user_preference', 'preference_value', 'INSERT') AS can_insert_preference,
    has_column_privilege('service_write_login', 'public.user_preference', 'preference_weight', 'UPDATE') AS can_update_preference,
        (
        SELECT bool_and(
            has_column_privilege(
                'service_write_login',
                'public.user_interaction',
                col,
                'INSERT'
            )
        )
        FROM unnest(ARRAY[
            'user_id',
            'session_id',
            'parent_event_id',
            'event_type',
            'target_type',
            'entity_id',
            'content_id',
            'source_content_id',
            'selected_entity_id'
        ]) AS c(col)
    ) AS can_insert_interaction,

    has_table_privilege(
        'service_write_login',
        'public.user_interaction',
        'SELECT'
    ) AS can_select_interaction,

    has_table_privilege(
        'service_read_login',
        'public.user_interaction',
        'SELECT'
    ) AS can_read_interaction,

    has_table_privilege(
        'service_deploy_um',
        'public.user_interaction',
        'SELECT'
    ) AS can_export_interaction,

    (
        SELECT is_identity
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'user_interaction'
          AND column_name = 'event_id'
    ) AS interaction_id_identity,
    (SELECT is_identity FROM information_schema.columns WHERE table_schema='public' AND table_name='user_profile' AND column_name='user_id') AS profile_id_identity,
    (SELECT is_identity FROM information_schema.columns WHERE table_schema='public' AND table_name='user_preference' AND column_name='preference_id') AS preference_id_identity;
