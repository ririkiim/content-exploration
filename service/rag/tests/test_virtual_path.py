# Tests for virtual (work-level) path handling.

import unittest
from unittest.mock import patch
from service.rag.path_retrieval import retrieve_selected_paths
from service.rag.short_description import describe_virtual

class VirtualTests(unittest.TestCase):
    def fixture(self, ids, reverse=False):
        a,b='content:10','content:20'
        if reverse: a,b=b,a
        movie={'content_id':10,'root_id':7,'content_entity_id':101}
        book={'content_id':20,'root_id':7,'content_entity_id':100}
        edges={(10,7):[{**movie,'canonical_entity_id':7,'role':'original_story','original_type':'소설'}],(20,7):[{**book,'canonical_entity_id':7,'role':'represents_work'}]}
        nodes={'content:10':{'label':'채식주의자','content_type':'movie'},'content:20':{'label':'채식주의자','content_type':'book'}}
        request={'root_key':a,'paths':[{'path_id':'p','nodes':[a,b],'hops':[{'edge_refs':[{'table':'public.content_entity','id':i} for i in ids]}]}]}
        with patch('service.rag.path_retrieval.normalize_work_keys',side_effect=lambda c,s,k:k),patch('service.rag.path_retrieval.virtual_pairs',return_value={frozenset((10,20)):[(movie,[book])]}),patch('service.rag.retrieval.load_nodes',return_value=nodes),patch('service.rag.retrieval.load_edges',return_value=edges),patch('service.rag.retrieval.load_evidence',return_value={100:[{'evidence_id':1}],101:[{'evidence_id':2}]}):
            return retrieve_selected_paths(None,request)
    def test_forward(self):
        r=self.fixture([100,101]); self.assertEqual(r['metrics']['physical_edge_count'],2); self.assertEqual(r['metrics']['relation_count'],1); self.assertEqual(r['relations']['R1']['direction'],'movie_to_book')
    def test_reverse(self):
        r=self.fixture([100,101],True); g=r['relations']['R1']['relations'][0]; self.assertEqual(g['role'],'original_work'); self.assertEqual(describe_virtual(r['nodes']['content:20'],r['nodes']['content:10'],g['edges']),'소설 《채식주의자》를 원작으로 한 영화입니다.')
    def test_incomplete(self):
        with self.assertRaises(ValueError): self.fixture([101])
    def test_wrong(self):
        with self.assertRaises(ValueError): self.fixture([100,101,999])
