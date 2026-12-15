# Tests for personalization strength selection.

import unittest
from service.personalization.ranking.strength_selection import prepare_pool, select_with_strength, selection_metrics
from service.personalization.ranking.personalized_ranking import rerank_candidates

class StrengthTests(unittest.TestCase):
    def setUp(self):
        self.cs = [{'node':{'key':f'entity:{i}'}, 'score':{'base':.94-i*.02,'features':{'primary_role':r}},'relations':[]} for i,r in enumerate(['cast','director','genre','cast','director','genre'],1)]
    def run_level(self, level, profile=None):
        b,p=prepare_pool(self.cs,level)
        return b,p,select_with_strength(b,rerank_candidates(p,profile or {},{}),level)
    def test_nested(self):
        prev=set()
        for level in range(4):
            b,p,o=self.run_level(level)
            keys={c['node']['key'] for c in p}
            self.assertTrue(prev<=keys); self.assertEqual(len(p),3+level)
            self.assertEqual(selection_metrics(b,o)['replacement_count'],0)
            prev=keys
    def test_replacements(self):
        profile={'behavioral_preferences':{'entity_interests':[{'entity_id':i,'signal_score':1 if i>3 else -1} for i in range(1,7)]}}
        for level in range(4):
            b,p,o=self.run_level(level,profile)
            m=selection_metrics(b,o)
            self.assertEqual(m['replacement_count'],level)
            self.assertGreaterEqual(m['direction_count'],2)
    def test_invalid(self):
        for level in (-1,4,True,1.5,'1'):
            with self.assertRaises(ValueError): prepare_pool(self.cs,level)
    def test_empty(self):
        self.assertEqual(select_with_strength([],[],3),[])
    def test_work(self):
        for c in self.cs[:4]: c['node']['entity_type']='WORK'
        b,p,o=self.run_level(3)
        self.assertLessEqual(sum(c['node'].get('entity_type')=='WORK' for c in o),1)
    def test_one_group(self):
        for c in self.cs: c['score']['features']['primary_role']='cast'
        b,p,o=self.run_level(3)
        self.assertEqual(len(o),3)
    def test_short(self):
        self.cs=self.cs[:1]
        b,p,o=self.run_level(3)
        self.assertEqual(len(o),1)

    def test_quality_gate_no_padding(self):
        for c in self.cs:
            c['score']['base'] = .1
        self.cs[0]['score']['base'] = .72
        for level in range(4):
            b,p,o=self.run_level(level)
            self.assertEqual(len(b),1)
            self.assertEqual(len(p),1)
            self.assertEqual(len(o),1)
        self.cs[0]['score']['base'] = .1
        self.assertEqual(self.run_level(3)[2],[])

    def test_conditional_original_author_retained(self):
        self.cs = [{'node':{'key':'entity:1'},'score':{'base':.66,'features':{'primary_role':'original_author'}},'relations':[]}]
        self.assertEqual(len(self.run_level(0)[2]),1)

    def test_quality_limited_pool(self):
        for i, c in enumerate(self.cs, 1):
            c['score']['base'] = .8-i*.02
        b, p, o = self.run_level(3)
        self.assertEqual(
            {c['node']['key'] for c in p},
            {'entity:1', 'entity:3', 'entity:4', 'entity:6'}
        )
        self.assertLessEqual(
            selection_metrics(b,o)['replacement_count'], 1
        )

