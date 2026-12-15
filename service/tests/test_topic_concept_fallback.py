# Tests for the topic-to-concept fallback.

import unittest
from unittest.mock import Mock
from service.contextual_provider import load_topic_concept_fallback, contextual_edge_refs, contextual_expandable_keys
from service.rag.contextual_retrieval import load_selected_contextual_edges

class FallbackTests(unittest.TestCase):
    def test_forward_and_visited(self):
        conn=Mock(); conn.execute.return_value.fetchall.return_value=[]
        self.assertEqual(load_topic_concept_fallback(conn,'concept:c'),[])
        conn.execute.assert_not_called()
        conn.execute.return_value.fetchall.return_value=[{'target_key':'concept:c'}]
        conn.execute.return_value.fetchone.return_value=(1,)
        self.assertEqual(len(load_topic_concept_fallback(conn,'topic:1',['content:2'])),1)
        sql,args=conn.execute.call_args.args
        self.assertIn('CONTENT_CONCEPT',sql)
        self.assertEqual(args,('concept:c',['content:2','topic:1']))
        conn.execute.return_value.fetchone.return_value=None
        self.assertEqual(load_topic_concept_fallback(conn,'topic:1',['content:2']),[])
    def test_path_refs(self):
        conn=Mock(); conn.execute.side_effect=[[],[{'edge_key':'e'}]]
        self.assertEqual(contextual_edge_refs(conn,'topic:1','concept:c'),[{'table':'graph_store_v1.edge','id':'e'}])
        conn=Mock(); conn.execute.side_effect=[[]]
        self.assertEqual(contextual_edge_refs(conn,'concept:c','topic:1'),[])
    def test_expandability(self):
        conn=Mock(); bridge=Mock(); bridge.fetchall.return_value=[{'target_key':'concept:c'}]; work=Mock(); work.fetchone.return_value=(1,)
        conn.execute.side_effect=[[],[],bridge,work]
        self.assertEqual(contextual_expandable_keys(conn,['topic:1'],['content:2']),{'topic:1'})
    def test_rag(self):
        conn=Mock(); conn.execute.side_effect=[[],[],[],[{'edge_key':'e','edge_group':'TOPIC_CONCEPT','relation_type':'TOPIC_CONCEPT_FALLBACK'}],[]]
        edge=load_selected_contextual_edges(conn,'topic:1','concept:c',['e'])[0]
        self.assertEqual(edge['relation_basis'],'semantic_association')
        self.assertEqual(edge['fact_status'],'contextual')
        sql,args=conn.execute.call_args_list[3].args
        self.assertNotIn(' OR ',sql)
        self.assertEqual(args,[['e'],'topic:1','concept:c'])

if __name__=='__main__': unittest.main()
