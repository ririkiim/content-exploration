# Database writes for the extraction queue: inputs, runs, topics, settings and content releases.

import unicodedata

from psycopg import sql
from psycopg.types.json import Jsonb

from enrichment.extraction.content_policy_guard import require_input_eligible


# ============================================================
# 01. 공통 설정
# ============================================================

RELATIVE_TIME_LABELS = {
    "현재",
    "과거",
    "미래",
    "당시",
    "그 시절",
    "오늘날",
    "요즘",
    "지금",
    "옛날",
    "동시대",
}

TOPIC_FIELDS = (
    "topic_index",
    "original_name",
    "normalized_name",
    "topic_type",
    "context_text",
    "source_keywords",
    "anchor_concepts",
    "evidence_level",
    "confidence",
    "validation_status",
    "semantic_review_status",
    "review_flags",
    "exclusion_reasons",
    "raw_topic",
)

EVIDENCE_FIELDS = (
    "source_id",
    "source_type",
    "source_role",
    "source_url",
    "source_revision_id",
    "evidence_quote",
    "evidence_explanation",
    "exact_quote",
    "quote_valid",
    "quote_start",
    "quote_end",
    "validation_flags",
)

SETTING_FIELDS = (
    "setting_index",
    "original_label",
    "normalized_label",
    "role",
    "evidence_source",
    "evidence_quote",
    "source_url",
    "revision_id",
    "label_in_quote",
    "quote_valid",
    "quote_start",
    "quote_end",
    "validation_status",
    "semantic_review_status",
    "review_flags",
    "exclusion_reasons",
    "raw_setting",
)


# ============================================================
# 02. 공통 INSERT
# ============================================================

def adapt(value):

    if isinstance(value, (dict, list)):
        return Jsonb(value)

    return value


def insert_row(cur, table, values, pk):

    query = sql.SQL("""
        INSERT INTO enrichment.{table} (
            {columns}
        )
        VALUES (
            {placeholders}
        )
        RETURNING {pk}
    """).format(
        table=sql.Identifier(table),

        columns=sql.SQL(", ").join(
            map(sql.Identifier, values.keys())
        ),

        placeholders=sql.SQL(", ").join(
            sql.Placeholder()
            for _ in values
        ),

        pk=sql.Identifier(pk),
    )

    cur.execute(
        query,
        tuple(
            adapt(v)
            for v in values.values()
        ),
    )

    return cur.fetchone()[pk]


# ============================================================
# 03. 입력 저장 및 중복 방지
# ============================================================

def save_input(cur, record):

    audit = {
        **record["audit_payload"],

        "keyword_mapping_hash": (
            record["keyword_mapping_hash"]
        ),
    }

    values = {
        "content_id": record["content_id"],
        "input_schema_version": (
            record["input_schema_version"]
        ),
        "input_hash": record["input_hash"],
        "input_payload": record["input_payload"],
        "source_snapshot": record["source_snapshot"],
        "audit_payload": audit,
        "description_chars": record["description_chars"],
        "wiki_chars": record["wiki_chars"],
        "toc_chars": record["toc_chars"],
    }

    cur.execute(
        """
        INSERT INTO enrichment.content_input (
            content_id,
            input_schema_version,
            input_hash,
            input_payload,
            source_snapshot,
            audit_payload,
            description_chars,
            wiki_chars,
            toc_chars
        )
        VALUES (
            %(content_id)s,
            %(input_schema_version)s,
            %(input_hash)s,
            %(input_payload)s,
            %(source_snapshot)s,
            %(audit_payload)s,
            %(description_chars)s,
            %(wiki_chars)s,
            %(toc_chars)s
        )
        ON CONFLICT (
            content_id,
            input_schema_version,
            input_hash
        )
        DO NOTHING
        """,
        {
            k: adapt(v)
            for k, v in values.items()
        },
    )

    cur.execute(
        """
        SELECT *
        FROM enrichment.content_input
        WHERE content_id = %s
          AND input_schema_version = %s
          AND input_hash = %s
        """,
        (
            record["content_id"],
            record["input_schema_version"],
            record["input_hash"],
        ),
    )

    row = cur.fetchone()

    if row is None:
        raise RuntimeError("입력 저장 실패")

    for field in (
        "input_payload",
        "source_snapshot",
        "description_chars",
        "wiki_chars",
        "toc_chars",
    ):

        if row[field] != values[field]:
            raise ValueError(
                f"기존 입력 불일치: {field}"
            )

    stored_mapping_hash = row[
        "audit_payload"
    ].get("keyword_mapping_hash")

    if stored_mapping_hash != record[
        "keyword_mapping_hash"
    ]:
        raise ValueError(
            "동일 입력에 서로 다른 키워드 매핑 존재"
        )

    old_map = row["audit_payload"][
        "keyword_selection"
    ]["keyword_map"]

    new_map = record["audit_payload"][
        "keyword_selection"
    ]["keyword_map"]

    if old_map != new_map:
        raise ValueError(
            "키워드 매핑 스냅샷 변경 감지"
        )

    return row["input_id"]


# ============================================================
# 04. 추출 작업 등록
# ============================================================

class ActiveReleaseExists(RuntimeError):
    pass


class ExtractionConfigConflict(RuntimeError):
    pass


