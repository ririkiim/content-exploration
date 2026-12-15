# Bulk insert of preparation/extraction jobs with policy checks and duplicate protection.

from collections import Counter

from psycopg.types.json import Jsonb

from .content_policy_guard import ContentPolicyDenied


BATCH_SIZE = 500


def require_eligible_many(cur, content_ids):
    ids = sorted(set(content_ids))

    if not ids:
        return

    cur.execute(
        """
        SELECT c.content_id
        FROM public.content c
        WHERE c.content_id = ANY(%s)
          AND content_policy_v1.is_eligible(
              c.content_id, 'enrichment'
          ) IS TRUE
        """,
        (ids,),
    )

    allowed = {r["content_id"] for r in cur.fetchall()}
    denied = set(ids) - allowed

    if denied:
        raise ContentPolicyDenied(
            f"CONTENT_POLICY_DENIED: "
            f"count={len(denied)}, sample={sorted(denied)[:10]}"
        )


def insert_extraction(cur, rows):
    cur.execute(
        """
        INSERT INTO enrichment.extraction_job (
            input_id, config_id, status
        )
        SELECT
            r.input_id, r.config_id, 'PENDING'
        FROM jsonb_populate_recordset(
            NULL::enrichment.extraction_job,
            %s::jsonb
        ) r
        ON CONFLICT (input_id, config_id)
        DO NOTHING
        """,
        (Jsonb(rows),),
    )

    return cur.rowcount


def insert_preparation(cur, rows):
    cur.execute(
        """
        INSERT INTO enrichment.preparation_job (
            content_id,
            priority,
            priority_group,
            trigger_source,
            wiki_policy,
            audit_payload
        )
        SELECT
            r.content_id,
            r.priority,
            r.priority_group,
            r.trigger_source,
            r.wiki_policy,
            r.audit_payload
        FROM jsonb_populate_recordset(
            NULL::enrichment.preparation_job,
            %s::jsonb
        ) r
        ON CONFLICT (content_id)
        WHERE status IN (
            'PENDING', 'RUNNING', 'RETRY'
        )
        DO NOTHING
        RETURNING content_id
        """,
        (Jsonb(rows),),
    )

    return {r["content_id"] for r in cur.fetchall()}


def update_priority(cur, rows):
    if not rows:
        return 0

    cur.execute(
        """
        UPDATE enrichment.preparation_job p
        SET priority = r.priority,
            priority_group = r.priority_group,
            trigger_source = r.trigger_source,
            updated_at = NOW()
        FROM jsonb_populate_recordset(
            NULL::enrichment.preparation_job,
            %s::jsonb
        ) r
        WHERE p.content_id = r.content_id
          AND p.status IN ('PENDING', 'RETRY')
          AND p.priority > r.priority
        """,
        (Jsonb(rows),),
    )

    return cur.rowcount


def bulk_enqueue(
    cur,
    rows,
    stage,
    promote_priority=False,
):
    if stage not in ("preparation", "extraction"):
        raise ValueError(f"Unknown stage: {stage}")

    ids = [r["content_id"] for r in rows]

    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate content_id in batch")

    stats = Counter()

    for start in range(0, len(rows), BATCH_SIZE):
        batch = rows[start:start + BATCH_SIZE]

        require_eligible_many(
            cur,
            [r["content_id"] for r in batch],
        )

        if stage == "extraction":
            inserted = insert_extraction(cur, batch)
            updated = 0

        else:
            inserted_ids = insert_preparation(cur, batch)
            inserted = len(inserted_ids)

            conflicts = [
                r for r in batch
                if r["content_id"] not in inserted_ids
            ]

            updated = (
                update_priority(cur, conflicts)
                if promote_priority else 0
            )

        existing = len(batch) - inserted - updated

        if existing < 0:
            raise RuntimeError("Unexpected bulk row count")

        stats["INSERTED"] += inserted
        stats["PRIORITY_UPDATED"] += updated
        stats["EXISTING"] += existing

        print(
            f"BULK {start + len(batch)}/{len(rows)}"
            f" | inserted={inserted}"
            f" | updated={updated}"
            f" | existing={existing}",
            flush=True,
        )

    return stats
