"""Read-only PostgreSQL regression for v6; no LLM or HTTP."""
from time import perf_counter
import psycopg
from psycopg.rows import dict_row
from service.personalization.db import database_url
from service.rag.path_retrieval import retrieve_selected_paths
from service.rag.retrieval import structured

MOVIE, BOOK, WORK = 'content:49640','content:86292','entity:54793'
IDS = [300314,301716]
def refs(ids): return [{'table':'public.content_entity','id':i} for i in ids]
def request(a,b,ids):
    return {'root_key':a,'paths':[{'path_id':'p','nodes':[a,b],'hops':[{'edge_refs':refs(ids)}]}]}
def main():
    start=perf_counter(); count=0
    with psycopg.connect(database_url(),row_factory=dict_row) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        for a,b,d in [(MOVIE,BOOK,'movie_to_book'),(BOOK,MOVIE,'book_to_movie'),(MOVIE,WORK,'movie_to_book')]:
            r=retrieve_selected_paths(conn,request(a,b,IDS)); g=r['relations']['R1']
            assert g['direction']==d and g['relations'][0]['role']=='original_work'
            assert r['metrics']['physical_edge_count']==2 and r['metrics']['relation_count']==1
            assert all(e['evidence'] for e in g['relations'][0]['edges'])
            print('[PASS]',d,r['metrics']); count+=1
        for a,b,ids in [(MOVIE,BOOK,[300314]),(MOVIE,BOOK,[301716]),(MOVIE,BOOK,[300314,301716,1]),(WORK,BOOK,[301716])]:
            try: retrieve_selected_paths(conn,request(a,b,ids))
            except ValueError: print('[PASS] Invalid bridge rejected',a,b,ids); count+=1
            else: raise AssertionError('Invalid bridge accepted')
        pool=structured.get_structured_candidates(conn,[MOVIE]); assert any(c['node']['key']==BOOK for c in pool); assert all(c['node']['key']!=WORK for c in pool)
        print('[PASS] Provider forward'); count+=1
        pool=structured.get_structured_candidates(conn,[BOOK]); assert any(c['node']['key']==MOVIE for c in pool)
        print('[PASS] Provider reverse'); count+=1
        for visited in ([BOOK],[WORK]):
            pool=structured.get_structured_candidates(conn,[MOVIE],visited_node_keys=visited)
            assert all(c['node']['key'] not in (BOOK,WORK) for c in pool)
            print('[PASS] Visited identity',visited); count+=1
        row=conn.execute(structured.EDGE+" AND ce.link_role='original_story' AND NOT EXISTS (SELECT 1 FROM public.content_entity b JOIN public.entity be ON be.entity_id=b.entity_id JOIN public.content bc ON bc.content_id=b.content_id WHERE COALESCE(be.canonical_entity_id,be.entity_id)=r.entity_id AND b.link_role='represents_work' AND b.fact_status='verified' AND b.evidence_status='checked' AND b.next_hop_eligible AND b.relation_basis='source_fact' AND bc.merge_status='ACTIVE' AND bc.content_type='book') ORDER BY ce.content_entity_id LIMIT 1").fetchone()
        assert row, 'No unlinked WORK fixture'
        m=f"content:{row['content_id']}"; w=f"entity:{row['root_id']}"
        pool=structured.get_structured_candidates(conn,[m]); matches=[c for c in pool if c['node']['key']==w]
        assert matches and not matches[0]['is_expandable'] and matches[0]['terminal_reason']=='unlinked_work'
        assert structured.get_structured_candidates(conn,[m,w])==[]
        r=retrieve_selected_paths(conn,request(m,w,[row['content_entity_id']])); assert r['relations']['R1']['relations'][0]['role']=='original_story'
        print('[PASS] Unlinked terminal WORK',m,w); count+=1
    print(f'Passed: {count}/12 | elapsed={perf_counter()-start:.3f}s | LLM calls: 0 | DB writes: 0')
if __name__=='__main__': main()
