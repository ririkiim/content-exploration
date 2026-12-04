BEGIN;

-- ============================================================
-- Enrichment Schema v1.0
--
-- 목적:
--   영화·드라마·도서의 LLM 의미 토픽 추출 및 관리
--
-- 설계 원칙:
--   1. public.content를 공통 작품 마스터로 사용
--   2. 기존 작품 ID 및 데이터 보존
--   3. 입력, 설정, 작업, 실행 결과 분리
--   4. 원본 응답 및 원문 근거 보존
--   5. 코드 검증과 의미 품질 검토 분리
--   6. 직접 근거와 참고 자료 구분
--   7. 서비스 채택 결과와 변경 이력 보존
--   8. Anchor는 관계 후보이며 검증된 관계가 아님
--   9. 기존 dictionary_v2 구조 유지
--  10. 신규 도서는 public.content에 공통 ID 등록 후 처리
-- ============================================================

CREATE SCHEMA enrichment;


-- ============================================================
-- 01. Pipeline Configuration
--
-- 모델, 프롬프트, 요청 설정 및 출력 버전을 관리한다.
-- 동일한 설정은 config_hash를 통해 중복 등록하지 않는다.
-- ============================================================

CREATE TABLE enrichment.pipeline_config (

    config_id BIGINT
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    pipeline_version TEXT NOT NULL,

    prompt_version TEXT NOT NULL,

    output_schema_version TEXT NOT NULL,

    provider TEXT NOT NULL,

    model_name TEXT NOT NULL,

    system_prompt TEXT NOT NULL,

    user_prompt_template TEXT NOT NULL,

    parameters JSONB NOT NULL
        DEFAULT '{}'::jsonb,

    config_hash TEXT NOT NULL UNIQUE,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT ck_pipeline_parameters
        CHECK (
            jsonb_typeof(parameters) = 'object'
        ),

    CONSTRAINT ck_pipeline_hash
        CHECK (
            config_hash ~ '^[0-9a-f]{64}$'
        )
);


-- ============================================================
-- 02. Content Input
--
-- 실제 LLM에 전달한 작품 정보 및 입력 출처를 보존한다.
--
-- content_id는 public.content의 기존 공통 작품 ID이다.
-- content_type은 public.content에서 조회하며 중복 저장하지 않는다.
--
-- source_snapshot은 실제 입력 자료의 원문, 역할 및 출처를 보존한다.
-- audit_payload는 입력 준비 과정과 제외된 자료를 기록한다.
-- ============================================================

CREATE TABLE enrichment.content_input (

    input_id BIGINT
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    content_id BIGINT NOT NULL
        REFERENCES public.content(content_id),

    input_schema_version TEXT NOT NULL,

    input_hash TEXT NOT NULL,

    input_payload JSONB NOT NULL,

    source_snapshot JSONB NOT NULL
        DEFAULT '{}'::jsonb,

    audit_payload JSONB NOT NULL
        DEFAULT '{}'::jsonb,

    description_chars INTEGER NOT NULL
        DEFAULT 0
        CHECK (description_chars >= 0),

    wiki_chars INTEGER NOT NULL
        DEFAULT 0
        CHECK (wiki_chars >= 0),

    toc_chars INTEGER NOT NULL
        DEFAULT 0
        CHECK (toc_chars >= 0),

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_content_input_version
        UNIQUE (
            content_id,
            input_schema_version,
            input_hash
        ),

    CONSTRAINT uq_input_content
        UNIQUE (
            input_id,
            content_id
        ),

    CONSTRAINT ck_input_hash
        CHECK (
            input_hash ~ '^[0-9a-f]{64}$'
        ),

    CONSTRAINT ck_input_payload
        CHECK (
            jsonb_typeof(input_payload) = 'object'
        ),

    CONSTRAINT ck_input_source_snapshot
        CHECK (
            jsonb_typeof(source_snapshot) = 'object'
        ),

    CONSTRAINT ck_input_audit
        CHECK (
            jsonb_typeof(audit_payload) = 'object'
        )
);


-- ============================================================
-- 03. Extraction Job
--
-- 동일 입력 및 설정에 대한 하나의 논리적 추출 작업이다.
--
-- 작업 점유, 실패, 재시도 및 중단 복구 상태를 관리한다.
-- ============================================================

