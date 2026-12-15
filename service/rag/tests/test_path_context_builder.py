# Tests for the path context builder.

import unittest
from copy import deepcopy
from service.rag.path_context_builder import build_path_context


def fixture():
    a,b,c='content:1','content:2','entity:3'
    nodes={k:{'key':k,'kind':k.split(':')[0],'label':'채식주의자' if k!=c else '한강','overview':'소개 '*200} for k in (a,b,c)}
    nodes[a]['content_type']='movie'; nodes[b]['content_type']='book'; nodes[c]['entity_type']='PERSON'
    def edge(i,role):
        return {'content_entity_id':i,'role':role,'fact_status':'verified','evidence_status':'checked','relation_basis':'source_fact','evidence':[{'evidence_id':i+100,'source_name':'metadata','evidence_text':'근거 '*100}]}
    e1=edge(1,'original_story'); e1['original_type']='소설'
    return {'retrieval_version':'selected-path-v2','provider_scope':'structured_only','root_key':a,'nodes':nodes,'paths':[{'path_id':'b','nodes':[a,b,c],'relation_refs':['R1','R2']}],'relations':{'R1':{'from_key':a,'to_key':b,'direction':'movie_to_book','relations':[{'role':'original_work','work_ids':[7],'edges':[e1,edge(2,'represents_work')]}]},'R2':{'from_key':b,'to_key':c,'direction':'content_to_entity','relations':[{'role':'author','edges':[edge(3,'author')]}]}}}

class Tests(unittest.TestCase):
    def test_single_order(self):
        r=fixture(); old=deepcopy(r); x=build_path_context(r); self.assertEqual(r,old); self.assertEqual(x['metrics']['relation_count'],2); self.assertEqual(x['metrics']['node_count'],3); self.assertEqual(x['context']['paths'][0]['relations'],['R1','R2'])
    def test_virtual(self):
        x=build_path_context(fixture()); f=x['context']['relations'][0]['facts'][0]; self.assertEqual(f['role'],'original_work'); self.assertEqual(f['original_type'],'소설'); self.assertEqual(x['fact_registry'][f['ref']]['edge_ids'],[1,2]); self.assertEqual(len(f['evidence_refs']),2)
    def test_hash(self):
        r=fixture(); x=build_path_context(r); r['metrics']={'elapsed_seconds':100}; self.assertEqual(x['provenance_hash'],build_path_context(r)['provenance_hash']); r['relations']['R1']['relations'][0]['edges'][0]['content_entity_id']=99; self.assertNotEqual(x['provenance_hash'],build_path_context(r)['provenance_hash'])
    def test_budget(self):
        x=build_path_context(fixture(),max_chars=1500); self.assertTrue(x['metrics']['budget_actions']); self.assertEqual(x['metrics']['physical_edge_count'],3); self.assertEqual(x['metrics']['evidence_count'],3)
        with self.assertRaises(ValueError): build_path_context(fixture(),max_chars=10)
    def test_endpoint(self):
        r=fixture(); r['relations']['R1']['to_key']='entity:3'
        with self.assertRaises(ValueError): build_path_context(r)
    def test_unverified(self):
        r=fixture(); r['relations']['R1']['relations'][0]['edges'][0]['fact_status']='proposed'
        with self.assertRaises(ValueError): build_path_context(r)
    def test_missing_bridge(self):
        r=fixture(); r['relations']['R1']['relations'][0]['edges'].pop()
        with self.assertRaises(ValueError): build_path_context(r)
    def test_scope(self):
        r=fixture(); r['provider_scope']='mixed'
        with self.assertRaises(ValueError): build_path_context(r)
    def test_max_paths(self):
        r=fixture(); r['paths']=[]; r['nodes']={}; r['relations']={}; root='content:1'; r['root_key']=root
        for p in range(1):
            keys=[root]+[f'{"entity" if i%2 else "content"}:{100*p+i+2}' for i in range(1,11)]; refs=[]
            for k in keys: r['nodes'][k]={'key':k,'kind':k.split(':')[0],'label':k}
            for i,(a,b) in enumerate(zip(keys,keys[1:])):
                ref=f'{p}-{i}'; refs.append(ref); e=deepcopy(fixture()['relations']['R2']['relations'][0]['edges'][0]); e['content_entity_id']=p*10+i+1; e['evidence'][0]['evidence_id']=p*10+i+1
                r['relations'][ref]={'from_key':a,'to_key':b,'direction':'content_to_entity' if i%2==0 else 'entity_to_content','relations':[{'role':'cast','edges':[{**e,'role':'cast'}]}]}
            r['paths'].append({'path_id':str(p),'nodes':keys,'relation_refs':refs})
        x=build_path_context(r); self.assertEqual(x['metrics']['relation_count'],10); self.assertEqual(x['metrics']['node_count'],11)

    def test_multiple_paths_rejected(self):
        r=fixture(); r['paths'].append(deepcopy(r['paths'][0]))
        with self.assertRaises(ValueError): build_path_context(r)
