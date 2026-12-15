# Refuse extraction work for content that content_policy_v1 does not allow.

class ContentPolicyDenied(RuntimeError):
    pass


def require_eligible(cur, content_id, purpose="enrichment"):
    cur.execute(
        """
        SELECT content_policy_v1.is_eligible(%s, %s)
            AS eligible
        """,
        (content_id, purpose),
    )
    row = cur.fetchone()
    allowed = row["eligible"] if isinstance(row, dict) else row[0]

    if not allowed:
        raise ContentPolicyDenied(
            f"CONTENT_POLICY_DENIED: content={content_id}, purpose={purpose}"
        )


def require_input_eligible(cur, input_id):
    cur.execute(
        """
        SELECT content_id
        FROM enrichment.content_input
        WHERE input_id = %s
        """,
        (input_id,),
    )
    row = cur.fetchone()

    if row is None:
        raise ContentPolicyDenied(
            f"CONTENT_INPUT_MISSING: input={input_id}"
        )

    cid = row["content_id"] if isinstance(row, dict) else row[0]
    require_eligible(cur, cid)