CREATE TABLE enrichment.extraction_job (

    job_id BIGINT
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    input_id BIGINT NOT NULL
        REFERENCES enrichment.content_input(input_id),

    config_id BIGINT NOT NULL
        REFERENCES enrichment.pipeline_config(config_id),

    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (
            status IN (
                'PENDING',
                'RUNNING',
                'SUCCESS',
                'FAILED',
                'RETRY',
                'SKIPPED'
            )
        ),

    attempt_count INTEGER NOT NULL DEFAULT 0,

    max_attempts INTEGER NOT NULL DEFAULT 3,

    worker_id TEXT,

    lease_until TIMESTAMPTZ,

    next_retry_at TIMESTAMPTZ,

    last_error TEXT,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_job_input_config
        UNIQUE (
            input_id,
            config_id
        ),

    CONSTRAINT uq_job_input
        UNIQUE (
            job_id,
            input_id
        ),

    CONSTRAINT ck_job_attempt_count
        CHECK (
            attempt_count >= 0
        ),

    CONSTRAINT ck_job_max_attempts
        CHECK (
            max_attempts > 0
        ),

    CONSTRAINT ck_job_attempt_limit
        CHECK (
            attempt_count <= max_attempts
        ),

    -- 실행 중인 작업에는 점유 정보가 반드시 존재해야 한다.

    CONSTRAINT ck_job_running_lease
        CHECK (
            status <> 'RUNNING'
            OR (
                worker_id IS NOT NULL
                AND lease_until IS NOT NULL
                AND attempt_count > 0
            )
        ),

    -- 실행 중이 아닌 작업에는 점유 정보가 없어야 한다.

    CONSTRAINT ck_job_inactive_lease
        CHECK (
            status = 'RUNNING'
            OR (
                worker_id IS NULL
                AND lease_until IS NULL
            )
        ),

    -- 재시도 횟수가 소진된 작업은 대기 상태가 될 수 없다.

    CONSTRAINT ck_job_retry_available
        CHECK (
            status NOT IN ('PENDING', 'RETRY')
            OR attempt_count < max_attempts
        )
);


-- ============================================================
-- 04. Extraction Run
--
-- 하나의 작업에 대한 실제 실행 시도를 기록한다.
--
-- STARTED:
--   호출 준비 또는 진행 중
--
-- SUCCESS:
--   정상 응답 및 실행 단위 출력 검증 완료
--
-- INVALID_OUTPUT:
--   응답은 받았지만 JSON 또는 출력 구조가 잘못됨
--
-- FAILED:
--   확인된 실행 오류
--
-- UNKNOWN:
--   중단 등으로 실제 실행 결과를 확인할 수 없음
-- ============================================================

CREATE TABLE enrichment.extraction_run (

    run_id BIGINT
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    job_id BIGINT NOT NULL
        REFERENCES enrichment.extraction_job(job_id),

    attempt_no INTEGER NOT NULL
        CHECK (
            attempt_no > 0
        ),

    status TEXT NOT NULL DEFAULT 'STARTED'
        CHECK (
            status IN (
                'STARTED',
                'SUCCESS',
                'INVALID_OUTPUT',
                'FAILED',
                'UNKNOWN'
            )
        ),

    provider_request_id TEXT,

    response_model TEXT,

    request_payload JSONB,

    raw_response TEXT,

    parsed_response JSONB,

    token_usage JSONB,

    elapsed_seconds DOUBLE PRECISION
        CHECK (
            elapsed_seconds >= 0
        ),

    error_type TEXT,

    error_message TEXT,

    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    completed_at TIMESTAMPTZ,

    CONSTRAINT uq_run_attempt
        UNIQUE (
            job_id,
            attempt_no
        ),

    -- 성공한 실행에서만 토픽을 적재할 수 있도록 사용한다.

    CONSTRAINT uq_run_status
        UNIQUE (
            run_id,
            status
        ),

    -- 서비스 채택 시 run, job, status의 일치 여부를 확인한다.

    CONSTRAINT uq_run_job_status
        UNIQUE (
            run_id,
            job_id,
            status
        ),

    CONSTRAINT ck_run_completed
        CHECK (
            (
                status = 'STARTED'
                AND completed_at IS NULL
            )
            OR
            (
                status <> 'STARTED'
                AND completed_at IS NOT NULL
            )
        ),

    CONSTRAINT ck_run_time_order
        CHECK (
            completed_at IS NULL
            OR completed_at >= started_at
        ),

    CONSTRAINT ck_run_success_response
        CHECK (
            status <> 'SUCCESS'
            OR (
                raw_response IS NOT NULL
                AND parsed_response IS NOT NULL
            )
        ),

    CONSTRAINT ck_run_invalid_output
        CHECK (
            status <> 'INVALID_OUTPUT'
            OR raw_response IS NOT NULL
        ),

    CONSTRAINT ck_run_request_payload
        CHECK (
            request_payload IS NULL
            OR jsonb_typeof(request_payload) = 'object'
        ),

    CONSTRAINT ck_run_parsed_response
        CHECK (
            parsed_response IS NULL
            OR jsonb_typeof(parsed_response) = 'object'
        ),

    CONSTRAINT ck_run_token_usage
        CHECK (
            token_usage IS NULL
            OR jsonb_typeof(token_usage) = 'object'
        )
);


