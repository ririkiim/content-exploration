"""HTTP regression for v6 against local server; no writes or LLM requests."""
import httpx
from time import perf_counter
from service.rag.tests.run_path_retrieval import MOVIE,BOOK,WORK,IDS,refs

def main():
    start=perf_counter(); count=0
    with httpx.Client(base_url='http://127.0.0.1:8000',timeout=45,trust_env=False) as client:
        def detail(a,b,ids): return client.post('/api/relations/detail',json={'from_key':a,'to_key':b,'edge_refs':refs(ids)})
        for a,b,label,text in [(MOVIE,BOOK,'원작','영화 《채식주의자》의 원작 소설입니다.'),(BOOK,MOVIE,'각색 작품','소설 《채식주의자》를 원작으로 한 영화입니다.')]:
            r=detail(a,b,IDS); r.raise_for_status(); data=r.json(); g=data['relations'][0]
            assert data['generation_source']=='rule_based' and g['role']=='original_work' and g['role_label']==label and g['short_description']==text
            assert {e['content_entity_id'] for e in g['edges']}==set(IDS) and all(e['evidence'] for e in g['edges'])
            print(f'[PASS] role_label={label} | short_description={text}'); count+=1
        for a,b,ids in [(MOVIE,BOOK,[300314]),(MOVIE,BOOK,[True]),(WORK,BOOK,[301716])]:
            r=detail(a,b,ids); assert r.status_code==422,r.text; print('[PASS] Invalid detail rejected',ids); count+=1
        def explore(path,visited=(),status=200):
            r=client.post('/api/explore',json={'path':path,'visited_node_keys':list(visited)}); assert r.status_code==status,r.text; return r.json()
        for a,b,label in [(MOVIE,BOOK,'원작'),(BOOK,MOVIE,'각색 작품')]:
            r=explore([a]); candidates=r['candidates']; assert len(candidates)<=3 and r['pool_count']<=6
            c=next(c for c in candidates if c['node']['key']==b); g=c['relations'][0]
            assert g['role_label']==label and g['role']=='original_work' and {x['id'] for x in g['edge_refs']}==set(IDS)
            assert all(x['short_description'].endswith('입니다.') for c in candidates for x in c['relations'])
            print('[PASS] Explore',label,'|',g['short_description']); count+=1
        for visited in ([BOOK],[WORK]):
            r=explore([MOVIE],visited); assert all(c['node']['key'] not in (BOOK,WORK) for c in r['candidates']); print('[PASS] Visited',visited); count+=1
        for path in ([MOVIE,BOOK],[BOOK,MOVIE]):
            r=explore(path); assert r['path']==path and r['current_depth']==1; print('[PASS] Valid path',path); count+=1
        explore([MOVIE,WORK,BOOK],status=422); print('[PASS] Duplicate WORK/CONTENT rejected'); count+=1
    print(f'Passed: {count}/12 | elapsed={perf_counter()-start:.3f}s')
if __name__=='__main__': main()
