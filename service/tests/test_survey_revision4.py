# Tests for onboarding survey revision 4.

import unittest
from service.backend.onboarding_genres import representatives
from service.backend.onboarding_themes import THEMES, expand_themes
class TestSurvey(unittest.TestCase):
    def test_genres(self):
        for value,expected in [('SF/판타지',{'SF','판타지'}),('액션/모험',{'액션','모험'}),('SF',{'SF'}),('액션',{'액션'}),('Science Fiction',{'SF'}),('멜로/로맨스',{'멜로','로맨스'})]:
            self.assertEqual(representatives(value),expected)
    def test_expansion(self):
        names=list(THEMES)[:2]
        class Conn:
            def execute(self,sql,args):
                self.rows=[dict(seed_key=k,preference_type='keyword',display_label=k,weight=1.,quality=1.) for k in args[0]]
                self.rows += [dict(seed_key=args[0][0],preference_type='topic',display_label='주제',weight=.35,quality=1.)]*2
                return self
            def fetchall(self): return self.rows
        rows=expand_themes(Conn(),names)
        self.assertEqual(len([r for r in rows if r['preference_type']=='topic']),1)
        self.assertAlmostEqual(next(r['preference_weight'] for r in rows if r['preference_type']=='topic'),.35/2**.5)
    def test_empty(self): self.assertEqual(expand_themes(None,[]),[])
if __name__=='__main__': unittest.main()
