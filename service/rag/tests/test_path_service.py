# Tests for the path explanation service cache and single flight.

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from copy import deepcopy
import httpx
from service.rag.path_service import PathExplanationService, GenerationUnavailable
from service.rag.path_context_builder import build_path_context
from service.rag.tests.test_path_context_builder import fixture
from service.rag.cache import ExplanationCache

ANSWER={'text':'원작과 작가를 따라가는 탐색입니다.','tags':[],'path_refs':['P1'],'fact_refs':['F1'],'node_refs':['N1','N2'],'preference_refs':[]}

class Tests(unittest.TestCase):
    def setUp(self):
        endpoint=patch('service.rag.llm_client.API_URL', 'https://example.invalid/v1/chat/completions'); endpoint.start(); self.addCleanup(endpoint.stop)
        model=patch('service.rag.llm_client.MODEL_NAME', 'test-model'); model.start(); self.addCleanup(model.stop)
        self.bundle=build_path_context(fixture()); self.service=PathExplanationService(); self.calls=0
        self.key=patch('service.rag.path_service.get_api_key',return_value='test'); self.key.start(); self.addCleanup(self.key.stop)
    def handler(self, req):
        self.calls+=1
        return httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(ANSWER)}}]})
    def test_cache_and_copy(self):
        with httpx.Client(transport=httpx.MockTransport(self.handler)) as c:
            a=self.service.explain(self.bundle,client=c); a['explanation']['text']='changed'; b=self.service.explain(self.bundle,client=c)
        self.assertEqual((a['cache_status'],b['cache_status'],self.calls),('miss','hit',1)); self.assertEqual(b['explanation'],ANSWER); self.assertEqual(b['metrics']['api_calls'],0)
    def test_profile_and_provenance(self):
        profile={'feature_signals':[{'preference_type':'content_type','preference_value':'book','score':.9}]}
        changed=deepcopy(self.bundle); changed['provenance_hash']='different'
        with httpx.Client(transport=httpx.MockTransport(self.handler)) as c:
            for b,p in [(self.bundle,None),(self.bundle,profile),(changed,None)]: self.assertEqual(self.service.explain(b,profile=p,client=c)['cache_status'],'miss')
        self.assertEqual(self.calls,3)
    def test_prompt_change(self):
        from service.rag import path_generator
        with httpx.Client(transport=httpx.MockTransport(self.handler)) as c:
            self.service.explain(self.bundle,client=c)
            with patch.object(path_generator,'build_prompt',return_value='changed'): self.assertEqual(self.service.explain(self.bundle,client=c)['cache_status'],'miss')
    def test_invalid_not_cached(self):
        with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,json={'choices':[{'message':{'content':'bad'}}]}))) as c:
            for _ in range(2):
                with self.assertRaises(GenerationUnavailable) as cm: self.service.explain(self.bundle,client=c)
                self.assertEqual(cm.exception.code,'invalid_model_response')
        self.assertEqual(len(self.service.cache),0); self.assertFalse(self.service.inflight)
    def test_timeout(self):
        def handler(r): raise httpx.ReadTimeout('timeout')
        with httpx.Client(transport=httpx.MockTransport(handler)) as c:
            with self.assertRaises(GenerationUnavailable) as cm: self.service.explain(self.bundle,client=c)
        self.assertEqual(cm.exception.status,504)
    def test_http_failure(self):
        with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(429))) as c:
            with self.assertRaises(GenerationUnavailable) as cm: self.service.explain(self.bundle,client=c)
        self.assertEqual(cm.exception.status,502)
    def test_missing_key(self):
        with patch('service.rag.path_service.get_api_key',side_effect=RuntimeError):
            with self.assertRaises(GenerationUnavailable) as cm: self.service.explain(self.bundle)
        self.assertEqual(cm.exception.status,503)
    def test_single_flight(self):
        entered=Event(); release=Event(); joined=Event()
        def handler(r): entered.set(); self.assertTrue(release.wait(3)); return self.handler(r)
        from concurrent.futures import Future
        original=Future.result
        def wait(f,*a,**kw): joined.set(); return original(f,*a,**kw)
        with httpx.Client(transport=httpx.MockTransport(handler)) as c, ThreadPoolExecutor(2) as ex:
            a=ex.submit(self.service.explain,self.bundle,client=c); self.assertTrue(entered.wait(3))
            with patch.object(Future,'result',wait):
                b=ex.submit(self.service.explain,self.bundle,client=c)
                try: self.assertTrue(joined.wait(3))
                finally: release.set()
            self.assertEqual({a.result()['cache_status'],b.result()['cache_status']},{'miss','shared'})
        self.assertEqual(self.calls,1)
    def test_ttl_lru(self):
        now=[0]; cache=ExplanationCache(max_size=1,ttl_seconds=2,clock=lambda:now[0]); cache.put('a',1); cache.put('b',2); self.assertIsNone(cache.get('a')); now[0]=2; self.assertIsNone(cache.get('b'))
