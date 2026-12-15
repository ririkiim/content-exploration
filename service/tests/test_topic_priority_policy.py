# Tests for topic priority ordering and relevance interleaving.

import unittest
from unittest.mock import Mock
from service.contextual_provider import (
    provisional_topic_priority, load_topic_priority,
    interleave_by_relevance, select_ranked_contextual,
)


def edge(key, level):
    return {"neighbor_key": key, "edge_key": key, "level": level}


def signals_for(edges):
    return {e["edge_key"]: {"evidence_level": e["level"]} for e in edges}


class TopicPriorityTests(unittest.TestCase):
    def test_provisional_only_in_detailed_work(self):
        few = [edge(f"topic:{i}", "explicit") for i in range(4)]
        self.assertEqual(set(provisional_topic_priority(few, signals_for(few)).values()), {"primary"})
        many = few + [edge("topic:9", "inferred")]
        p = provisional_topic_priority(many, signals_for(many))
        self.assertEqual((p["topic:9"], p["topic:0"]), ("primary", "secondary"))

    def test_table_overrides_heuristic_when_deployed(self):
        many = [edge(f"topic:{i}", "explicit") for i in range(5)]
        exists, rows = Mock(), [{"topic_key": "topic:0", "priority": "primary"}]
        exists.fetchone.return_value = {"ok": True}
        conn = Mock(); conn.execute.side_effect = [exists, rows]
        p = load_topic_priority(conn, many, signals_for(many))
        self.assertEqual((p["topic:0"], p["topic:1"]), ("primary", "secondary"))

    def test_heuristic_when_table_missing(self):
        many = [edge(f"topic:{i}", "explicit") for i in range(5)]
        missing = Mock(); missing.fetchone.return_value = {"ok": False}
        conn = Mock(); conn.execute.side_effect = [missing]
        self.assertEqual(set(load_topic_priority(conn, many, signals_for(many)).values()), {"secondary"})

    def test_secondary_topic_loses_weight_but_is_kept(self):
        node = lambda k, t: {"node": {"node_key": k, "node_type": t}, "rank": 1, "edges": []}
        first, second = node("topic:1", "TOPIC"), node("topic:2", "TOPIC")
        reach = {"topic:1", "topic:2"}
        out = select_ranked_contextual([first, second], set(), set(), "content:1", reachable=reach,
                                       topic_priorities={"topic:1": "secondary", "topic:2": "primary"})
        self.assertEqual([c["node"]["node_key"] for c in out], ["topic:2", "topic:1"])


class RelevanceInterleaveTests(unittest.TestCase):
    def test_unscored_works_keep_every_other_slot(self):
        items = [{"neighbor_key": f"content:{i}"} for i in range(6)]
        merged = interleave_by_relevance(items, {"content:5": .9, "content:4": .5})
        self.assertEqual([e["neighbor_key"] for e in merged],
                         ["content:0", "content:5", "content:1", "content:4",
                          "content:2", "content:3"])

    def test_no_scores_keeps_order(self):
        items = [{"neighbor_key": f"content:{i}"} for i in range(3)]
        self.assertEqual(interleave_by_relevance(items, {}), items)
