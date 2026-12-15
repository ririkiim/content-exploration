# Tests for short edge descriptions.

import unittest
from unittest.mock import patch
from service.rag.short_description import describe_short, attach_short_descriptions

class Tests(unittest.TestCase):
    def test_roles(self):
        for role in ('cast','director','screenwriter','original_author','author','original_story','represents_work','genre'):
            for forward in (True,False):
                self.assertTrue(describe_short(role,{'label':'채식주의자','content_type':'book' if role in ('author','represents_work') else 'movie'},{'label':'한강'},forward=forward).endswith('입니다.'))
    def test_original(self):
        c={'label':'채식주의자','content_type':'movie'}; e={'label':'채식주의자'}
        self.assertEqual(describe_short('original_story',c,e,forward=True,original_type='소설'),'영화 《채식주의자》의 원작 소설입니다.')
        self.assertIn('원작 작품',describe_short('original_story',c,e,forward=True))
    def test_batch(self):
        c={'label':'채식주의자','content_type':'movie'}
        candidates=[{'from_key':'content:1','node':{'key':'entity:2','label':'채식주의자'},'relations':[{'role':'original_story','edge_refs':[{'id':10}]}]}, {'from_key':'content:1','node':{'key':'entity:3','label':'한강'},'relations':[{'role':'original_author'}]}]
        with patch('service.rag.retrieval.load_nodes',return_value={'content:1':c}) as n, patch('service.rag.retrieval.load_edges',return_value={(1,2):[{'content_entity_id':10,'role':'original_story','original_type':'소설'}]}) as e:
            attach_short_descriptions(None,candidates)
            n.assert_called_once(); e.assert_called_once()
        self.assertIn('원작 소설',candidates[0]['relations'][0]['short_description'])
        self.assertIn('원작자',candidates[1]['relations'][0]['short_description'])
    def test_empty(self):
        self.assertEqual(attach_short_descriptions(None,[]),[])
