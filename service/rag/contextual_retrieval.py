# Read-only retrieval of selected contextual edges (concept, topic, era) for RAG.

def load_selected_contextual_edges(conn, left, right, edge_ids):
    if (left == right or not edge_ids
            or any(type(i) is not str or not i.strip()
                   or len(i) > 4096 for i in edge_ids)
            or len(set(edge_ids)) != len(edge_ids)):
        raise ValueError("Invalid contextual edge selection")

    found = {}

    for view, basis in (
        ("semantic_edge", "semantic_association"),
        ("temporal_exploration_edge", "approved_temporal_background"),
        ("topic_candidate_edge", "topic_similarity_candidate"),
        ("topic_concept_fallback", "semantic_association"),
    ):
        directed = view in ("topic_candidate_edge", "topic_concept_fallback")
        condition = 'source_key COLLATE "C"=%s AND target_key=%s'
        params = [list(edge_ids), left, right]

        if not directed:
            condition = f"({condition}) OR (target_key COLLATE \"C\"=%s AND source_key=%s)"
            params.extend([left, right])

        rows = conn.execute(f"""
            SELECT *
            FROM service_api_v1.{view}
            WHERE edge_key = ANY(%s::text[])
              AND ({condition})
        """, params)

        for row in rows:
            edge = dict(row)
            key = edge["edge_key"]
            if key in found:
                raise RuntimeError("Conflicting contextual edge")

            edge["edge_ref"] = {"table": "graph_store_v1.edge", "id": key}
            edge["relation_basis"] = {
                "CONTENT_CONCEPT": "assigned_keyword",
                "CONTENT_TOPIC": "extracted_topic",
            }.get(edge.get("edge_group"), basis)

            edge["fact_status"] = "contextual"
            edge["evidence"] = []
            found[key] = edge

    if set(found) != set(edge_ids):
        raise ValueError("Contextual edge mismatch or ineligible relation")

    signals = conn.execute("""
        SELECT * FROM service_api_v1.contextual_signal
        WHERE edge_key = ANY(%s::text[])
    """, (list(edge_ids),))

    for row in signals:
        found[row["edge_key"]]["source_signals"] = dict(row)

    return [found[key] for key in sorted(found)]
