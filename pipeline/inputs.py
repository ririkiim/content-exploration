# Shared input contract for the incremental stages: active policy, topics and ownership checks.

from psycopg.rows import dict_row


TOPIC_VIEWS = {
    "embedding": "content_policy_v1.embedding_topics",
    "relation_build": "content_policy_v1.relation_topics",
}


def active_policy(conn):
    rows = conn.execute("""
        SELECT policy_version
        FROM content_policy_v1.release
        WHERE status='ACTIVE'
    """).fetchall()

    if len(rows) != 1:
        raise RuntimeError("Exactly one active policy required")

    row = rows[0]
    return row["policy_version"] if isinstance(row, dict) else row[0]


def load_topics(conn, purpose, content_ids=None):
    active_policy(conn)

    if purpose not in TOPIC_VIEWS:
        raise ValueError(f"Unsupported purpose: {purpose}")

    query = f"SELECT * FROM {TOPIC_VIEWS[purpose]}"
    params = ()

    if content_ids is not None:
        query += " WHERE content_id=ANY(%s)"
        params = (sorted(set(map(int, content_ids))),)

    query += " ORDER BY topic_id"

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, params)
        return cur.fetchall()


def require_eligible(conn, content_ids, purpose):
    active_policy(conn)

    ids = sorted(set(map(int, content_ids)))

    with conn.cursor() as cur:
        cur.execute("""
            SELECT cid
            FROM unnest(%s::bigint[]) AS x(cid)
            WHERE NOT content_policy_v1.is_eligible(
                cid,%s
            )
            ORDER BY cid
        """, (ids, purpose))

        denied = cur.fetchall()

    if denied:
        raise RuntimeError(
            f"CONTENT_POLICY_DENIED: {len(denied)} contents; "
            f"sample={denied[:10]}"
        )


def require_topic_owners(conn, topic_pairs, purpose):
    active_policy(conn)

    pairs = sorted(set(
        (int(t), int(c)) for t, c in topic_pairs
    ))

    view = TOPIC_VIEWS[purpose]

    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT x.topic_id,x.content_id
            FROM unnest(
                %s::bigint[],%s::bigint[]
            ) AS x(topic_id,content_id)
            LEFT JOIN {view} t
              ON t.topic_id=x.topic_id
             AND t.content_id=x.content_id
            WHERE t.topic_id IS NULL
        """, (
            [t for t,c in pairs],
            [c for t,c in pairs]
        ))

        denied = cur.fetchall()

    if denied:
        raise RuntimeError(
            f"TOPIC_POLICY_DENIED: {len(denied)} topics; "
            f"sample={denied[:10]}"
        )
