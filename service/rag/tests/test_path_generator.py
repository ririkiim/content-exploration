import json
import unittest
import httpx
from service.rag.tests.test_path_context_builder import fixture
from service.rag.path_context_builder import build_path_context
from service.rag.personalization_context import build_personalization_context
from service.rag.path_generator import generate_path_explanation,validate_answer,ResponseValidationError

class Tests(unittest.TestCase):
    def setUp(self):
        self.bundle=build_path_context(fixture()); self.profile={'external_user_key':'SECRET','feature_signals':[{'preference_type':'topic','preference_value':'역사','score':.8}]}; self.personal=build_personalization_context(self.profile)
        self.answer={'text':'작가와 원작을 함께 탐색하는 관점입니다.','tags':[],'path_refs':['P1'],'fact_refs':['F1','F2'],'node_refs':['N1','N2','N3'],'preference_refs':[]}
    def test_adapter(self):
        self.assertNotIn('SECRET',json.dumps(self.personal)); self.assertEqual(self.personal['context']['interests'][0]['label'],'역사')
    def test_year(self):
        r=fixture(); r['nodes']['content:2'].update(release_year=2000,edition_publication_year=2022); n=build_path_context(r)['context']['nodes'][1]; self.assertEqual(n['edition_publication_year'],2022); self.assertNotIn('release_year',n)
    def test_valid(self): self.assertEqual(validate_answer(json.dumps(self.answer),self.bundle,self.personal),self.answer)
    def test_unknown(self):
        self.answer['preference_refs']=['U99']
        with self.assertRaises(ResponseValidationError): validate_answer(json.dumps(self.answer),self.bundle,self.personal)
    def test_no_profile(self):
        self.answer['preference_refs']=['U1']
        with self.assertRaises(ResponseValidationError): validate_answer(json.dumps(self.answer),self.bundle,build_personalization_context())
    def test_missing_path(self):
        self.answer['path_refs']=[]
        with self.assertRaises(ResponseValidationError): validate_answer(json.dumps(self.answer),self.bundle,self.personal)
    def test_mock(self):
        def handler(req):
            self.assertNotIn('SECRET',req.content.decode()); return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(self.answer)}}]})
        with httpx.Client(transport=httpx.MockTransport(handler)) as c: r=generate_path_explanation(self.bundle,profile=self.profile,use_llm=True,client=c,api_key='test')
        self.assertEqual(r['generation_source'],'llm'); self.assertEqual(r['metrics']['api_calls'],1)
    def test_fallback(self):
        with httpx.Client(transport=httpx.MockTransport(lambda req:httpx.Response(200,json={'choices':[{'message':{'content':'bad'}}]}))) as c: r=generate_path_explanation(self.bundle,use_llm=True,client=c,api_key='test')
        self.assertEqual(r['generation_source'],'rule_based'); self.assertEqual(r['metrics']['api_calls'],1); self.assertEqual(r['explanation']['tags'],[])
    def test_disabled(self): self.assertEqual(generate_path_explanation(self.bundle)['metrics']['api_calls'],0)