-- ============================================================
-- 05. Topic Candidate
--
-- LLM이 추출한 원본 의미 토픽을 보존한다.
--
-- source_keywords:
--   해당 작품에서 실제 확보한 키워드 중
--   토픽과 관련 있다고 선택된 키워드 목록
--
-- anchor_concepts:
--   기존 사전 또는 다른 토픽과 연결하기 위한 개념 후보
--
-- validation_status:
--   코드 기반 출력 및 근거 검증 상태
--
-- semantic_review_status:
--   별도의 의미 품질 검토 상태
-- ============================================================

CREATE TABLE enrichment.topic_candidate (

    topic_id BIGINT
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    run_id BIGINT NOT NULL,

    run_status TEXT NOT NULL DEFAULT 'SUCCESS'
        CHECK (
            run_status = 'SUCCESS'
        ),

    topic_index INTEGER NOT NULL
        CHECK (
            topic_index >= 0
        ),

    original_name TEXT NOT NULL,

    normalized_name TEXT NOT NULL,

    topic_type TEXT NOT NULL
        CHECK (
            topic_type IN (
                'theme',
                'social_issue',
                'human_experience'
            )
        ),

    context_text TEXT,

    source_keywords JSONB NOT NULL
        DEFAULT '[]'::jsonb,

    anchor_concepts JSONB NOT NULL
        DEFAULT '[]'::jsonb,

    evidence_level TEXT
        CHECK (
            evidence_level IN (
                'explicit',
                'inferred'
            )
        ),

    confidence TEXT
        CHECK (
            confidence IN (
                'high',
                'medium',
                'low'
            )
        ),

    validation_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (
            validation_status IN (
                'PENDING',
                'PASSED',
                'HELD',
                'REJECTED'
            )
        ),

    semantic_review_status TEXT NOT NULL DEFAULT 'NOT_REVIEWED'
        CHECK (
            semantic_review_status IN (
                'NOT_REVIEWED',
                'APPROVED',
                'HELD',
                'REJECTED'
            )
        ),

    review_flags JSONB NOT NULL
        DEFAULT '[]'::jsonb,

    exclusion_reasons JSONB NOT NULL
        DEFAULT '[]'::jsonb,

    raw_topic JSONB NOT NULL,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT fk_topic_successful_run
        FOREIGN KEY (
            run_id,
            run_status
        )
        REFERENCES enrichment.extraction_run (
            run_id,
            status
        ),

    CONSTRAINT uq_run_topic_index
        UNIQUE (
            run_id,
            topic_index
        ),

    CONSTRAINT ck_topic_original_name
        CHECK (
            btrim(original_name) <> ''
        ),

    CONSTRAINT ck_topic_normalized_name
        CHECK (
            btrim(normalized_name) <> ''
        ),

    CONSTRAINT ck_topic_source_keywords
        CHECK (
            jsonb_typeof(source_keywords) = 'array'
        ),

    CONSTRAINT ck_topic_anchors
        CHECK (
            jsonb_typeof(anchor_concepts) = 'array'
        ),

    CONSTRAINT ck_topic_review_flags
        CHECK (
            jsonb_typeof(review_flags) = 'array'
        ),

    CONSTRAINT ck_topic_exclusions
        CHECK (
            jsonb_typeof(exclusion_reasons) = 'array'
        ),

    CONSTRAINT ck_topic_raw
        CHECK (
            jsonb_typeof(raw_topic) = 'object'
        )
);


