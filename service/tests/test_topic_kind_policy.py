import unittest
from service.contextual_provider import topic_kinds, interleave_by_relevance, select_ranked_contextual


def edge(key, level):
    return {"neighbor_key": key, "edge_key": key, "level": level}


class TopicKindTests(unittest.TestCase):
    def test_explicit_is_event_only_in_detailed_work(self):
        few = [edge(f"topic:{i}", "explicit") for i in range(4)]
        signals = {e["edge_key"]: {"evidence_level": e["level"]} for e in few}
        self.assertEqual(set(topic_kinds(few, signals).values()), {"theme"})
        many = few + [edge("topic:9", "inferred")]
        signals["topic:9"] = {"evidence_level": "inferred"}
        kinds = topic_kinds(many, signals)
        self.assertEqual(kinds["topic:9"], "theme")
        self.assertEqual(kinds["topic:0"], "event")

    def test_event_topic_loses_weight_but_is_kept(self):
        node = lambda k, t: {"node": {"node_key": k, "node_type": t}, "rank": 1, "edges": []}
        event, concept = node("topic:1", "TOPIC"), node("concept:a", "CONCEPT")
        out = select_ranked_contextual([event, concept], set(), set(), "content:1",
                                       reachable={"topic:1", "concept:a"},
                                       topic_kinds={"topic:1": "event"})
        self.assertEqual([c["node"]["node_key"] for c in out], ["topic:1", "concept:a"])
        out = select_ranked_contextual([concept, event], set(), set(), "content:1",
                                       reachable={"topic:1", "concept:a"},
                                       topic_kinds={"topic:1": "theme"})
        self.assertEqual(out[0]["node"]["node_key"], "topic:1")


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
