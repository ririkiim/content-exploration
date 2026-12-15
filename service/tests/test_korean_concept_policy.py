# Tests for the Korean concept label policy.

import unittest
from service.contextual_provider import korean_concept

class KoreanConceptTests(unittest.TestCase):
    def test_only_concept(self):
        for label, expected in [('알츠하이머', True), ('AI', False), ('الزهايمر', False), ('K팝', True)]:
            self.assertEqual(korean_concept({'node_type':'CONCEPT','display_label':label}), expected)
        for kind in ('TOPIC','CONTENT','ERA'):
            self.assertFalse(korean_concept({'node_type':kind,'display_label':'한국어'}))

    def test_ranked_provider_policy(self):
        from unittest.mock import patch, Mock
        from service import contextual_provider as p
        def run(scores, overlap=(), group='CONCEPT_RELATION', root='content:1'):
            nodes={k:dict(node_key=k,node_type='CONCEPT',node_subtype='TOPIC',display_label=label) for k,label,score in scores}
            edges=[dict(edge_key=str(i),neighbor_key=k,edge_group=group,score=score) for i,(k,label,score) in enumerate(scores)]
            conn=Mock()
            def execute(sql,args):
                if 'contextual_overlap' in sql:
                    return [dict(left_key=a,right_key=b) for a,b in overlap]
                return []
            conn.execute.side_effect=execute
            with patch.object(p,'load_contextual_neighbors',return_value={'semantic':edges,'temporal':[],'topic_candidate':[]}), patch.object(p,'load_contextual_nodes',return_value=nodes):
                result=p.rank_contextual_neighbors(conn,root)
            return [x['node']['node_key'] for x in result]
        a,b='concept:a','concept:b'
        self.assertEqual(run([(a,'angel',.95),(b,'천사',.95)],[(a,b)]),[b,a])
        self.assertEqual(run([(a,'angel',.95),(b,'천사',.85)]),[a,b])
        self.assertEqual(run([(a,'스키',.95),(b,'스키',.95)],[(a,b)]),[a,b])
        self.assertEqual(run([(a,'angel',.95),(b,'천사',.95)],group='CONTENT_CONCEPT'),[b,a])
        self.assertEqual(run([(a,'angel',.95),(b,'천사',.95)],root='concept:root'),[b])
        self.assertEqual(run([(a,'AI',.95)]),[a])
        self.assertEqual(run([(a,'AI',.95),(a,'AI',.95)]),[a])
