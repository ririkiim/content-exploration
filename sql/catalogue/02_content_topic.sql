
-- =========================================================
-- Content Topic Extraction
-- =========================================================

-- 1. 공통 토픽
CREATE TABLE IF NOT EXISTS topic (
    topic_id BIGSERIAL PRIMARY KEY,

    topic_name TEXT NOT NULL UNIQUE,

    topic_description TEXT,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- 2. 콘텐츠와 토픽 연결
CREATE TABLE IF NOT EXISTS content_topic (
    content_id BIGINT NOT NULL
        REFERENCES content(content_id)
        ON DELETE CASCADE,

    topic_id BIGINT NOT NULL
        REFERENCES topic(topic_id)
        ON DELETE CASCADE,

    topic_type VARCHAR(20) NOT NULL
        CHECK (
            topic_type IN (
                'subject',
                'theme',
                'social_issue',
                'human_experience'
            )
        ),

    evidence TEXT NOT NULL,

    evidence_level VARCHAR(20) NOT NULL
        CHECK (
            evidence_level IN (
                'explicit',
                'inferred'
            )
        ),

    confidence VARCHAR(20) NOT NULL
        CHECK (
            confidence IN (
                'high',
                'medium',
                'low'
            )
        ),

    prompt_version TEXT NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    PRIMARY KEY (content_id, topic_id)
);

CREATE INDEX IF NOT EXISTS idx_content_topic_topic
    ON content_topic (topic_id);



-- 3. LLM 처리 상태
CREATE TABLE IF NOT EXISTS content_topic_extraction_status (
    content_id BIGINT PRIMARY KEY
        REFERENCES content(content_id)
        ON DELETE CASCADE,

    status VARCHAR(20) NOT NULL
        CHECK (
            status IN (
                'processing',
                'success',
                'failed'
            )
        ),

    attempt_count INTEGER NOT NULL DEFAULT 0,

    prompt_version TEXT NOT NULL,

    model_name TEXT,

    last_error TEXT,

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

# ======
# 나중에 수정할 부분

ALTER TABLE content_topic
ADD COLUMN IF NOT EXISTS evidence_quote TEXT,
ADD COLUMN IF NOT EXISTS evidence_source TEXT,
ADD COLUMN IF NOT EXISTS evidence_location JSONB,
ADD COLUMN IF NOT EXISTS quote_valid BOOLEAN,
ADD COLUMN IF NOT EXISTS quote_fragments_valid BOOLEAN,
ADD COLUMN IF NOT EXISTS review_flags TEXT[] DEFAULT '{}';

-- =====================================================
-- 1. LLM 실행 이력 테이블
-- =====================================================

CREATE TABLE IF NOT EXISTS content_topic_extraction_run (
    run_id UUID PRIMARY KEY,

    content_id BIGINT NOT NULL
        REFERENCES content(content_id),

    prompt_version TEXT NOT NULL,
    model_name TEXT NOT NULL,

    status TEXT NOT NULL DEFAULT 'processing'
        CHECK (
            status IN (
                'processing',
                'success',
                'success_empty',
                'failed'
            )
        ),

    topic_count INTEGER,
    accepted_count INTEGER,

    raw_response TEXT,
    input_snapshot JSONB,

    elapsed_seconds DOUBLE PRECISION,

    error_message TEXT,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);


-- =====================================================
-- 2. 개별 토픽 추출 결과 테이블
-- =====================================================

CREATE TABLE IF NOT EXISTS content_topic_extraction_result (
    extraction_id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,

    run_id UUID NOT NULL
        REFERENCES content_topic_extraction_run(run_id),

    content_id BIGINT NOT NULL
        REFERENCES content(content_id),

    prompt_version TEXT NOT NULL,
    model_name TEXT NOT NULL,

    topic_name TEXT,
    topic_type TEXT,

    evidence_quote TEXT,
    evidence TEXT,
    evidence_level TEXT,
    confidence TEXT,

    quote_valid BOOLEAN,
    quote_fragments_valid BOOLEAN,

    evidence_source TEXT,
    evidence_location JSONB,
    review_flags TEXT[] NOT NULL DEFAULT '{}',

    accepted BOOLEAN NOT NULL DEFAULT FALSE,

    extracted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- =====================================================
-- 3. 조회용 인덱스
-- =====================================================

CREATE INDEX IF NOT EXISTS
idx_topic_extraction_run_content
ON content_topic_extraction_run (
    content_id,
    created_at DESC
);

CREATE INDEX IF NOT EXISTS
idx_topic_extraction_result_run
ON content_topic_extraction_result(run_id);

CREATE INDEX IF NOT EXISTS
idx_topic_extraction_result_comparison
ON content_topic_extraction_result (
    prompt_version,
    model_name,
    content_id
);