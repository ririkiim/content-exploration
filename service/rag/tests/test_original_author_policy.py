import unittest
from unittest.mock import patch
from importlib import import_module
from service.rag.path_context_builder import build_path_context
from service.rag.path_generator import build_prompt
from service.rag.relation_detail import retrieve_relation_detail
from service.personalization.ranking.personalized_ranking import rerank_candidates
from service.rag.tests.test_path_context_builder import fixture

structured = import_module('structured_relations.migration.07_1_structured_candidates')

class OriginalAuthorPolicyTests(unittest.TestCase):
    def test_scores_and_reranking(self):
        for direction in ('content_to_entity', 'entity_to_content'):
            high = structured.score('original_author', direction)
            low = structured.score('original_author', direction, conditional_original_author=True)
            self.assertAlmostEqual(high-low, .20)
            candidates = [{'node': {'key': f'entity:{i}'}, 'score': {'base': score}} for i, score in enumerate((high, low), 1)]
            result = rerank_candidates(candidates, {}, {})
            self.assertAlmostEqual(result[0]['score']['ranking']-result[1]['score']['ranking'], .20)
            self.assertEqual(structured.score('director', direction), structured.score('director', direction, conditional_original_author=True))
    def test_context_and_detail(self):
        for support in ('credit_only', 'source_work', None):
            r = fixture()
            group = r['relations']['R2']['relations'][0]
            group['role'] = 'original_author'
            group['edges'][0].update(role='original_author', original_author_support=support)
            bundle = build_path_context(r)
            expected = 'source_work' if support == 'source_work' else 'credit_only'
            self.assertEqual(bundle['context']['relations'][1]['facts'][0]['original_author_support'], expected)
            self.assertIn('원작 여부는 미확인', build_prompt(bundle, {'context': {}}))
            r['paths'] = [{'nodes':['content:2','entity:3'], 'relation_refs':['R2']}]
            r['metrics'] = {}
            with patch('service.rag.relation_detail.retrieve_selected_paths', return_value=r):
                detail = retrieve_relation_detail(None,'content:2','entity:3',[])['relations'][0]
            self.assertEqual('후보' in detail['short_description'], expected == 'credit_only')
    def test_eligibility_filter(self):
        self.assertIn('ce.next_hop_eligible', structured.ELIGIBLE_FILTER)
        self.assertIn('service_api_v1.structured_edge_detail', structured.EDGE)
        self.assertIn('ce.root_id', structured.EDGE)
        from inspect import getsource
        self.assertIn('COALESCE(e.canonical_entity_id,e.entity_id)', getsource(structured.canonical))
