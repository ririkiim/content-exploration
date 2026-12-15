-- Create the historical setting candidate tables written by the extraction worker.
BEGIN;

CREATE TABLE enrichment.setting_candidate (

    setting_id BIGINT
        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,

    run_id BIGINT NOT NULL,

    run_status TEXT NOT NULL DEFAULT 'SUCCESS'
        CHECK (run_status = 'SUCCESS'),

    setting_index INTEGER NOT NULL
        CHECK (setting_index >= 0),

    -- LLM 추출 결과
    original_label TEXT NOT NULL
        CHECK (BTRIM(original_label) <> ''),

    normalized_label TEXT NOT NULL
        CHECK (BTRIM(normalized_label) <> ''),

    role TEXT NOT NULL
        CHECK (role IN ('setting', 'subject')),

    -- 직접 근거
    evidence_source TEXT NOT NULL,

    evidence_quote TEXT NOT NULL
        CHECK (BTRIM(evidence_quote) <> ''),

    source_url TEXT,

    revision_id TEXT,

    label_in_quote BOOLEAN NOT NULL DEFAULT FALSE,

    quote_valid BOOLEAN NOT NULL DEFAULT FALSE,

    quote_start INTEGER,

    quote_end INTEGER,

    -- 추출 결과 검증
    validation_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (
            validation_status IN (
                'PENDING',
                'PASSED',
                'HELD',
                'REJECTED'
            )
        ),

    semantic_review_status TEXT NOT NULL
        DEFAULT 'NOT_REVIEWED'
        CHECK (
            semantic_review_status IN (
                'NOT_REVIEWED',
                'APPROVED',
                'HELD',
                'REJECTED'
            )
        ),

    review_flags JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(review_flags) = 'array'),

    exclusion_reasons JSONB NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(exclusion_reasons) = 'array'),

    raw_setting JSONB NOT NULL
        CHECK (jsonb_typeof(raw_setting) = 'object'),

    -- 이후 시대 사전 매핑
    era_code TEXT,

    mapping_status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (
            mapping_status IN (
                'PENDING',
                'MAPPED',
                'UNMATCHED',
                'AMBIGUOUS',
                'RELATIVE_TIME',
                'EXCLUDED'
            )
        ),

    mapping_note TEXT,

    mapped_at TIMESTAMPTZ,

    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT uq_run_setting_index
        UNIQUE (run_id, setting_index),

    CONSTRAINT fk_setting_successful_run
        FOREIGN KEY (run_id, run_status)
        REFERENCES enrichment.extraction_run(run_id, status),

    CONSTRAINT ck_setting_offsets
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
                AND quote_valid
            )
        ),

    CONSTRAINT ck_setting_passed
        CHECK (
            validation_status <> 'PASSED'
            OR (
                label_in_quote
                AND quote_valid
                AND quote_start IS NOT NULL
                AND quote_end IS NOT NULL
            )
        ),

    CONSTRAINT ck_setting_mapping
        CHECK (
            (
                mapping_status = 'MAPPED'
                AND era_code IS NOT NULL
                AND mapped_at IS NOT NULL
                AND validation_status = 'PASSED'
            )
            OR
            (
                mapping_status <> 'MAPPED'
                AND era_code IS NULL
            )
        )
);

CREATE INDEX idx_setting_pending_mapping
ON enrichment.setting_candidate(setting_id)
WHERE validation_status = 'PASSED'
  AND mapping_status = 'PENDING';

CREATE INDEX idx_setting_era
ON enrichment.setting_candidate(era_code)
WHERE mapping_status = 'MAPPED';

CREATE VIEW enrichment.active_settings AS

SELECT
    cr.content_id,
    cr.release_id,
    sc.*

FROM enrichment.content_release cr

JOIN enrichment.setting_candidate sc
    ON cr.run_id = sc.run_id

WHERE cr.is_current = TRUE
  AND sc.validation_status = 'PASSED'
  AND sc.semantic_review_status NOT IN (
      'HELD',
      'REJECTED'
  );

COMMIT;