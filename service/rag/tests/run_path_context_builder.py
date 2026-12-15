# Read-only integration run of the path context builder on the v6 fixture.

from time import perf_counter
import json
import psycopg
from psycopg.rows import dict_row
from service.personalization.db import database_url
from service.rag.path_retrieval import retrieve_selected_paths
from service.rag.path_context_builder import build_path_context
from service.rag.tests.run_path_retrieval import MOVIE, BOOK, IDS, request


def main():
    start=perf_counter(); count=0
    with psycopg.connect(database_url(),row_factory=dict_row) as conn:
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        for a,b in [(MOVIE,BOOK),(BOOK,MOVIE)]:
            r=retrieve_selected_paths(conn,request(a,b,IDS)); x=build_path_context(r)
            assert x['metrics']['node_count']==2 and x['metrics']['physical_edge_count']==2
            assert x['context']['relations'][0]['facts'][0]['role']=='original_work'
            assert x['context']['relations'][0]['facts'][0]['original_type']=='소설'
            assert x['metrics']['evidence_count']==r['metrics']['evidence_count']
            assert x['provenance_hash']==build_path_context(r)['provenance_hash']
            print('[PASS]',a,b,x['metrics']); count+=1
            print(json.dumps(x['context'],ensure_ascii=False))
        try: build_path_context(r,max_chars=10)
        except ValueError: print('[PASS] Required facts budget rejection'); count+=1
        else: raise AssertionError('Budget violation')
    print(f'Passed: {count}/3 | elapsed={perf_counter()-start:.3f}s | LLM calls: 0 | DB writes: 0')
if __name__=='__main__': main()