-- ============================================================
-- 06. Candidate Evidence
--
-- 토픽의 원문 인용, 출처 및 검증 결과를 저장한다.
--
-- direct:
--   토픽을 뒷받침할 수 있는 직접 근거
--
-- reference:
--   새로운 관점 발견을 위한 참고 자료
--
-- 참고 자료만 존재하는 토픽은 서비스 검색에 사용하지 않는다.
-- ============================================================

CREATE TABLE enrichment.candidate_evidence (

    evidence_id BIGINT
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    topic_id BIGINT NOT NULL
        REFERENCES enrichment.topic_candidate(topic_id),

    source_id TEXT NOT NULL
        CHECK (
            char_length(source_id) BETWEEN 1 AND 200
        ),

    source_type TEXT NOT NULL
        CHECK (
            source_type IN (
                'description',
                'wikipedia',
                'table_of_contents'
            )
        ),

    source_role TEXT NOT NULL
        CHECK (
            source_role IN (
                'direct',
                'reference'
            )
        ),

    source_url TEXT,

    source_revision_id TEXT,

    evidence_quote TEXT NOT NULL,

    evidence_explanation TEXT,

    exact_quote BOOLEAN NOT NULL DEFAULT FALSE,

    quote_valid BOOLEAN NOT NULL DEFAULT FALSE,

    quote_start INTEGER,

    quote_end INTEGER,

    validation_flags JSONB NOT NULL
        DEFAULT '[]'::jsonb,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT ck_evidence_quote
        CHECK (
            btrim(evidence_quote) <> ''
        ),

    CONSTRAINT ck_evidence_exact_valid
        CHECK (
            NOT exact_quote OR quote_valid
        ),

    CONSTRAINT ck_evidence_offsets
        CHECK (
            (
                quote_start IS NULL
                AND quote_end IS NULL
            )
            OR
            (
                quote_start IS NOT NULL
                AND quote_end IS NOT NULL
                AND quote_start >= 0
                AND quote_end > quote_start
                AND exact_quote
            )
        ),

    CONSTRAINT ck_evidence_flags
        CHECK (
            jsonb_typeof(validation_flags) = 'array'
        )
);


-- 긴 인용문 전체를 B-tree 인덱스에 넣지 않는다.
-- MD5는 보안 목적이 아닌 인용문 중복 식별에 사용한다.

CREATE UNIQUE INDEX uq_enrichment_evidence
ON enrichment.candidate_evidence (
    topic_id,
    source_id,
    md5(evidence_quote)
);


-- ============================================================
-- 07. Content Release
--
-- 여러 실험 실행 중 실제 서비스에서 사용할 실행 결과를 선택한다.
-- 과거 채택 이력을 삭제하지 않고 보존한다.
--
-- 작품마다 현재 채택된 실행 결과는 최대 하나만 허용한다.
-- ============================================================

CREATE TABLE enrichment.content_release (

    release_id BIGINT
        GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    content_id BIGINT NOT NULL
        REFERENCES public.content(content_id),

    input_id BIGINT NOT NULL,

    job_id BIGINT NOT NULL,

    run_id BIGINT NOT NULL,

    run_status TEXT NOT NULL DEFAULT 'SUCCESS'
        CHECK (
            run_status = 'SUCCESS'
        ),

    release_version TEXT NOT NULL,

    is_current BOOLEAN NOT NULL DEFAULT TRUE,

    published_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    retired_at TIMESTAMPTZ,

    -- 입력이 실제 해당 작품의 것인지 확인한다.

    CONSTRAINT fk_release_input_content
        FOREIGN KEY (
            input_id,
            content_id
        )
        REFERENCES enrichment.content_input (
            input_id,
            content_id
        ),

    -- 작업이 실제 해당 입력의 것인지 확인한다.

    CONSTRAINT fk_release_job_input
        FOREIGN KEY (
            job_id,
            input_id
        )
        REFERENCES enrichment.extraction_job (
            job_id,
            input_id
        ),

    -- 실행이 실제 해당 작업의 성공 결과인지 확인한다.

    CONSTRAINT fk_release_successful_run
        FOREIGN KEY (
            run_id,
            job_id,
            run_status
        )
        REFERENCES enrichment.extraction_run (
            run_id,
            job_id,
            status
        ),

    CONSTRAINT ck_release_current_status
        CHECK (
            (
                is_current = TRUE
                AND retired_at IS NULL
            )
            OR
            (
                is_current = FALSE
                AND retired_at IS NOT NULL
            )
        ),

    CONSTRAINT ck_release_time_order
        CHECK (
            retired_at IS NULL
            OR retired_at >= published_at
        ),

    CONSTRAINT ck_release_version
        CHECK (
            btrim(release_version) <> ''
        )
);


