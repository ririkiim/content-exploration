"""Content search endpoints."""

from fastapi import APIRouter, Query, Request
from backend.config import NEO4J_DATABASE

router = APIRouter()


@router.get("/search")
def search_contents(
    request: Request,
    q: str = Query(min_length=1, max_length=200)
):
    q = q.strip()

    if not q:
        return []

    query = """
    MATCH (c:Content)
    WHERE toLower(c.display_label) CONTAINS toLower($q)

    RETURN
        c.node_key AS id,
        c.display_label AS title,
        c.node_subtype AS type

    ORDER BY
        CASE
            WHEN toLower(c.display_label) = toLower($q)
            THEN 0
            ELSE 1
        END,
        c.display_label,
        c.node_key

    LIMIT 10
    """

    records, _, _ = request.app.state.driver.execute_query(
        query,
        q=q,
        database_=NEO4J_DATABASE,
        routing_="r"
    )

    return [record.data() for record in records]
