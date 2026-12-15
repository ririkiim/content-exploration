-- Create the preparation job queue table used by prepare_worker.
BEGIN;

CREATE TABLE enrichment.preparation_job (

    preparation_id BIGINT
        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,

    content_id BIGINT NOT NULL
        REFERENCES public.content(content_id),

    -- 작업 등록 출처
    trigger_source TEXT NOT NULL
        CHECK (
            trigger_source IN (
                'INITIAL_BATCH',
                'USER_SEARCH',
                'NEW_CONTENT',
                'SOURCE_UPDATE'
            )
        ),

    -- 숫자가 작을수록 우선 처리
    priority INTEGER NOT NULL DEFAULT 30
        CHECK (priority >= 0),

    priority_group TEXT NOT NULL
        CHECK (
            priority_group IN (
                'P0',
                'P1_A',
                'P1_B',
                'P2',
                'P3',
                'WIKI_FIRST',
                'HOLD'
            )
        ),

    -- Wikipedia 수집 정책
    wiki_policy TEXT NOT NULL DEFAULT 'AUTO'
        CHECK (
            wiki_policy IN (
                'AUTO',
                'DB_ONLY',
                'REFRESH'
            )
        ),

    wiki_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (
            wiki_status IN (
                'PENDING',
                'SUCCESS',
                'NOT_APPLICABLE',
                'UNMATCHED',
                'MATCH_UNCONFIRMED',
                'LOOKUP_FAILED'
            )
        ),

    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (
            status IN (
                'PENDING',
                'RUNNING',
                'SUCCESS',
                'FAILED',
                'RETRY',
                'HELD',
                'SKIPPED'
            )
        ),

    -- 재시도 및 Worker 관리
    attempt_count INTEGER NOT NULL DEFAULT 0
        CHECK (attempt_count >= 0),

    max_attempts INTEGER NOT NULL DEFAULT 3
        CHECK (max_attempts > 0),

    worker_id TEXT,

    lease_until TIMESTAMPTZ,

    next_retry_at TIMESTAMPTZ,

    last_error TEXT,

    -- 입력 준비 완료 후 연결
    input_id BIGINT,

    CONSTRAINT fk_preparation_input_content
        FOREIGN KEY (input_id, content_id)
        REFERENCES enrichment.content_input(
            input_id, content_id
        ),

    audit_payload JSONB NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(audit_payload) = 'object'),

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    completed_at TIMESTAMPTZ,

    CONSTRAINT ck_preparation_attempt_limit
        CHECK (attempt_count <= max_attempts),

    CONSTRAINT ck_preparation_retry_available
        CHECK (
            status NOT IN ('PENDING', 'RETRY')
            OR attempt_count < max_attempts
        ),

    CONSTRAINT ck_preparation_running_lease
        CHECK (
            status <> 'RUNNING'
            OR (
                worker_id IS NOT NULL
                AND lease_until IS NOT NULL
                AND attempt_count > 0
            )
        ),

    CONSTRAINT ck_preparation_inactive_lease
        CHECK (
            status = 'RUNNING'
            OR (
                worker_id IS NULL
                AND lease_until IS NULL
            )
        ),

    CONSTRAINT ck_preparation_success
        CHECK (
            status <> 'SUCCESS'
            OR input_id IS NOT NULL
        ),

    CONSTRAINT ck_preparation_completed
        CHECK (
            (
                status IN (
                    'SUCCESS',
                    'FAILED',
                    'HELD',
                    'SKIPPED'
                )
                AND completed_at IS NOT NULL
            )
            OR
            (
                status IN (
                    'PENDING',
                    'RUNNING',
                    'RETRY'
                )
                AND completed_at IS NULL
            )
        )
);

-- 동일 작품의 활성 준비 작업 중복 방지
CREATE UNIQUE INDEX uq_active_preparation_content

ON enrichment.preparation_job(content_id)

WHERE status IN (
    'PENDING',
    'RUNNING',
    'RETRY'
);

-- 작업 우선순위 조회
CREATE INDEX idx_preparation_pending

ON enrichment.preparation_job(
    priority,
    next_retry_at NULLS FIRST,
    preparation_id
)

WHERE status IN ('PENDING', 'RETRY');

-- 중단된 Worker 작업 확인
CREATE INDEX idx_preparation_lease

ON enrichment.preparation_job(lease_until)

WHERE status = 'RUNNING';

-- 작품별 준비 이력
CREATE INDEX idx_preparation_content_history

ON enrichment.preparation_job(
    content_id,
    created_at DESC
);

COMMIT;