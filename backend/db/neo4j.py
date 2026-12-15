"""Neo4j database connection."""

from neo4j import GraphDatabase

from backend.config import (
    NEO4J_URI,
    NEO4J_USER,
    NEO4J_PASSWORD,
)


def create_driver():
    if not NEO4J_PASSWORD:
        raise RuntimeError("NEO4J_PASSWORD is not configured")

    return GraphDatabase.driver(
        NEO4J_URI,
        auth=(NEO4J_USER, NEO4J_PASSWORD)
    )
