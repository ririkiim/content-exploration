"""Basic content graph exploration endpoints."""

from fastapi import APIRouter, HTTPException, Request
from backend.config import NEO4J_DATABASE

router = APIRouter()


@router.get("/graph/{content_id}")
def get_graph(content_id: str, request: Request):
    driver = request.app.state.driver

    roots, _, _ = driver.execute_query(
        """
        MATCH (c:Content {node_key: $id})
        RETURN
            c.node_key AS id,
            c.display_label AS title,
            c.node_subtype AS type
        """,
        id=content_id,
        database_=NEO4J_DATABASE,
        routing_="r"
    )

    if not roots:
        raise HTTPException(404, "Content not found")

    root = roots[0].data()

    records, _, _ = driver.execute_query(
        """
        MATCH (a:Content {node_key: $id})
              -[r1:HAS_CONCEPT]-(c:Concept)
              -[r2:HAS_CONCEPT]-(b:Content)

        WHERE a <> b
          AND r1.general_semantic_eligible = true
          AND r2.general_semantic_eligible = true
          AND r1.traversal_eligible = true
          AND r2.traversal_eligible = true

        RETURN
            b.node_key AS id,
            b.display_label AS title,
            b.node_subtype AS type,
            collect(DISTINCT c.display_label) AS concepts,
            count(DISTINCT c) AS score

        ORDER BY score DESC, id
        LIMIT 10
        """,
        id=content_id,
        database_=NEO4J_DATABASE,
        routing_="r"
    )

    nodes = [root]
    edges = []

    for record in records:
        item = record.data()

        nodes.append({
            "id": item["id"],
            "title": item["title"],
            "type": item["type"]
        })

        edges.append({
            "source": content_id,
            "target": item["id"],
            "score": item["score"],
            "concepts": item["concepts"]
        })

    return {
        "nodes": nodes,
        "edges": edges
    }
