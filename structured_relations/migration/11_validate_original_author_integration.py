"""Read-only representative integration audit; no LLM or database writes."""
import importlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from copy import deepcopy

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row
from service.rag.path_retrieval import retrieve_selected_paths
from service.rag.path_context_builder import build_path_context
from service.rag.relation_detail import retrieve_relation_detail
from service.personalization.ranking.personalized_ranking import rerank_candidates
provider = importlib.import_module('structured_relations.migration.07_1_structured_candidates')
CASES = [(52519,1747,103245,None),(77119,1747,173578,None),
         (48194,5794,71863,'source_work'),(42286,45867,1492,'credit_only')]

def require(ok, message):
    if not ok: raise RuntimeError(message)

def refs(ids):
    return [{'table':'public.content_entity','id':i} for i in ids]

def main():
    load_dotenv(ROOT/'.env')
    db='content_exploration_shared_20261128'
    require(os.getenv('INTEGRATED_DATABASE_NAME')==db and os.getenv('DATABASE_URL'), 'Check database settings')
    results=[]
    with psycopg.connect(os.environ['DATABASE_URL'],dbname=db,row_factory=dict_row,autocommit=True) as conn:
        with conn.transaction():
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            # Inspect pre-pool candidates as well as actual selection: absence from a capped pool is not a policy failure.
            pools={}
            def capture(path):
                key=tuple(path)
                if key not in pools:
                    captured=[]
                    original=provider.select_provider_pool
                    def observe(candidates, **kw):
                        captured.extend(candidates)
                        return original(candidates, **kw)
                    with patch.object(provider,'select_provider_pool',side_effect=observe):
                        selected=provider.get_structured_candidates(conn,path,limit=100,stats={})
                    pools[key]=(captured,selected)
                return pools[key]
            for cid,eid,rid,support in CASES:
                c,e=f'content:{cid}',f'entity:{eid}'
                expected={'director','screenwriter'} if support is None else {'original_author'}
                for a,b in ((c,e),(e,c)):
                    candidates,selected=capture([a])
                    matches=[x for x in candidates if x['node']['key']==b]
                    require(len(matches)==1,f'{a}->{b}: missing or duplicate canonical candidate')
                    candidate=matches[0]
                    roles={r['role']:r for r in candidate['relations']}
                    require(expected<=roles.keys(),f'{a}->{b}: missing roles')
                    if support is None:
                        require('original_author' not in roles,f'{a}->{b}: disabled role exposed')
                        try: retrieve_relation_detail(conn,a,b,refs([rid]))
                        except ValueError as exc:
                            require('no longer eligible' in str(exc),f'Unexpected rejection: {exc}')
                        else: raise RuntimeError('Disabled edge accepted')
                    else:
                        rel=roles['original_author']
                        require(rel['original_author_support']==support,'Provider support mismatch')
                        require(rid in {x['id'] for x in rel['edge_refs']},'Missing expected edge')
                        require(rel['canonical_entity_id']==eid,'Canonical mismatch')
                        direction=rel['direction']
                        possible={provider.score('original_author',direction,expandable=x,cross=y,conditional_original_author=support=='credit_only') for x in (False,True) for y in (False,True)}
                        require(rel['score'] in possible,'Unexpected relation score')
                        edge_refs=refs([rid])
                        detail=retrieve_relation_detail(conn,a,b,edge_refs)['relations'][0]
                        require(detail['role']=='original_author','Detail role mismatch')
                        require((detail.get('original_author_support')=='credit_only')==(support=='credit_only'),'Detail support mismatch')
                        if support=='credit_only': require('확인되지' in detail['short_description'],'Missing uncertainty notice')
                        request={'root_key':a,'paths':[{'path_id':'audit','nodes':[a,b],'hops':[{'edge_refs':edge_refs}]}]}
                        context=build_path_context(retrieve_selected_paths(conn,request))
                        require(context['context']['relations'][0]['facts'][0]['original_author_support']==support,'RAG support mismatch')
                    # Same raw-to-base adapter as backend, neutral profile isolates preservation of provider score.
                    item=deepcopy(candidate); item['score']['base']=item['score']['raw']
                    ranked=rerank_candidates([item],{}, {})[0]
                    require(abs(ranked['score']['ranking']-item['score']['raw'])<1e-9,'Neutral rerank changed base')
                    results.append({'from':a,'to':b,'support':support,'roles':sorted(roles),'in_selected_pool':any(x['node']['key']==b for x in selected),'result':'passed'})
    print(json.dumps(results,ensure_ascii=False,indent=2))
    print('[DONE] read-only representative integration audit')

if __name__=='__main__': main()
