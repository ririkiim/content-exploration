"""Local running-server smoke test. No LLM calls unless --live is supplied."""
import argparse
from copy import deepcopy
import httpx

PAYLOAD={'root_key':'content:49640','paths':[{'path_id':'p1','nodes':['content:49640','content:86292','entity:120','content:127465'],'hops':[{'edge_refs':[{'table':'public.content_entity','id':i} for i in ids]} for ids in ([300314,301716],[301154],[303948])]}], 'personalize':False}

def main():
    parser=argparse.ArgumentParser(); parser.add_argument('--live',action='store_true'); parser.add_argument('--url',default='http://127.0.0.1:8000'); parser.add_argument('--user'); args=parser.parse_args()
    with httpx.Client(base_url=args.url,timeout=90) as c:
        url='/api/exploration/explain'
        for name, mutate in [('multiple paths',lambda p:p['paths'].append(deepcopy(p['paths'][0]))),('hop mismatch',lambda p:p['paths'][0]['hops'].pop()),('invalid edge',lambda p:p['paths'][0]['hops'][0]['edge_refs'][0].update(id=2**63-1))]:
            p=deepcopy(PAYLOAD); mutate(p); r=c.post(url,json=p); assert r.status_code==422,(name,r.status_code,r.text); print('[PASS]',name)
        if args.live:
            p=deepcopy(PAYLOAD)
            if args.user: p.update(personalize=True,external_user_key=args.user)
            first = c.post(url, json=p)

            print("[HTTP] status:", first.status_code)

            if first.is_error:
                print("[HTTP] response:", first.text)

            first.raise_for_status()
            a = first.json()
            second=c.post(url,json=p); second.raise_for_status(); b=second.json()
            assert a['generation_source']==b['generation_source']=='llm'
            assert b['cache_status']=='hit' and b['metrics']['api_calls']==0,(a,b)
            assert a['explanation']==b['explanation']
            print('[PASS] generation/cache',a['cache_status'],a['metrics'],b['cache_status'],b['metrics']); print(a['explanation']['text'])
        else: print('API calls=0 (invalid requests only)')
if __name__=='__main__': main()
