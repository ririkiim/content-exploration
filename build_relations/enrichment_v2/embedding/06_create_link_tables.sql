BEGIN;

SET LOCAL lock_timeout = '5s';

-- ==================================================
-- 01. 후보 생성 실행 이력
-- ==================================================

CREATE TABLE enrichment.concept_link_run (

    run_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    run_key text NOT NULL UNIQUE,

    snapshot_id text NOT NULL,

    pipeline_version text NOT NULL,

    embedding_model text NOT NULL,

    role_version text NOT NULL,

    dictionary_concept_count integer NOT NULL
        CHECK (dictionary_concept_count >= 0),

    searchable_concept_count integer NOT NULL
        CHECK (searchable_concept_count >= 0),

    topic_count integer NOT NULL
        CHECK (topic_count >= 0),

    candidate_count integer NOT NULL
        CHECK (candidate_count >= 0),

    input_manifest jsonb NOT NULL,

    parameters jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now(),

    CHECK (
        searchable_concept_count
        <= dictionary_concept_count
    )
);


-- ==================================================
-- 02. 토픽-개념 관계 후보
-- ==================================================

CREATE TABLE enrichment.topic_concept_candidate (

    candidate_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    topic_id bigint NOT NULL
        REFERENCES enrichment.topic_candidate(topic_id),

    concept_id text NOT NULL
        REFERENCES dictionary_v2.concept(concept_id),

    first_run_id bigint NOT NULL
        REFERENCES enrichment.concept_link_run(run_id),

    status text NOT NULL DEFAULT 'CANDIDATE'
        CHECK (status = 'CANDIDATE'),

    created_at timestamptz NOT NULL DEFAULT now(),

    UNIQUE (topic_id, concept_id)
);

CREATE INDEX idx_topic_concept_candidate_concept
    ON enrichment.topic_concept_candidate(concept_id);


-- ==================================================
-- 03. 실행별 발견 근거
-- ==================================================

CREATE TABLE enrichment.topic_concept_evidence (

    evidence_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    candidate_id bigint NOT NULL
        REFERENCES enrichment.topic_concept_candidate(
            candidate_id
        ),

    run_id bigint NOT NULL
        REFERENCES enrichment.concept_link_run(run_id),

    method text NOT NULL
        CHECK (
            method IN (
                'SEMANTIC',
                'EXACT',
                'NORMALIZED',
                'SOURCE_KEYWORD',
                'WIKIDATA_SEARCH'
            )
        ),

    candidate_tier text
        CHECK (
            candidate_tier IN (
                'STRONG',
                'WEAK',
                'BELOW_THRESHOLD'
            )
        ),

    rrf_rank integer
        CHECK (rrf_rank > 0),

    rrf_score double precision
        CHECK (rrf_score >= 0),

    name_similarity double precision,

    anchor_similarity double precision,

    concept_df integer
        CHECK (concept_df >= 0),

    concept_idf double precision
        CHECK (concept_idf >= 0),

    is_existing_content_concept boolean NOT NULL,

    evidence_payload jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now(),

    UNIQUE (candidate_id, run_id, method),

    CHECK (
        method = 'SEMANTIC'
        OR (
            candidate_tier IS NULL
            AND rrf_rank IS NULL
            AND rrf_score IS NULL
            AND name_similarity IS NULL
            AND anchor_similarity IS NULL
        )
    )
);

CREATE INDEX idx_topic_concept_evidence_run
    ON enrichment.topic_concept_evidence(run_id);


-- ==================================================
-- 04. 채택 정책 버전
-- ==================================================

CREATE TABLE enrichment.concept_link_policy (

    policy_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    policy_version text NOT NULL UNIQUE,

    policy_stage text NOT NULL
        CHECK (
            policy_stage IN (
                'PREREGISTERED',
                'FINALIZED'
            )
        ),

    parent_policy_id bigint
        REFERENCES enrichment.concept_link_policy(
            policy_id
        ),

    role_version text NOT NULL,

    rules jsonb NOT NULL,

    selection_criteria jsonb NOT NULL,

    selected_parameters jsonb,

    evaluation_summary jsonb,

    created_at timestamptz NOT NULL DEFAULT now(),

    CHECK (
        (
            policy_stage = 'PREREGISTERED'
            AND parent_policy_id IS NULL
            AND selected_parameters IS NULL
        )
        OR
        (
            policy_stage = 'FINALIZED'
            AND parent_policy_id IS NOT NULL
            AND selected_parameters IS NOT NULL
        )
    )
);


