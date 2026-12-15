# Tests for survey favorite handling.

import unittest
from service.personalization.ranking.personalized_ranking import rerank_candidates

class SurveyFavoritesTests(unittest.TestCase):
    def rank(self,key,values,features=(),behavior=None):
        profile={'initial_preferences':{'keyword':{'explicit':[{'preference_value':v,'effective_weight':w} for v,w in values]}},'behavioral_preferences':behavior or {}}
        return rerank_candidates([{'node':{'key':key},'score':{'base':.5}}],profile,{key:features})[0]['score']['personalization']
    def test_direct(self):
        self.assertEqual(self.rank('content:1',[('survey-target:content:1',1)]),1)
        self.assertEqual(self.rank('content:2',[('survey-target:content:1',1)]),0)
    def test_feedback_precedence(self):
        self.assertEqual(self.rank('entity:1',[('survey-target:entity:1',1)],behavior={'entity_interests':[{'entity_id':1,'signal_score':-1}]}),-1)
    def test_person_feature(self):
        self.assertEqual(self.rank('content:2',[('survey-person-feature:1',.65)],[('keyword','survey-person-feature:1',None)]),.65)
    def test_era_feature(self):
        self.assertEqual(self.rank('content:2',[('survey-era-feature:era:1',.45)],[('keyword','survey-era-feature:era:1',None)]),.45)
