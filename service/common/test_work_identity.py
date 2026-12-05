import unittest
from unittest.mock import Mock
from service.common.work_identity import resolve_work_books, normalize_work_keys, virtual_candidates


def edge(work, content, role, ident, media):
    return dict(root_id=work, content_id=content, link_role=role, content_entity_id=ident, content_type=media, title=str(content), entity_id=work)


class WorkIdentityTests(unittest.TestCase):
    def setUp(self):
        self.conn=Mock()
        self.s=Mock(EDGE='SELECT ... WHERE true')
        self.s.parse_path_key.side_effect=lambda k:(k.split(':')[0],int(k.split(':')[1]))
        self.s.canonical.side_effect=lambda conn,ids:{i:7 if i==8 else i for i in ids}
        self.book=edge(7,20,'represents_work',100,'book')
        self.movie=edge(7,10,'original_story',101,'movie')
        self.conn.execute.return_value.fetchall.return_value=[self.book]

    def test_canonical_and_book_identity(self):
        self.assertEqual(normalize_work_keys(self.conn,self.s,['entity:8','content:20','entity:9']),['content:20','content:20','entity:9'])

    def test_forward(self):
        groups,hidden=virtual_candidates(self.conn,self.s,10,'movie',[self.movie],[])
        self.assertEqual(hidden,{7})
        self.assertEqual(groups[20][0],(self.movie,[self.book],self.book))

    def test_visited_book_still_hides_work(self):
        groups,hidden=virtual_candidates(self.conn,self.s,10,'movie',[self.movie],[20])
        self.assertFalse(groups)
        self.assertEqual(hidden,{7})

    def test_reverse(self):
        self.conn.execute.return_value.fetchall.side_effect=[[self.book],[self.movie]]
        groups,hidden=virtual_candidates(self.conn,self.s,20,'book',[self.book],[])
        self.assertEqual(groups[10][0],(self.movie,[self.book],self.movie))

    def test_unmapped(self):
        self.conn.execute.return_value.fetchall.return_value=[]
        groups,hidden=virtual_candidates(self.conn,self.s,10,'movie',[self.movie],[])
        self.assertFalse(groups)
        self.assertFalse(hidden)

    def test_ambiguous(self):
        self.conn.execute.return_value.fetchall.return_value=[self.book,edge(7,21,'represents_work',102,'book')]
        with self.assertRaises(ValueError): resolve_work_books(self.conn,self.s.EDGE,[7])

    def test_final_cap(self):
        from service.personalization.ranking.candidate_selection import select_candidates
        def c(i,t,score):
            return {'node':{'key':f'entity:{i}','entity_type':t},'score':{'base':score,'ranking':score,'personalization_alpha':.2,'features':{'primary_role':'original_story' if t=='WORK' else 'cast'}}}
        result=select_candidates([c(1,'WORK',.99),c(2,'WORK',.98),c(3,'PERSON',.8),c(4,'PERSON',.7)])
        self.assertEqual(len(result),3)
        self.assertEqual(sum(x['node']['entity_type']=='WORK' for x in result),1)

class ProviderTests(unittest.TestCase):
    def test_mapped_and_terminal_candidates(self):
        from importlib import import_module
        from unittest.mock import patch
        s=import_module('structured_relations.migration.07_1_structured_candidates')
        movie=edge(7,10,'original_story',101,'movie')
        terminal=edge(9,10,'original_story',102,'movie')
        for e in [movie,terminal]: e.update(entity_type='WORK',entity_name=str(e['root_id']))
        book=edge(7,20,'represents_work',100,'book')
        conn=Mock()
        def query(conn,sql,params=(),**kw):
            if 'SELECT content_id,content_type' in sql: return [{'content_id':10,'content_type':'movie'}]
            return [movie,terminal]
        with patch.object(s,'normalize_work_keys',side_effect=lambda conn,module,keys:list(keys)), patch.object(s,'rows',side_effect=query), patch.object(s,'virtual_candidates',return_value=({20:[(movie,[book],book)]},{7})), patch.object(s,'entity_next_types',return_value=__import__('collections').defaultdict(set)), patch.object(s,'content_next_ids',return_value={20}):
            result=s.get_structured_candidates(conn,['content:10'],stats={})
        by_key={c['node']['key']:c for c in result}
        self.assertEqual(set(by_key),{'content:20','entity:9'})
        self.assertEqual(by_key['content:20']['score']['raw'],1.)
        self.assertEqual(by_key['entity:9']['score']['raw'],.92)
        self.assertFalse(by_key['entity:9']['is_expandable'])
        self.assertEqual({r['id'] for r in by_key['content:20']['relations'][0]['edge_refs']},{100,101})