-- 동일 작품에 현재 채택 결과가 두 개 존재하는 것을 방지한다.

CREATE UNIQUE INDEX uq_current_content_release
ON enrichment.content_release (
    content_id
)
WHERE is_current = TRUE;


-- ============================================================
-- 08. Indexes
-- ============================================================


-- 대기 및 재시도 작업 조회

CREATE INDEX idx_enrichment_job_pending
ON enrichment.extraction_job (
    next_retry_at NULLS FIRST,
    job_id
)
WHERE status IN ('PENDING', 'RETRY');


-- 만료된 작업 점유 확인

CREATE INDEX idx_enrichment_job_lease
ON enrichment.extraction_job (
    lease_until
)
WHERE status = 'RUNNING';


-- 특정 설정의 작업 조회

CREATE INDEX idx_enrichment_job_config
ON enrichment.extraction_job (
    config_id
);


-- 토픽 표기 검색 및 개념 매핑 후보 생성

CREATE INDEX idx_enrichment_topic_name
ON enrichment.topic_candidate (
    normalized_name
);


-- 검증된 직접 근거 조회

CREATE INDEX idx_enrichment_direct_evidence
ON enrichment.candidate_evidence (
    topic_id
)
WHERE source_role = 'direct'
  AND exact_quote = TRUE
  AND quote_valid = TRUE;


-- 작품별 서비스 채택 이력 조회

CREATE INDEX idx_enrichment_release_history
ON enrichment.content_release (
    content_id,
    published_at DESC
);


-- 특정 실행의 채택 여부 조회

CREATE INDEX idx_enrichment_release_run
ON enrichment.content_release (
    run_id
);


-- ============================================================
-- 09. Active Topics View
--
-- 실제 검색 및 탐색에서 사용하는 토픽 조회 View.
--
-- 조건:
--   1. 현재 채택된 실행
--   2. 성공한 실행
--   3. 코드 검증을 통과한 토픽
--   4. 의미 검토에서 보류/거절되지 않은 토픽
--   5. 검증된 직접 근거가 최소 하나 존재
--
-- 작품 유형은 public.content에서 직접 조회한다.
-- 처리 대상 선정 및 기존 실험용 도서 제외는 별도로 관리한다.
-- ============================================================

CREATE VIEW enrichment.active_topics AS

SELECT
    cr.content_id,

    c.content_type::text AS content_type,

    cr.release_id,

    cr.release_version,

    t.topic_id,

    t.run_id,

    t.original_name,

    t.normalized_name,

    t.topic_type,

    t.context_text,

    t.source_keywords,

    t.anchor_concepts,

    t.evidence_level,

    t.confidence,

    t.semantic_review_status

FROM enrichment.content_release cr

JOIN public.content c
    ON c.content_id = cr.content_id

JOIN enrichment.extraction_run r
    ON r.run_id = cr.run_id

JOIN enrichment.topic_candidate t
    ON t.run_id = r.run_id

WHERE cr.is_current = TRUE

  AND r.status = 'SUCCESS'

  AND t.validation_status = 'PASSED'

  AND t.semantic_review_status NOT IN (
      'HELD',
      'REJECTED'
  )

  AND EXISTS (
      SELECT 1
      FROM enrichment.candidate_evidence e
      WHERE e.topic_id = t.topic_id
        AND e.source_role = 'direct'
        AND e.exact_quote = TRUE
        AND e.quote_valid = TRUE
  );


-- ============================================================
-- 10. Documentation
-- ============================================================

