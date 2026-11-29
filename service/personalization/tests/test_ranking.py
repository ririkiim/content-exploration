import unittest
from service.personalization.ranking.personalized_ranking import rerank_candidates
from service.personalization.ranking.candidate_selection import select_candidates

def candidate(i,role,base=.7):
    return {'node':{'key':f'entity:{i}'},'score':{'base':base,'features':{'primary_role':role}},'relations':[]}

class RankingTests(unittest.TestCase):
    def test_neutral(self):
        c=candidate(1,'cast'); r=rerank_candidates([c],{},{}); self.assertEqual(r[0]['score']['final'],.7); self.assertNotIn('final',c['score'])
    def test_direct(self):
        p={'behavioral_preferences':{'entity_interests':[{'entity_id':1,'signal_score':-1}]}}
        self.assertAlmostEqual(rerank_candidates([candidate(1,'cast')],p,{})[0]['score']['final'],.5)
    def test_explicit_priority(self):
        p={'initial_preferences':{'keyword':{'explicit':[{'preference_value':'역사','effective_weight':.5}]}},'feature_signals':[{'preference_type':'keyword','preference_value':'역사','score':-.8}]}
        self.assertAlmostEqual(rerank_candidates([candidate(1,'cast')],p,{'entity:1':[('keyword','역사',None)]})[0]['score']['final'],.8)
    def test_diversity(self):
        cs=[candidate(i,'cast',.9) for i in range(1,6)]+[candidate(i,r,.5) for i,r in enumerate(['director','genre','topic','author'],6)]
        out=select_candidates(rerank_candidates(cs,{},{})); self.assertEqual(len({c['diversity_group'] for c in out}),5)
    def test_relax(self):
        out=select_candidates(rerank_candidates([candidate(i,'cast') for i in range(1,6)],{},{})); self.assertEqual(len(out),5); self.assertTrue(out[-1]['selection']['share_relaxed'])
    def test_duplicate(self):
        with self.assertRaises(ValueError): rerank_candidates([candidate(1,'cast')]*2,{}, {})
    def test_short(self):
        self.assertEqual(len(select_candidates(rerank_candidates([candidate(1,'cast')],{},{}))),1)
    def test_missing_base(self):
        c=candidate(1,'cast'); del c['score']['base']
        with self.assertRaises(KeyError): rerank_candidates([c],{}, {})
    def test_saturation_order(self):
        cs=[candidate(1,'cast',.95),candidate(2,'cast',.86)]
        p={'behavioral_preferences':{'entity_interests':[{'entity_id':1,'signal_score':.3},{'entity_id':2,'signal_score':1.0}]}}
        out=rerank_candidates(cs,p,{})
        self.assertEqual([c['node']['key'] for c in out],['entity:2','entity:1'])
        self.assertEqual([c['score']['final'] for c in out],[1.,1.])
        self.assertAlmostEqual(out[0]['score']['ranking'],1.06)
        self.assertEqual(select_candidates(out,limit=1)[0]['node']['key'],'entity:2')
    def test_negative_boundary(self):
        p={'behavioral_preferences':{'entity_interests':[{'entity_id':1,'signal_score':-1},{'entity_id':2,'signal_score':-.3}]}}
        out=rerank_candidates([candidate(1,'cast',.1),candidate(2,'cast',.01)],p,{})
        self.assertEqual(out[0]['node']['key'],'entity:2')
        self.assertEqual(select_candidates(out,limit=1)[0]['node']['key'],'entity:2')
    def test_neutral_ranking(self):
        out=rerank_candidates([candidate(1,'cast',.9)],{}, {})
        self.assertEqual(out[0]['score']['ranking'],.9)
    def test_custom_alpha(self):
        p={'behavioral_preferences':{'entity_interests':[{'entity_id':1,'signal_score':1}]}}
        out=rerank_candidates([candidate(1,'cast',1)],p,{},alpha=.5)
        self.assertEqual(select_candidates(out)[0]['score']['ranking'],1.5)
    def test_explicit_base_selection(self):
        self.assertEqual(len(select_candidates([candidate(1,'cast')],score_field='base')),1)
if __name__=='__main__': unittest.main()
