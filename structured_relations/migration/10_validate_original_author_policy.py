"""Read-only policy audit and scoring regression checks."""
import importlib
import json
import os
import sys
from pathlib import Path
from collections import Counter
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row
provider=importlib.import_module('structured_relations.migration.07_1_structured_candidates')

def main():
    for direction in ('content_to_entity','entity_to_content'):
        for expandable in (False,True):
            for cross in (False,True):
                a=provider.score('original_author',direction,expandable=expandable,cross=cross)
                b=provider.score('original_author',direction,expandable=expandable,cross=cross,conditional_original_author=True)
                if abs(a-b-.20)>1e-9: raise RuntimeError('Score regression')
    load_dotenv(ROOT/'.env')
    db='content_exploration_shared_20261128'
    if os.getenv('INTEGRATED_DATABASE_NAME')!=db: raise RuntimeError('Unexpected database')
    plan=json.loads((ROOT/'structured_relations/data/migration/08_original_author/plan.json').read_text(encoding='utf-8'))
    if plan['plan_hash']!='33ef3c27d969aa322c645c3367ae1454ffb81625407a9a970d7c5dad38a9d648': raise RuntimeError('Unexpected applied plan')
    expected={r['rid']:r['reason'] for r in plan['rows'] if r['reason']!='insufficient_source_work'}
    with psycopg.connect(os.environ['DATABASE_URL'],dbname=db,row_factory=dict_row,autocommit=True) as conn:
        with conn.transaction():
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            edges=provider.rows(conn,provider.EDGE+" AND ce.link_role='original_author'",label='eligible_original_authors')
            supported=provider.original_author_support(conn,edges)
            actual={e['content_entity_id']:'supported_original_work' if e['content_entity_id'] in supported else 'review_tmdb_source_work' for e in edges}
            mismatch=sorted(i for i in expected.keys()|actual.keys() if expected.get(i)!=actual.get(i))
            print(json.dumps({'counts':dict(Counter(actual.values())),'mismatch_ids':mismatch,'score_checks':'passed'},indent=2))
            if mismatch: raise RuntimeError('Policy differs from applied plan; inspect before service use')
    print('[DONE] read-only policy audit')
if __name__=='__main__': main()
