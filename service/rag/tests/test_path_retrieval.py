# Tests for path request validation.

import unittest
from unittest.mock import patch
from service.rag.path_retrieval import retrieve_selected_paths, validate_request


def path(nodes, ids, name='p1'):
    return {'path_id':name,'nodes':nodes,'hops':[{'edge_refs':[{'table':'public.content_entity','id':i}]} for i in ids]}

class Tests(unittest.TestCase):
    def run_fixture(self, paths):
        request={'root_key':'content:1','paths':paths}
        def normalize(conn, keys):
            return ['entity:2' if k=='entity:22' else k for k in keys]
        edges={(1,2):[{'content_entity_id':10,'role':'cast'},{'content_entity_id':11,'role':'director'}],(3,2):[{'content_entity_id':12,'role':'cast'}]}
        with patch('service.rag.path_retrieval.normalize_work_keys',side_effect=lambda c,s,k:normalize(c,k)), patch('service.rag.retrieval.load_nodes',side_effect=lambda c,k:{x:{'key':x} for x in k}), patch('service.rag.retrieval.load_edges',return_value=edges), patch('service.rag.retrieval.load_evidence',return_value={10:[{'evidence_id':100}]}) as ev:
            result=retrieve_selected_paths(None,request)
            self.assertEqual(ev.call_count,1)
            return result
    def test_order_and_alias(self):
        r=self.run_fixture([path(['content:1','entity:22','content:3'],[10,12])])
        self.assertEqual(r['metrics']['physical_edge_count'],2)
        self.assertEqual(r['metrics']['relation_count'],2)
        self.assertEqual(r['paths'][0]['nodes'],['content:1','entity:2','content:3'])
        self.assertEqual(r['relations'][r['paths'][0]['relation_refs'][0]]['relations'][0]['role'],'cast')
    def test_distinct_paths_rejected(self):
        with self.assertRaises(ValueError): self.run_fixture([path(['content:1','entity:2'],[10]),path(['content:1','entity:2','content:3'],[10,12],'p2')])
    def test_wrong_edge(self):
        with self.assertRaises(ValueError): self.run_fixture([path(['content:1','entity:2'],[12])])
    def test_cycle(self):
        with self.assertRaises(ValueError): self.run_fixture([path(['content:1','entity:2','content:1'],[10,10])])
    def test_duplicate_path(self):
        with self.assertRaises(ValueError): self.run_fixture([path(['content:1','entity:2'],[10]),path(['content:1','entity:22'],[10],'p2')])
    def test_limits(self):
        nodes=[f'{"content" if i%2==0 else "entity"}:{i+1}' for i in range(11)]
        validate_request({'root_key':nodes[0],'paths':[path(nodes,list(range(1,11)))]})
        with self.assertRaises(ValueError): validate_request({'root_key':nodes[0],'paths':[path(nodes+['entity:12'],list(range(1,12)))]})
    def test_invalid_ref(self):
        with self.assertRaises(ValueError): validate_request({'root_key':'content:1','paths':[path(['content:1','entity:2'],[True])]})
    def test_context_rejected(self):
        with self.assertRaises(ValueError): validate_request({'root_key':'content:1','paths':[path(['content:1','topic:2'],[10])]})

if __name__=='__main__': unittest.main()
