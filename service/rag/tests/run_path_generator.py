"""Read-only path regression; explicit --live enables one call per case."""
import argparse
import json
from pathlib import Path
from time import perf_counter

MOVIE, BOOK, PERSON, OTHER_BOOK = 'content:49640', 'content:86292', 'entity:120', 'content:127465'
CASES = {
    'single': [[MOVIE, BOOK]],
    'multi-hop': [[MOVIE, PERSON, OTHER_BOOK]],
    'long-path': [[MOVIE, BOOK, PERSON, OTHER_BOOK]],
    'reverse-long': [[OTHER_BOOK, PERSON, BOOK, MOVIE]],
}

def build_request(paths, normalize, direct_edges, bridge_edges):
    """Resolve fixture nodes in batch; never invent a physical edge ID."""
    if not isinstance(paths, list) or len(paths) != 1:
        raise ValueError('Expected exactly one path')
    for p in paths:
        if not isinstance(p, list) or not 2 <= len(p) <= 11 or not all(isinstance(k,str) for k in p):
            raise ValueError('Expected 2–11 node keys per path')
    keys = list(dict.fromkeys(k for p in paths for k in p))
    mapping = dict(zip(keys, normalize(keys), strict=True))
    paths = [[mapping[k] for k in p] for p in paths]
    root = paths[0][0]
    if any(p[0]!=root or len(set(p))!=len(p) for p in paths) or len({tuple(p) for p in paths})!=len(paths):
        raise ValueError('Root mismatch, repeated canonical node or duplicate path')
    pairs = sorted({(a,b) for p in paths for a,b in zip(p,p[1:])})
    direct = [(a,b) for a,b in pairs if a.split(':')[0]!=b.split(':')[0]]
    virtual = [(a,b) for a,b in pairs if a.startswith('content:') and b.startswith('content:')]
    if len(direct)+len(virtual)!=len(pairs):
        raise ValueError('Unsupported pair')
    ids = direct_edges(direct)
    ids.update(bridge_edges(virtual))
    result = []
    for i,p in enumerate(paths,1):
        hops=[]
        for a,b in zip(p,p[1:]):
            selected=sorted(set(ids.get((a,b),[])))
            if not 1<=len(selected)<=64:
                raise ValueError(f'Missing or oversized eligible edge set: {a} -> {b}')
            hops.append({'edge_refs':[{'table':'public.content_entity','id':v} for v in selected]})
        result.append({'path_id':f'p{i}','nodes':p,'hops':hops})
    return {'root_key':root,'paths':result}


def resolve_request(conn, paths):
    from service.rag import retrieval as legacy
    from service.common.work_identity import normalize_work_keys, virtual_pairs
    def direct(pairs):
        edges=legacy.load_edges(conn,pairs)
        return {p:[e['content_entity_id'] for e in edges.get(legacy.pair_identity(*p), []) if e['role']!='represents_work'] for p in pairs}
    def virtual(pairs):
        numeric=[tuple(legacy.structured.parse(k)[1] for k in p) for p in pairs]
        bridges=virtual_pairs(conn,legacy.structured,numeric)
        return {p:[row['content_entity_id'] for original,books in bridges.get(frozenset(n),[]) for row in [original]+books] for p,n in zip(pairs,numeric)}
    return build_request(paths,lambda keys:normalize_work_keys(conn,legacy.structured,keys),direct,virtual)


def coverage(bundle, result):
    ctx=bundle['context']; answer=result['explanation']; used=set(answer['fact_refs']); nodes=set(answer['node_refs'])
    relations={r['ref']:r for r in ctx['relations']}
    return [{'path':p['ref'],'hops':len(p['relations']), 'referenced_hops':sum(any(f['ref'] in used for f in relations[r]['facts']) for r in p['relations']), 'nodes':len(p['nodes']), 'referenced_nodes':sum(n in nodes for n in p['nodes'])} for p in ctx['paths']]


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true'); parser.add_argument('--user')
    parser.add_argument('--case',choices=[*CASES,'all'],default=None)
    parser.add_argument('--paths-file',type=Path,help='UTF-8 JSON array containing one node-key array')
    parser.add_argument('--request-file',type=Path,help='Exact selected path request including edge refs')
    args=parser.parse_args()
    if sum(x is not None for x in (args.paths_file,args.request_file,args.case))>1: parser.error('Choose one input option')
    if args.request_file: cases={'custom':json.loads(args.request_file.read_text(encoding='utf-8-sig'))}
    elif args.paths_file: cases={'custom':json.loads(args.paths_file.read_text(encoding='utf-8-sig'))}
    elif args.case=='all': cases=CASES
    else: cases={args.case or 'single':CASES[args.case or 'single']}
    import psycopg
    from psycopg.rows import dict_row
    from service.personalization.db import database_url
    from service.personalization.profiles.unified_preference_profile import build_unified_preference_profile
    from service.rag.path_retrieval import retrieve_selected_paths
    from service.rag.path_context_builder import build_path_context
    from service.rag.path_generator import validate_answer, build_prompt
    from service.rag.path_service import PathExplanationService, GenerationUnavailable
    from service.rag.personalization_context import build_personalization_context
    start=perf_counter(); calls=0; passed=0; failures=[]; bundles={}
    # Preflight every fixture before spending any API calls; release DB before generation.
    for name,paths in cases.items():
        t=perf_counter()
        try:
            with psycopg.connect(database_url(),row_factory=dict_row) as conn:
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
                request=paths if args.request_file else resolve_request(conn,paths)
                bundle=build_path_context(retrieve_selected_paths(conn,request))
            bundles[name]=(bundle,request,perf_counter()-t)
        except (ValueError,KeyError) as exc:
            failures.append(name); print(f'[FAIL] {name}: {exc}')
    if failures: raise SystemExit('Preflight failed; no LLM calls made')
    profile=build_unified_preference_profile(args.user) if args.user else None
    personal=build_personalization_context(profile)
    print('Personalization context:',json.dumps(personal['context'],ensure_ascii=False))
    service=PathExplanationService()
    for name,(bundle,request,retrieval_time) in bundles.items():
        t=perf_counter(); ctx=bundle['context']; labels={n['ref']:n['label'] for n in ctx['nodes']}
        print(f'\n[CASE] {name}')
        for p in ctx['paths']: print(p['ref'], ' -> '.join(labels[n] for n in p['nodes']))
        print('Request:',json.dumps(request,ensure_ascii=False))
        print('Context metrics:',json.dumps(bundle['metrics'],ensure_ascii=False))
        try:
            if args.live:
                result=service.explain(bundle,profile=profile)
                calls+=result['metrics']['api_calls']
                print(json.dumps(result,ensure_ascii=False,indent=2))
                print('Reference coverage:',json.dumps(coverage(bundle,result),ensure_ascii=False))
                validate_answer(json.dumps(result['explanation'],ensure_ascii=False),bundle,personal)
            else:
                print('Prompt chars:',len(build_prompt(bundle,personal)))
                print('Offline: context and prompt only; no explanation generated')
        except GenerationUnavailable as exc:
            failures.append(name); print(f'[FAIL] {name}: {exc.code}')
        except ValueError as exc:
            failures.append(name); print(f'[FAIL] {name}: {exc}')
        else:
            passed+=1; print(f'[PASS] {name} | retrieval+context={retrieval_time:.3f}s | generation+validation={perf_counter()-t:.3f}s')
    print(f'Passed: {passed}/{len(cases)} | elapsed={perf_counter()-start:.3f}s | API calls={calls}')
    if failures: raise SystemExit(1)

if __name__=='__main__': main()