def get_or_create_job(
    cur,
    input_id,
    config_id,
):

    require_input_eligible(cur, input_id)

    cur.execute(
        '''
        SELECT content_id
        FROM enrichment.content_input
        WHERE input_id = %s
        ''',
        (input_id,),
    )
    content_id = cur.fetchone()["content_id"]

    cur.execute(
        '''
        SELECT pg_advisory_xact_lock(
            hashtextextended(
                'enrichment.extraction.content:' || %s::text,
                0
            )
        )
        ''',
        (content_id,),
    )

    cur.execute(
        '''
        SELECT 1
        FROM enrichment.content_release
        WHERE content_id = %s
          AND is_current
        ''',
        (content_id,),
    )

    if cur.fetchone():
        return None

    cur.execute(
        '''
        SELECT j.*
        FROM enrichment.extraction_job j
        JOIN enrichment.content_input i USING (input_id)
        WHERE i.content_id = %s
          AND j.status IN ('PENDING', 'RUNNING', 'RETRY')
        ORDER BY
            CASE WHEN j.status = 'RUNNING' THEN 0 ELSE 1 END,
            j.job_id
        LIMIT 1
        FOR UPDATE OF j
        ''',
        (content_id,),
    )

    existing = cur.fetchone()

    if existing:
        if existing["config_id"] != config_id:
            raise ExtractionConfigConflict(
                f"content={content_id}: existing job={existing['job_id']} "
                f"config={existing['config_id']}, requested={config_id}"
            )
        return existing

    cur.execute(
        """
        INSERT INTO enrichment.extraction_job (
            input_id,
            config_id
        )
        VALUES (%s, %s)
        ON CONFLICT (input_id, config_id)
        DO NOTHING
        """,
        (input_id, config_id),
    )

    cur.execute(
        """
        SELECT *
        FROM enrichment.extraction_job
        WHERE input_id = %s
          AND config_id = %s
        FOR UPDATE
        """,
        (input_id, config_id),
    )

    return cur.fetchone()


# ============================================================
# 05. 검증된 토픽 및 근거 저장
# ============================================================

def save_topics(cur, run_id, topics):

    topic_count = 0
    evidence_count = 0

    for topic in topics:

        # 비정상 결과는 실행 원본에 보존
        if topic["validation_status"] != "PASSED":
            continue

        values = {
            field: topic[field]
            for field in TOPIC_FIELDS
        }

        topic_id = insert_row(
            cur,
            "topic_candidate",
            {
                "run_id": run_id,
                **values,
            },
            "topic_id",
        )

        topic_count += 1

        for evidence in topic["evidence_records"]:

            if not evidence["quote_valid"]:
                continue

            values = {
                field: evidence[field]
                for field in EVIDENCE_FIELDS
            }

            insert_row(
                cur,
                "candidate_evidence",
                {
                    "topic_id": topic_id,
                    **values,
                },
                "evidence_id",
            )

            evidence_count += 1

    return topic_count, evidence_count


# ============================================================
# 06. 시대정보 저장
# ============================================================

def normalize_time_label(label):

    return " ".join(
        unicodedata.normalize(
            "NFKC", label
        ).strip().split()
    )


def save_settings(cur, run_id, settings):

    setting_count = 0
    relative_count = 0

    for setting in settings:

        if setting["validation_status"] != "PASSED":
            continue

        values = {
            field: setting[field]
            for field in SETTING_FIELDS
        }

        label = normalize_time_label(
            setting["normalized_label"]
        )

        is_relative = (
            label in RELATIVE_TIME_LABELS
        )

        mapping_status = (
            "RELATIVE_TIME"
            if is_relative
            else "PENDING"
        )

        insert_row(
            cur,
            "setting_candidate",
            {
                "run_id": run_id,
                **values,
                "era_code": None,
                "mapping_status": mapping_status,
                "mapping_note": (
                    "절대 시대 매핑 제외: 상대 시간 표현"
                    if is_relative
                    else None
                ),
            },
            "setting_id",
        )

        setting_count += 1

        if is_relative:
            relative_count += 1

    return setting_count, relative_count


# ============================================================
# 07. 성공 결과 게시
# ============================================================

def publish_release(
    cur,
    content_id,
    input_id,
    job_id,
    run_id,
    release_version,
    replace_current=False,
):

    # 동일 작품의 게시 작업 직렬화
    cur.execute(
        """
        SELECT content_id
        FROM enrichment.lock_content(%s)
        """,
        (content_id,),
    )

    if cur.fetchone() is None:
        raise ValueError(
            f"작품 없음: {content_id}"
        )

    cur.execute(
        """
        SELECT release_id, run_id
        FROM enrichment.content_release
        WHERE content_id = %s
          AND is_current = TRUE
        """,
        (content_id,),
    )

    current = cur.fetchone()

    if current:

        if current["run_id"] == run_id:
            return current["release_id"]

        if not replace_current:
            raise ActiveReleaseExists(
                "다른 활성 Release 존재. "
                "자동 덮어쓰기 금지"
            )

        cur.execute(
            """
            UPDATE enrichment.content_release
            SET is_current = FALSE,
                retired_at = NOW()
            WHERE release_id = %s
            """,
            (current["release_id"],),
        )

    return insert_row(
        cur,
        "content_release",
        {
            "content_id": content_id,
            "input_id": input_id,
            "job_id": job_id,
            "run_id": run_id,
            "release_version": release_version,
        },
        "release_id",
    )