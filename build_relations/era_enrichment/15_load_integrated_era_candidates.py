"""
역사 시대 사전 통합 후보 DB 구축.

- 기존 186개 시대 노드 보존 및 역사 범위 보강
- 신규 역사 시대와 숫자 시대 추가
- 기존 concept -> era 매핑 보존
- 신규 전역 개념 매핑 추가
- 작품별 문맥 매핑 별도 관리
- 기존 시대 연결 보류 정책 반영
- 도서 bibliographic noise 정책 유지
- 기존 serving_v1 변경 없음
- API 호출 없음
"""

import json
import hashlib
import subprocess

from pathlib import Path

from era_rules import normalize


ROOT = Path(__file__).resolve().parents[2]

BASE = ROOT / "data/enrichment/era_enrichment"
OUT = BASE / "08_era_extension_v1"

BUILD_ID = "20261127T095456Z_b8187880"

DICTIONARY = (
    ROOT / "build_relations/era_enrichment"
    / "curated/historical_eras_v1.json"
)

DELTA = OUT / "14_era_mapping_delta_v2.json"

SCOPED = (
    OUT / "14_scoped_context_decisions_v2.json"
)

SUMMARY = (
    OUT / "14_mapping_delta_summary_v2.json"
)

VERSION = "era-integration-candidate-v2"


def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def sha256(path):
    return hashlib.sha256(
        path.read_bytes()
    ).hexdigest()


def sql_literal(value):
    return "'" + value.replace("'", "''") + "'"


