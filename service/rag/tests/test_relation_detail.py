# Tests for relation detail retrieval.

import unittest
from unittest.mock import patch
from service.rag.relation_detail import retrieve_relation_detail

class Tests(unittest.TestCase):
    def fixture(self, reverse=False, roles=('original_story',)):
        c,e='content:1','entity:2'
        a,b=(e,c) if reverse else (c,e)
        groups=[{'role':role,'edges':[{'content_entity_id':i+10,'original_type':'소설','evidence':[{'evidence_id':i+100}]}]} for i,role in enumerate(roles)]
        result={'provider_scope':'structured_only','paths':[{'nodes':[a,b],'relation_refs':['R1']}], 'nodes':{c:{'label':'채식주의자','content_type':'movie','overview':'omit'},e:{'label':'채식주의자'}},'relations':{'R1':{'direction':'entity_to_content' if reverse else 'content_to_entity','relations':groups}},'metrics':{}}
        refs=[{'table':'public.content_entity','id':10}]
        with patch('service.rag.relation_detail.retrieve_selected_paths',return_value=result) as fetch:
            output=retrieve_relation_detail(None,a,b,refs)
            self.assertEqual(fetch.call_args.args[1]['paths'][0]['hops'][0]['edge_refs'],refs)
        return output
    def test_forward(self):
        r=self.fixture(); self.assertEqual(r['relations'][0]['role_label'],'원작'); self.assertIn('원작 소설',r['relations'][0]['explanation']); self.assertNotIn('overview',r['nodes']['content:1'])
    def test_reverse(self):
        r=self.fixture(True); self.assertEqual(r['relations'][0]['role_label'],'원작 기반 작품'); self.assertEqual(r['relations'][0]['edges'][0]['evidence'][0]['evidence_id'],100)
    def test_multiple_roles(self):
        r=self.fixture(roles=('cast','director')); self.assertEqual(len(r['relations']),2); self.assertEqual(r['generation_source'],'rule_based')
    def test_invalid(self):
        with patch('service.rag.relation_detail.retrieve_selected_paths',side_effect=ValueError('bad edge')):
            with self.assertRaises(ValueError): retrieve_relation_detail(None,'content:1','entity:2',[])
if __name__=='__main__': unittest.main()