-- ==================================================
-- 05. 평가 실험 정보
-- ==================================================

CREATE TABLE enrichment.concept_link_evaluation (

    evaluation_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    evaluation_key text NOT NULL UNIQUE,

    run_id bigint NOT NULL
        REFERENCES enrichment.concept_link_run(run_id),

    policy_id bigint NOT NULL
        REFERENCES enrichment.concept_link_policy(
            policy_id
        ),

    sampling_seed bigint NOT NULL,

    requested_sample_size integer NOT NULL
        CHECK (requested_sample_size > 0),

    sampling_plan jsonb NOT NULL,

    population_summary jsonb NOT NULL,

    prompt_version text NOT NULL,

    rubric jsonb NOT NULL,

    frozen_at timestamptz,

    created_at timestamptz NOT NULL DEFAULT now()
);


-- ==================================================
-- 06. 고정 평가 표본
-- ==================================================

CREATE TABLE enrichment.concept_link_sample (

    sample_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    evaluation_id bigint NOT NULL
        REFERENCES enrichment.concept_link_evaluation(
            evaluation_id
        ),

    candidate_id bigint NOT NULL
        REFERENCES enrichment.topic_concept_candidate(
            candidate_id
        ),

    sample_key text NOT NULL,

    stratum text NOT NULL,

    stratum_population integer NOT NULL
        CHECK (stratum_population > 0),

    blind_payload jsonb NOT NULL,

    audit_payload jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now(),

    UNIQUE (evaluation_id, candidate_id),

    UNIQUE (evaluation_id, sample_key)
);


-- ==================================================
-- 07. GPT 및 사람의 표본 평가 결과
-- ==================================================

CREATE TABLE enrichment.concept_link_review (

    review_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    sample_id bigint NOT NULL
        REFERENCES enrichment.concept_link_sample(
            sample_id
        ),

    reviewer_type text NOT NULL
        CHECK (
            reviewer_type IN ('LLM', 'HUMAN')
        ),

    reviewer_id text NOT NULL,

    model_name text,

    prompt_version text,

    verdict text NOT NULL
        CHECK (
            verdict IN (
                'DIRECT',
                'INDIRECT',
                'IRRELEVANT',
                'UNCERTAIN'
            )
        ),

    reason text NOT NULL,

    raw_response jsonb,

    created_at timestamptz NOT NULL DEFAULT now(),

    UNIQUE (sample_id, reviewer_type, reviewer_id),

    CHECK (
        reviewer_type <> 'LLM'
        OR (
            model_name IS NOT NULL
            AND prompt_version IS NOT NULL
        )
    )
);


-- ==================================================
-- 08. 정책별 채택 결정
-- ==================================================

CREATE TABLE enrichment.concept_link_decision (

    decision_id bigint GENERATED ALWAYS AS IDENTITY
        PRIMARY KEY,

    candidate_id bigint NOT NULL
        REFERENCES enrichment.topic_concept_candidate(
            candidate_id
        ),

    policy_id bigint NOT NULL
        REFERENCES enrichment.concept_link_policy(
            policy_id
        ),

    evidence_run_id bigint NOT NULL
        REFERENCES enrichment.concept_link_run(run_id),

    status text NOT NULL
        CHECK (
            status IN (
                'ACCEPTED',
                'HELD',
                'REJECTED'
            )
        ),

    rule_id text NOT NULL
        CHECK (
            rule_id IN (
                'R0', 'R1', 'R2', 'R3',
                'R4', 'R5', 'R6'
            )
        ),

    reason text NOT NULL,

    representative_candidate_id bigint
        REFERENCES enrichment.topic_concept_candidate(
            candidate_id
        ),

    decision_payload jsonb NOT NULL,

    created_at timestamptz NOT NULL DEFAULT now(),

    UNIQUE (candidate_id, policy_id),

    CHECK (
        representative_candidate_id IS NULL
        OR representative_candidate_id <> candidate_id
    )
);

CREATE INDEX idx_concept_link_decision_policy_status
    ON enrichment.concept_link_decision(
        policy_id,
        status
    );


-- ==================================================
-- 09. 현재 서비스 정책
-- ==================================================

CREATE TABLE enrichment.concept_link_active_policy (

    singleton_id integer PRIMARY KEY DEFAULT 1
        CHECK (singleton_id = 1),

    policy_id bigint NOT NULL
        REFERENCES enrichment.concept_link_policy(
            policy_id
        ),

    activated_at timestamptz NOT NULL DEFAULT now()
);


COMMIT;