def main():

    dictionary = read_json(DICTIONARY)
    delta = read_json(DELTA)
    scoped = read_json(SCOPED)
    summary = read_json(SUMMARY)

    # ==========================================
    # 1. 입력 버전 검증
    # ==========================================

    for obj in (dictionary, delta, summary):

        if obj["base_build_id"] != BUILD_ID:

            raise RuntimeError(
                "기존 빌드 ID 불일치"
            )

    if summary.get("policy_revision") != "R1":

        raise RuntimeError(
            "수정된 14번 정책을 먼저 실행할 것"
        )

    invalid_suppressions = [
        row for row in scoped
        if row["suppress_legacy_content_era"]
        and row["mapping_status"]
            != "HOLD_CONFLICT_EVIDENCE"
    ]

    if invalid_suppressions:

        raise RuntimeError(
            "상충 근거 없는 기존 연결 제한 발견"
        )

    dictionary_hash = sha256(DICTIONARY)

    for obj in (delta, summary):

        if obj["dictionary_sha256"] != dictionary_hash:

            raise RuntimeError(
                "역사 사전 해시 불일치"
            )

    if delta["policy_version"] != (
        "era-incremental-mapping-v2"
    ):

        raise RuntimeError(
            "증분 매핑 버전 불일치"
        )

    if len(delta["new_mappings"]) != (
        summary["new_global_mappings"]
    ):

        raise RuntimeError(
            "신규 전역 매핑 개수 불일치"
        )

    if len(scoped) != (
        summary["scoped_memberships_reviewed"]
    ):

        raise RuntimeError(
            "문맥 판정 개수 불일치"
        )

    # ==========================================
    # 2. 통합 별칭 후보
    # ==========================================

    aliases = []

    for era in dictionary["eras"]:

        for alias in era["approved_aliases"]:

            aliases.append({
                "normalized_alias": normalize(alias),
                "era_code": era["era_code"],
                "source": "CURATED_ALIAS",
            })

    for mapping in delta["new_mappings"]:

        if mapping["mapping_method"] == "NUMERIC_RULE":

            aliases.append({
                "normalized_alias": normalize(
                    mapping["concept_label"]
                ),
                "era_code": mapping["era_code"],
                "source": "NUMERIC_RULE",
            })

    held = {

        normalize(x)

        for x in dictionary[
            "context_required_aliases"
        ]
    }

    held.update(

        normalize(x)

        for x in delta["context_policies"]
    )

    held.update(

        normalize(x)

        for x in dictionary["excluded_aliases"]
    )

    manifest = {

        "policy_version": VERSION,

        "base_build_id": BUILD_ID,

        "dictionary_sha256":
            dictionary_hash,

        "delta_sha256":
            sha256(DELTA),

        "scoped_decisions_sha256":
            sha256(SCOPED),

        "summary_sha256":
            sha256(SUMMARY),

        "loader_sha256":
            sha256(Path(__file__)),

        "year_coordinate":
            dictionary["year_coordinate"],

        "service_activated": False,
    }

    payload = {

        "historical_eras":
            dictionary["eras"],

        "new_numeric_nodes":
            delta["new_numeric_nodes"],

        "new_mappings":
            delta["new_mappings"],

        "scoped":
            scoped,

        "aliases":
            aliases,

        "held_aliases":
            sorted(held),

        "display_label_ko":
            delta["display_label_ko"],

        "summary":
            summary,

        "manifest":
            manifest,
    }

    payload_sql = sql_literal(
        json.dumps(
            payload,
            ensure_ascii=False,
        )
    )

    # ==========================================
    # 3. DB 통합 SQL
    # ==========================================

    sql = f"""
BEGIN;

SET LOCAL statement_timeout = '180s';

SET LOCAL lock_timeout = '5s';

SET LOCAL standard_conforming_strings = on;

CREATE SCHEMA IF NOT EXISTS
    serving_integration_v1;


CREATE TEMP TABLE era_extension_input (
    payload jsonb NOT NULL
) ON COMMIT DROP;


INSERT INTO era_extension_input

VALUES ({payload_sql}::jsonb);


-- ==========================================
-- A. 통합 시대 노드
-- ==========================================

CREATE TABLE serving_integration_v1
    .era_node_candidate_v2 AS

WITH historical AS (

    SELECT h.*

    FROM era_extension_input i

    CROSS JOIN LATERAL
        jsonb_to_recordset(
            i.payload -> 'historical_eras'
        ) AS h(

            era_code text,
            canonical_label text,
            era_kind text,

            start_year integer,
            end_year_exclusive integer,

            range_policy text,
            range_basis text,

            intended_range_usage text,

            wikidata_qid_candidate text,
            qid_status text
        )

),

numeric_nodes AS (

    SELECT n.*

    FROM era_extension_input i

    CROSS JOIN LATERAL
        jsonb_to_recordset(
            i.payload -> 'new_numeric_nodes'
        ) AS n(

            era_code text,
            canonical_label text,
            era_kind text,

            start_year integer,
            end_year_exclusive integer,

            precision text,
            parent_era_code text,
            interval_basis text
        )

),

base_nodes AS (

    SELECT *

    FROM serving_v1.era

    WHERE build_id = '{BUILD_ID}'

),

merged AS (

    SELECT

        COALESCE(
            h.era_code,
            b.era_code
        ) AS era_code,

        COALESCE(
            h.canonical_label,
            b.canonical_label
        ) AS canonical_label,

        COALESCE(
            h.era_kind,
            b.era_kind
        ) AS era_kind,

        CASE

            WHEN h.era_code IS NOT NULL
                THEN h.start_year

            ELSE b.start_year

        END AS start_year,

        CASE

            WHEN h.era_code IS NOT NULL
                THEN h.end_year_exclusive

            ELSE b.end_year_exclusive

        END AS end_year_exclusive,

        CASE

            WHEN h.range_policy = 'YEAR_RANGE'
                THEN 'HISTORICAL_YEAR_RANGE'

            WHEN h.range_policy = 'POINT_YEAR'
                THEN 'HISTORICAL_POINT_YEAR'

            WHEN h.range_policy = 'APPROXIMATE'
                THEN 'CONVENTIONAL_YEAR_ENVELOPE'

            WHEN h.range_policy = 'UNRESOLVED'
                THEN 'UNRESOLVED'

            ELSE b.precision

        END AS precision,

        b.parent_era_code,

        COALESCE(
            h.range_basis,
            b.interval_basis
        ) AS interval_basis,

        COALESCE(
            h.range_policy,
            'BASE_PRESERVED'
        ) AS range_policy,

        b.wikidata_qid AS original_wikidata_qid,

        h.wikidata_qid_candidate,

        h.qid_status,

        CASE

            WHEN h.era_code IS NOT NULL

                THEN COALESCE(

                    h.intended_range_usage =
                        'YEAR_FILTER_CANDIDATE',

                    false
                )

            ELSE COALESCE(
                b.year_range_filterable,
                false
            )

        END AS year_range_filter_candidate,

        CASE

            WHEN h.era_code IS NOT NULL

                THEN (
                    h.start_year IS NOT NULL
                    AND h.end_year_exclusive IS NOT NULL
                )

            ELSE COALESCE(
                b.approximate_range_filterable,
                false
            )

        END AS approximate_range_filter_candidate,

        CASE

            WHEN b.era_code IS NULL
                THEN 'NEW_HISTORICAL'

            WHEN h.era_code IS NOT NULL
                THEN 'HISTORICAL_ENRICHMENT'

            ELSE 'BASE_PRESERVED'

        END AS source_layer,

        to_jsonb(b) AS base_evidence,

        to_jsonb(h) AS historical_evidence

    FROM base_nodes b

    FULL OUTER JOIN historical h

        ON h.era_code = b.era_code

    UNION ALL

    SELECT

        n.era_code,
        n.canonical_label,
        n.era_kind,

        n.start_year,
        n.end_year_exclusive,

        n.precision,
        n.parent_era_code,
        n.interval_basis,

        'NUMERIC_RULE',

        NULL::text,
        NULL::text,
        NULL::text,

        true,
        true,

        'NEW_NUMERIC',

        NULL::jsonb,
        to_jsonb(n)

    FROM numeric_nodes n
)

SELECT

    m.*,

    COALESCE(

        i.payload
            -> 'display_label_ko'
            ->> m.era_code,

        m.canonical_label

    ) AS display_label_ko,

    false AS temporal_conflict_eligible,

    false AS service_activated

FROM merged m

CROSS JOIN era_extension_input i;


ALTER TABLE serving_integration_v1
    .era_node_candidate_v2

    ADD PRIMARY KEY (era_code),

    ADD CHECK (

        (
            start_year IS NULL
            AND end_year_exclusive IS NULL
        )

        OR

        (
            start_year IS NOT NULL
            AND end_year_exclusive IS NOT NULL
            AND start_year < end_year_exclusive
        )
    );


-- ==========================================
-- B. 통합 개념 -> 시대 매핑
-- ==========================================

CREATE TABLE serving_integration_v1
    .concept_era_candidate_v2 AS

SELECT

    m.concept_id,
    m.era_code,

    c.concept_label,
    c.search_role,

    'BASE_PRESERVED'::text AS mapping_method,

    m.mapping_status,

    m.content_role,

    to_jsonb(m) AS evidence,

    false AS service_activated

FROM dictionary_v2.concept_era_v1 m

JOIN serving_v1.concept c
    ON c.concept_id = m.concept_id

WHERE m.build_id = '{BUILD_ID}'

UNION ALL

SELECT

    d.concept_id,
    d.era_code,

    c.concept_label,
    c.search_role,

    d.mapping_method,

    'DELTA_CANDIDATE',

    'ERA_ASSOCIATION',

    to_jsonb(d),

    false

FROM era_extension_input i

CROSS JOIN LATERAL
    jsonb_to_recordset(
        i.payload -> 'new_mappings'
    ) AS d(

        concept_id text,
        era_code text,
        mapping_method text
    )

JOIN serving_v1.concept c
    ON c.concept_id = d.concept_id;


ALTER TABLE serving_integration_v1
    .concept_era_candidate_v2

    ADD PRIMARY KEY (concept_id),

    ADD FOREIGN KEY (era_code)

        REFERENCES serving_integration_v1
            .era_node_candidate_v2 (era_code);


-- ==========================================
-- C. 작품별 문맥 매핑
-- ==========================================

CREATE TABLE serving_integration_v1
    .content_era_scoped_candidate_v2 AS

SELECT

    d.content_id,
    d.concept_id,
    d.content_type,
    d.concept_label,

    d.era_code,
    d.existing_era_code,

    d.mapping_status,
    d.mapping_reason,

    d.context_evidence,
    d.conflict_evidence,

    d.suppress_legacy_content_era,

    false AS setting_filter_eligible,

    false AS temporal_conflict_eligible,

    false AS service_activated

FROM era_extension_input i

CROSS JOIN LATERAL
    jsonb_to_recordset(
        i.payload -> 'scoped'
    ) AS d(

        content_id bigint,
        concept_id text,
        content_type text,
        concept_label text,

        era_code text,
        existing_era_code text,

        mapping_status text,
        mapping_reason text,

        context_evidence jsonb,
        conflict_evidence jsonb,

        suppress_legacy_content_era boolean
    );


ALTER TABLE serving_integration_v1
    .content_era_scoped_candidate_v2

    ADD PRIMARY KEY (
        content_id,
        concept_id
    ),

    ADD FOREIGN KEY (era_code)

        REFERENCES serving_integration_v1
            .era_node_candidate_v2 (era_code);


-- ==========================================
-- D. 통합 별칭 후보
-- ==========================================

CREATE TABLE serving_integration_v1
    .era_alias_candidate_v2 AS

WITH aliases AS (

    SELECT

        a.normalized_alias,
        a.era_code,

        a.searchable AS searchable_candidate,

        'BASE_PRESERVED'::text AS source

    FROM dictionary_v2.era_alias_v1 a

    WHERE a.build_id = '{BUILD_ID}'

    UNION ALL

    SELECT

        a.normalized_alias,
        a.era_code,

        true,

        a.source

    FROM era_extension_input i

    CROSS JOIN LATERAL
        jsonb_to_recordset(
            i.payload -> 'aliases'
        ) AS a(

            normalized_alias text,
            era_code text,
            source text
        )

)

SELECT

    a.normalized_alias,
    a.era_code,

    BOOL_OR(
        a.searchable_candidate
    ) AS searchable_candidate,

    BOOL_OR(
        a.searchable_candidate
    )

    AND NOT (

        i.payload -> 'held_aliases'
        ? a.normalized_alias

    ) AS global_mapping_eligible,

    ARRAY_AGG(
        DISTINCT a.source
    ) AS sources

FROM aliases a

CROSS JOIN era_extension_input i

GROUP BY

    a.normalized_alias,
    a.era_code,
    i.payload;


ALTER TABLE serving_integration_v1
    .era_alias_candidate_v2

    ADD PRIMARY KEY (
        normalized_alias,
        era_code
    ),

    ADD FOREIGN KEY (era_code)

        REFERENCES serving_integration_v1
            .era_node_candidate_v2 (era_code);


CREATE UNIQUE INDEX
    era_alias_candidate_v2_global_uidx

ON serving_integration_v1
    .era_alias_candidate_v2 (
        normalized_alias
    )

WHERE global_mapping_eligible;


-- ==========================================
-- E. 작품 -> 시대 통합 후보
-- ==========================================

CREATE TABLE serving_integration_v1
    .content_era_candidate_v2 AS

WITH legacy AS MATERIALIZED (

    SELECT

        e.content_id,
        e.content_type,
        e.concept_id,
        e.setting_id,
        e.era_code,

        e.source_layer,
        e.content_role,
        e.mapping_status,

        e.setting_filter_eligible,

        e.era_association_filter_eligible,

        e.bibliographic_noise_risk,

        e.graph_export_eligible,

        e.rag_text_eligible,

        e.evidence

    FROM serving_v1.content_era e

    WHERE NOT EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .content_era_scoped_candidate_v2 s

        WHERE s.content_id = e.content_id

          AND s.concept_id = e.concept_id

          AND s.existing_era_code = e.era_code

          AND s.suppress_legacy_content_era

          AND e.source_layer IN (

              'existing_keyword_era',

              'book_content_concept',

              'book_setting_association'
          )
    )

),

new_mappings AS MATERIALIZED (

    SELECT *

    FROM serving_integration_v1
        .concept_era_candidate_v2

    WHERE mapping_method <> 'BASE_PRESERVED'

),

memberships AS MATERIALIZED (

    SELECT

        c.content_id,
        c.concept_id

    FROM dictionary_v2
        .v_content_concept_catalogue_v1 c

    JOIN new_mappings m
        ON m.concept_id = c.concept_id

    UNION

    SELECT

        c.content_id,
        c.concept_id

    FROM dictionary_v2
        .book_concept_setting_association_v1 c

    JOIN new_mappings m
        ON m.concept_id = c.concept_id

),

global_links AS (

    SELECT

        c.content_id,

        c.content_type::text,

        m.concept_id,
        m.era_code,

        'era_global_extension'::text
            AS source_layer,

        m.mapping_status,

        m.evidence

    FROM memberships x

    JOIN new_mappings m

        ON m.concept_id = x.concept_id

    JOIN serving_v1.content c

        ON c.content_id = x.content_id

),

scoped_links AS (

    SELECT

        s.content_id,
        s.content_type,
        s.concept_id,
        s.era_code,

        'era_scoped_extension'::text
            AS source_layer,

        s.mapping_status,

        to_jsonb(s) AS evidence

    FROM serving_integration_v1
        .content_era_scoped_candidate_v2 s

    WHERE s.era_code IS NOT NULL

      AND s.existing_era_code IS NULL

),

extension_links AS (

    SELECT * FROM global_links

    UNION ALL

    SELECT * FROM scoped_links

),

checked_links AS (

    SELECT

        e.*,

        (
            e.content_type = 'book'

            AND (

                n.precision = 'YEAR'

                OR n.era_code IN (

                    'CENTURY_20',
                    'CENTURY_21'
                )
            )

        ) AS noise_risk

    FROM extension_links e

    JOIN serving_integration_v1
        .era_node_candidate_v2 n

        ON n.era_code = e.era_code

    WHERE NOT EXISTS (

        SELECT 1

        FROM legacy l

        WHERE l.content_id = e.content_id

          AND l.concept_id = e.concept_id

          AND l.era_code = e.era_code

          AND l.era_association_filter_eligible
    )

)

SELECT

    l.*,

    false AS traversal_eligible,

    false AS service_activated

FROM legacy l

UNION ALL

SELECT

    n.content_id,
    n.content_type,
    n.concept_id,

    NULL::bigint,

    n.era_code,

    n.source_layer,

    'ERA_ASSOCIATION',

    n.mapping_status,

    false,

    true,

    n.noise_risk,

    NOT n.noise_risk,

    NOT n.noise_risk,

    n.evidence,

    false,

    false

FROM checked_links n;


CREATE INDEX era_content_candidate_v2_content_idx

ON serving_integration_v1
    .content_era_candidate_v2 (
        content_id,
        era_code
    );


CREATE INDEX era_content_candidate_v2_era_idx

ON serving_integration_v1
    .content_era_candidate_v2 (
        era_code,
        content_id
    );


-- ==========================================
-- F. 빌드 manifest
-- ==========================================

CREATE TABLE serving_integration_v1
    .era_integration_manifest_v2 AS

SELECT

    payload -> 'manifest' AS manifest,

    payload -> 'summary' AS input_summary,

    CURRENT_TIMESTAMP AS created_at

FROM era_extension_input;


-- ==========================================
-- G. 무결성 검증
-- ==========================================

DO $validation$

DECLARE

    expected jsonb;

    actual_count bigint;

BEGIN

    SELECT payload -> 'summary'

    INTO expected

    FROM era_extension_input;


    SELECT COUNT(*)

    INTO actual_count

    FROM serving_integration_v1
        .era_node_candidate_v2;

    IF actual_count <>

        (expected ->> 'projected_era_nodes')::bigint

    THEN

        RAISE EXCEPTION
            '시대 노드 개수 불일치: %',
            actual_count;

    END IF;


    SELECT COUNT(*)

    INTO actual_count

    FROM serving_integration_v1
        .concept_era_candidate_v2;

    IF actual_count <> (

        (expected ->> 'existing_mappings_preserved')::bigint

        +

        (expected ->> 'new_global_mappings')::bigint

    )

    THEN

        RAISE EXCEPTION
            '개념 매핑 개수 불일치: %',
            actual_count;

    END IF;


    SELECT COUNT(*)

    INTO actual_count

    FROM serving_integration_v1
        .content_era_scoped_candidate_v2;

    IF actual_count <>

        (expected ->> 'scoped_memberships_reviewed')::bigint

    THEN

        RAISE EXCEPTION
            '문맥 판정 개수 불일치';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .era_node_candidate_v2 n

        LEFT JOIN serving_integration_v1
            .era_node_candidate_v2 p

            ON p.era_code = n.parent_era_code

        WHERE n.parent_era_code IS NOT NULL

          AND p.era_code IS NULL

    )

    THEN

        RAISE EXCEPTION
            '상위 시대 노드 누락';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .content_era_candidate_v2 e

        LEFT JOIN serving_integration_v1
            .era_node_candidate_v2 n

            ON n.era_code = e.era_code

        LEFT JOIN serving_v1.content c

            ON c.content_id = e.content_id

        WHERE n.era_code IS NULL

           OR c.content_id IS NULL

           OR c.content_type::text <> e.content_type

    )

    THEN

        RAISE EXCEPTION
            '작품-시대 endpoint 오류';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .concept_era_candidate_v2 m

        JOIN serving_integration_v1
            .content_era_scoped_candidate_v2 s

            ON s.concept_id = m.concept_id

        WHERE m.mapping_method <> 'BASE_PRESERVED'

    )

    THEN

        RAISE EXCEPTION
            '문맥 의존 개념 전역 매핑 오류';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .content_era_candidate_v2 e

        WHERE e.source_layer IN (

            'era_global_extension',

            'era_scoped_extension'
        )

        AND (

            e.setting_filter_eligible

            OR e.traversal_eligible

            OR e.service_activated

        )

    )

    THEN

        RAISE EXCEPTION
            '신규 관계 자동 활성화 오류';

    END IF;


    IF EXISTS (

        SELECT 1

        FROM serving_integration_v1
            .content_era_candidate_v2 e

        JOIN serving_integration_v1
            .content_era_scoped_candidate_v2 s

            ON s.content_id = e.content_id

           AND s.concept_id = e.concept_id

           AND s.existing_era_code = e.era_code

        WHERE s.suppress_legacy_content_era

          AND e.source_layer IN (

              'existing_keyword_era',

              'book_content_concept',

              'book_setting_association'
          )

    )

    THEN

        RAISE EXCEPTION
            '기존 시대 보류 정책 미반영';

    END IF;


    RAISE NOTICE '통합 후보 무결성 검사 통과';

END;

$validation$;


-- ==========================================
-- H. 통합 결과 집계
-- ==========================================

SELECT

    source_layer,

    COUNT(*) AS era_nodes

FROM serving_integration_v1
    .era_node_candidate_v2

GROUP BY source_layer

ORDER BY source_layer;


SELECT

    range_policy,

    COUNT(*) AS era_nodes,

    COUNT(*) FILTER (

        WHERE year_range_filter_candidate

    ) AS year_filter_candidates,

    COUNT(*) FILTER (

        WHERE approximate_range_filter_candidate

    ) AS approximate_filter_candidates

FROM serving_integration_v1
    .era_node_candidate_v2

GROUP BY range_policy

ORDER BY range_policy;


SELECT

    mapping_method,

    COUNT(*) AS concept_mappings

FROM serving_integration_v1
    .concept_era_candidate_v2

GROUP BY mapping_method

ORDER BY mapping_method;


SELECT

    content_type,

    source_layer,

    COUNT(*) AS evidence_rows,

    COUNT(DISTINCT (

        content_id,
        era_code

    )) AS distinct_work_era_pairs,

    COUNT(*) FILTER (

        WHERE graph_export_eligible

    ) AS graph_candidates

FROM serving_integration_v1
    .content_era_candidate_v2

GROUP BY content_type, source_layer

ORDER BY content_type, source_layer;


-- ==========================================
-- I. 실제 고유 작품-시대 관계 증가량
-- ==========================================

WITH old_pairs AS MATERIALIZED (

    SELECT DISTINCT

        content_id,
        content_type,
        era_code

    FROM serving_v1.content_era

    WHERE graph_export_eligible

),

new_pairs AS MATERIALIZED (

    SELECT DISTINCT

        content_id,
        content_type,
        era_code

    FROM serving_integration_v1
        .content_era_candidate_v2

    WHERE graph_export_eligible

),

comparison AS (

    SELECT

        COALESCE(
            o.content_type,
            n.content_type
        ) AS content_type,

        o.content_id IS NOT NULL
            AS existed_before,

        n.content_id IS NOT NULL
            AS exists_after

    FROM old_pairs o

    FULL OUTER JOIN new_pairs n

        ON n.content_id = o.content_id

       AND n.era_code = o.era_code

       AND n.content_type = o.content_type

)

SELECT

    content_type,

    COUNT(*) FILTER (

        WHERE existed_before

    ) AS before_pairs,

    COUNT(*) FILTER (

        WHERE exists_after

    ) AS after_pairs,

    COUNT(*) FILTER (

        WHERE NOT existed_before
          AND exists_after

    ) AS added_pairs,

    COUNT(*) FILTER (

        WHERE existed_before
          AND NOT exists_after

    ) AS removed_pairs

FROM comparison

GROUP BY content_type

ORDER BY content_type;



-- FINAL_R1_VALIDATION

-- 기존 관계 제한 이력 보존
CREATE TABLE serving_integration_v1
    .era_suppression_audit_v2 AS

SELECT
    e.*,
    'SUPPRESSED'::text AS suppression_status,
    s.mapping_status AS suppression_reason,
    s.conflict_evidence AS suppression_evidence

FROM serving_v1.content_era e

JOIN serving_integration_v1
    .content_era_scoped_candidate_v2 s

    ON s.content_id = e.content_id
   AND s.concept_id = e.concept_id
   AND s.existing_era_code = e.era_code

WHERE s.suppress_legacy_content_era

  AND e.source_layer IN (
      'existing_keyword_era',
      'book_content_concept',
      'book_setting_association'
  );


DO $final_validation$

DECLARE

    expected jsonb;
    actual_count bigint;

BEGIN

    SELECT payload -> 'summary'
    INTO expected
    FROM era_extension_input;

    -- 1. 실제 CHECK 제약 확인

    IF NOT EXISTS (

        SELECT 1
        FROM pg_constraint

        WHERE conrelid =
            'serving_integration_v1.era_node_candidate_v2'
            ::regclass

          AND contype = 'c'
          AND convalidated

          AND POSITION(
              'start_year < end_year_exclusive'
              IN pg_get_constraintdef(oid)
          ) > 0

    ) THEN

        RAISE EXCEPTION
            '시대 범위 CHECK 제약 검증 실패';

    END IF;


    -- 2. 전역 매핑 membership 수 확인

    WITH mappings AS (

        SELECT concept_id

        FROM serving_integration_v1
            .concept_era_candidate_v2

        WHERE mapping_method <> 'BASE_PRESERVED'

    ),

    memberships AS (

        SELECT c.content_id, c.concept_id

        FROM dictionary_v2
            .v_content_concept_catalogue_v1 c

        JOIN mappings m
          ON m.concept_id = c.concept_id

        UNION

        SELECT c.content_id, c.concept_id

        FROM dictionary_v2
            .book_concept_setting_association_v1 c

        JOIN mappings m
          ON m.concept_id = c.concept_id

    )

    SELECT COUNT(*)
    INTO actual_count

    FROM memberships m

    JOIN serving_v1.content c
      ON c.content_id = m.content_id;

    IF actual_count <>
        (expected ->> 'new_global_mapping_memberships')::bigint

    THEN

        RAISE EXCEPTION
            '전역 membership 불일치: %',
            actual_count;

    END IF;


    -- 3. 작품별 문맥 매핑 수 확인

    SELECT COUNT(*)
    INTO actual_count

    FROM serving_integration_v1
        .content_era_scoped_candidate_v2

    WHERE era_code IS NOT NULL;

    IF actual_count <>
        (expected ->> 'scoped_mapped_memberships')::bigint

    THEN

        RAISE EXCEPTION
            '작품별 매핑 수 불일치: %',
            actual_count;

    END IF;


    -- 4. 기존 관계 제한 이력 검증

    SELECT COUNT(DISTINCT (
        content_id,
        concept_id,
        era_code
    ))

    INTO actual_count

    FROM serving_integration_v1
        .era_suppression_audit_v2;

    IF actual_count <>
        (expected ->> 'legacy_content_era_suppression_candidates')::bigint

    THEN

        RAISE EXCEPTION
            '기존 관계 제한 개수 불일치: %',
            actual_count;

    END IF;


    -- 5. manifest 최종 검증 기록

    UPDATE serving_integration_v1
        .era_integration_manifest_v2

    SET manifest = manifest || jsonb_build_object(

        'mapping_policy_sha256',
            expected ->> 'mapping_policy_sha256',

        'policy_revision', 'R1',

        'db_constraint_verified', true,

        'membership_counts_verified', true,

        'suppression_audit_verified', true,

        'service_activated', false
    );

    RAISE NOTICE
        '최종 R1 무결성 검증 통과';

END;

$final_validation$;


SELECT
    content_id,
    concept_id,
    era_code,
    suppression_status,
    suppression_reason

FROM serving_integration_v1
    .era_suppression_audit_v2

ORDER BY content_id;


SELECT jsonb_pretty(manifest)

FROM serving_integration_v1
    .era_integration_manifest_v2;


COMMIT;
"""

    # ==========================================
    # 4. 실행 SQL 저장
    # ==========================================

    sql_path = OUT / "15_load_era_candidates_v2.sql"

    sql_path.write_text(
        sql,
        encoding="utf-8",
    )

    print("=== ERA INTEGRATION ===", flush=True)

    print(
        json.dumps(
            manifest,
            ensure_ascii=False,
            indent=2,
        ),
        flush=True,
    )

    print(
        "실행 SQL:", sql_path,
        flush=True,
    )

    # ==========================================
    # 5. PostgreSQL 실행
    # ==========================================

    subprocess.run(

        [
            "docker", "exec", "-i",

            "content-exploration-pgdatabase-1",

            "psql",

            "-X",

            "-v", "ON_ERROR_STOP=1",

            "-P", "pager=off",

            "-U", "root",

            "-d", "content_exploration",
        ],

        input=sql,

        text=True,

        check=True,
    )

    print("\n통합 후보 DB 구축 완료")

    print("기존 serving_v1 변경 없음")

    print("서비스 활성화 없음")


if __name__ == "__main__":
    main()