COMMENT ON SCHEMA enrichment IS
'LLM semantic topic extraction, provenance, validation and publication';


-- Pipeline Configuration

COMMENT ON COLUMN enrichment.pipeline_config.config_hash IS
'SHA-256 of provider, model, pipeline version, prompt version, prompts, request parameters and output schema version';

COMMENT ON COLUMN enrichment.pipeline_config.model_name IS
'Requested provider model identifier; use exact snapshot when available';


-- Content Input

COMMENT ON COLUMN enrichment.content_input.content_id IS
'Shared catalogue work identifier referencing public.content; not a raw source row identifier';

COMMENT ON COLUMN enrichment.content_input.input_hash IS
'SHA-256 of deterministic JSON serialization of input payload and source snapshot; preserve exact input strings';

COMMENT ON COLUMN enrichment.content_input.input_payload IS
'Actual prepared input supplied to the LLM';

COMMENT ON COLUMN enrichment.content_input.source_snapshot IS
'Input source identifiers, exact source text, source type, role, URL and revision';

COMMENT ON COLUMN enrichment.content_input.audit_payload IS
'Input preparation decisions and excluded or held source material';

COMMENT ON COLUMN enrichment.content_input.toc_chars IS
'Number of table-of-contents characters included in prepared input';


-- Extraction Job

COMMENT ON COLUMN enrichment.extraction_job.attempt_count IS
'Number of claimed application-level execution attempts; provider internal retries may differ';

COMMENT ON COLUMN enrichment.extraction_job.lease_until IS
'Worker lease expiration; expired jobs require recovery before another claim';


-- Extraction Run

COMMENT ON COLUMN enrichment.extraction_run.response_model IS
'Actual model identifier returned by provider, when available';

COMMENT ON COLUMN enrichment.extraction_run.raw_response IS
'Original model response text preserved before parsing or validation';

COMMENT ON COLUMN enrichment.extraction_run.status IS
'SUCCESS means run-level output validation passed; individual topics may still be held or rejected';


-- Topic Candidate

COMMENT ON COLUMN enrichment.topic_candidate.normalized_name IS
'Surface normalization only; align dictionary normalization before concept mapping';

COMMENT ON COLUMN enrichment.topic_candidate.source_keywords IS
'Validated selections from the actual work keyword inventory; used for facet search';

COMMENT ON COLUMN enrichment.topic_candidate.anchor_concepts IS
'LLM-proposed concept relation candidates; not verified or activated graph edges';

COMMENT ON COLUMN enrichment.topic_candidate.context_text IS
'Work-specific context of the extracted semantic topic';

COMMENT ON COLUMN enrichment.topic_candidate.validation_status IS
'Code-level output and evidence validation, not semantic correctness';

COMMENT ON COLUMN enrichment.topic_candidate.semantic_review_status IS
'Separate semantic quality review status; human review is not mandatory for every topic';

COMMENT ON COLUMN enrichment.topic_candidate.confidence IS
'Model-reported confidence category; not a calibrated probability or direct ranking weight';


-- Candidate Evidence

COMMENT ON COLUMN enrichment.candidate_evidence.source_role IS
'Direct evidence or reference material; must match the actual input source role';

COMMENT ON COLUMN enrichment.candidate_evidence.exact_quote IS
'True when the quote occurs verbatim in its declared input source';

COMMENT ON COLUMN enrichment.candidate_evidence.quote_valid IS
'True when the quote matches under the configured exact or normalized comparison policy';

COMMENT ON COLUMN enrichment.candidate_evidence.quote_start IS
'Zero-based character offset in the exact source text supplied to the model';

COMMENT ON COLUMN enrichment.candidate_evidence.quote_end IS
'Exclusive character offset in the exact source text supplied to the model';


-- Content Release

COMMENT ON TABLE enrichment.content_release IS
'Publication history of selected successful runs per work; only one current release is allowed';

COMMENT ON COLUMN enrichment.content_release.release_version IS
'Publication batch or policy version label; historical publications may reuse a version label';

COMMENT ON COLUMN enrichment.content_release.retired_at IS
'Timestamp when a previously current publication was replaced or withdrawn';


-- Active Topics

COMMENT ON VIEW enrichment.active_topics IS
'Current published topics with passed code validation and at least one verified direct evidence record';

COMMIT;