"""Offline regression tests; no DB or HTTP required."""
import unittest
from unittest.mock import patch
from service.common.display_title import build_display_title
from service.rag.service import explain_candidates


def fixture(path, candidate, roles):
    nodes = {
        'content:1': {'key':'content:1','kind':'content','label':'채식주의자','content_type':'movie'},
        'entity:2': {'key':'entity:2','kind':'entity','label':'채식주의자','entity_type':'WORK'},
        'content:3': {'key':'content:3','kind':'content','label':'채식주의자','content_type':'book'},
    }
    def relation(a,b,role,i):
        return {'from_key':a,'to_key':b,'direction':'content_to_entity' if a.startswith('content:') else 'entity_to_content', 'relations':[{'role':role,'edges':[{'content_entity_id':i,'original_type':'소설' if role=='original_story' else None,'evidence':[{'evidence_id':i,'evidence_type':'metadata','source_name':'kmdb','source_ref':str(i),'source_group':'test','evidence_text':'test','quote_valid':True}]}]}]}
    keys=path+[candidate]
    relations=[relation(a,b,r,i+1) for i,(a,b,r) in enumerate(zip(keys,keys[1:],roles))]
    return {'retrieval_version':'test','provider_scope':'structured_only','path':path,'current_key':path[-1],'nodes':{k:nodes[k] for k in keys},'path_relations':relations[:-1],'candidates':[{'candidate_key':candidate,'relation':relations[-1]}]}

class Regression(unittest.TestCase):
    def test_title(self):
        self.assertEqual(build_display_title('채식주의자 :한강 장편소설','book',[{'name':'한강','role':'author','role_basis':'EXPLICIT'}]),'채식주의자')
    def test_original_type(self):
        r=fixture(['content:1'],'entity:2',['original_story'])
        result=explain_candidates(r,enable_llm=True)
        self.assertIn('원작 소설',result['explanations'][0]['explanation'])
        self.assertEqual(result['metrics']['api_calls'],0)
    def test_multihop(self):
        r=fixture(['content:1','entity:2'],'content:3',['original_story','represents_work'])
        for mode in ('auto','rule_based','llm'):
            with self.subTest(mode=mode), patch('service.rag.generator.request_model',side_effect=AssertionError('HTTP forbidden')):
                result=explain_candidates(r,mode=mode,enable_llm=True)
                item=result['explanations'][0]
                self.assertNotIn('판본',item['explanation'])
                self.assertEqual(len(item['facts']),2)
                self.assertEqual(result['metrics']['api_calls'],0)
    def test_unknown_type(self):
        r=fixture(['content:1'],'entity:2',['original_story'])
        del r['candidates'][0]['relation']['relations'][0]['edges'][0]['original_type']
        self.assertIn('원작 작품',explain_candidates(r)['explanations'][0]['explanation'])

if __name__=='__main__': unittest.main()
