"""Pure selected-path-v2 -> model context adapter. No I/O or generation."""
from copy import deepcopy
from hashlib import sha256
from time import perf_counter
from service.common.exploration_policy import MAX_PATH_NODES, MAX_EXPLANATION_PATHS
from service.rag.text_utils import clean_text, serialize_context

VERSION = 'path-context-v3'
MAX_CONTEXT_CHARS = 24000
ROLES = {'cast','director','screenwriter','author','original_author','original_story','genre','original_work'}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def build_path_context(result, *, max_chars=MAX_CONTEXT_CHARS):
    started = perf_counter()
    require(type(max_chars) is int and max_chars > 0, 'Invalid context budget')
    require(result.get('retrieval_version') == 'selected-path-v2' and result.get('provider_scope') in ('structured_only','integrated'), 'Unsupported retrieval contract')
    paths, nodes, relations = result['paths'], result['nodes'], result['relations']
    require(1 <= len(paths) <= MAX_EXPLANATION_PATHS, 'Invalid path count')
    nr, rr, er, fr, pr = {}, {}, {}, {}, {}
    node_registry, relation_registry, evidence_registry, fact_registry, physical_registry = {}, {}, {}, {}, {}
    context = {'version':VERSION,'provider_scope':result['provider_scope'],'paths':[], 'nodes':[], 'relations':[], 'evidence':[]}
    signatures = set()
    for path in paths:
        keys, refs = path['nodes'], path['relation_refs']
        pid = path['path_id']
        require(isinstance(pid,str) and bool(pid.strip()) and pid not in pr, 'Invalid path ID')
        require(2 <= len(keys) <= MAX_PATH_NODES and len(set(keys)) == len(keys) and keys[0] == result['root_key'] and len(refs)==len(keys)-1, 'Invalid path')
        signature = (tuple(keys),tuple(refs))
        require(signature not in signatures, 'Duplicate path'); signatures.add(signature)
        pref = f'P{len(pr)+1}'; pr[pid]=pref
        for i,key in enumerate(keys):
            require(key in nodes, 'Missing node')
            node = nodes[key]
            require(node.get('entity_type') != 'WORK' or i==len(keys)-1, 'WORK is terminal')
            if key in nr: continue
            ref = f'N{len(nr)+1}'; nr[key]=ref; node_registry[ref]=deepcopy(node)
            require(node.get('key')==key and node.get('kind') in ('content','entity','concept','topic','era') and isinstance(node.get('label'),str) and bool(node['label'].strip()), 'Invalid node metadata')
            item = {'ref':ref,'kind':node['kind'],'label':node['label']}
            for field in ('content_type','entity_type'):
                if node.get(field) is not None: item[field]=node[field]
            year_field = "edition_publication_year" if node.get("content_type") == "book" else "release_year"
            if node.get(year_field) is not None: item[year_field] = node[year_field]
            if node.get('overview'): item['overview']=clean_text(node['overview'],200)
            context['nodes'].append(item)
        for a,b,ref in zip(keys,keys[1:],refs):
            require(ref in relations, 'Missing relation')
            rel=relations[ref]
            require((rel['from_key'],rel['to_key'])==(a,b), 'Relation endpoint mismatch')
            if ref in rr: continue
            rref=f'R{len(rr)+1}'; rr[ref]=rref
            relation_registry[rref]=deepcopy(rel)
            item={'ref':rref,'from':nr[a],'to':nr[b],'direction':rel['direction'],'facts':[]}
            groups=rel['relations']; require(bool(groups), 'Empty relation')
            seen_roles=set()
            for group in sorted(groups,key=lambda g:g['role']):
                role=group['role']; edges=group['edges']
                if role in (
                    'assigned_keyword', 'extracted_topic',
                    'semantic_association', 'approved_temporal_background',
                    'topic_similarity_candidate',
                ):
                    require(result['provider_scope']=='integrated'
                            and role not in seen_roles and bool(edges),
                            'Invalid contextual relation')
                    seen_roles.add(role)
                    fref=f'F{len(fr)+1}'; fr[(ref,role)]=fref
                    claims=[]; edge_refs=[]
                    for edge in edges:
                        eid=edge['edge_key']
                        require(edge['relation_basis']==role
                                and edge['fact_status']=='contextual'
                                and edge['edge_ref']=={'table':'graph_store_v1.edge','id':eid}
                                and not edge.get('evidence'), 'Invalid contextual evidence')
                        require(eid not in physical_registry or
                                physical_registry[eid]==edge, 'Conflicting edge')
                        physical_registry[eid]=deepcopy(edge)
                        edge_refs.append(deepcopy(edge['edge_ref']))
                        claim={'relation_type':edge['relation_type']}
                        for field in ('candidate_tier','era_kind','era_label'):
                            if edge.get(field) is not None:
                                claim[field]=edge[field]
                        if edge.get('score') is not None:
                            claim['source_score']=float(edge['score'])
                        for field in ('origin','source_rank','confidence','evidence_level'):
                            value=edge.get('source_signals',{}).get(field)
                            if value is not None:
                                claim[field]=value
                        claims.append(claim)
                    item['facts'].append({'ref':fref,'role':role,
                        'fact_status':'contextual','associations':claims,
                        'evidence_refs':[]})
                    fact_registry[fref]={'relation_ref':rref,'role':role,
                        'edge_ids':[r['id'] for r in edge_refs],
                        'edge_refs':edge_refs,'evidence_refs':[],'work_ids':[]}
                    continue
                require(role in ROLES and role not in seen_roles and bool(edges), 'Unsupported or duplicate role'); seen_roles.add(role)
                fref=f'F{len(fr)+1}'; fr[(ref,role)]=fref
                fact={'ref':fref,'role':role,'evidence_refs':[]}
                if role == 'original_author':
                    fact['original_author_support'] = ('source_work' if any(e.get('original_author_support') == 'source_work' for e in edges) else 'credit_only')
                ids=[]; evidence_refs=set()
                types={e.get('original_type') for e in edges if e['role']=='original_story'}
                if len(types)==1 and None not in types and role in ('original_story','original_work'):
                    from service.rag.short_description import ORIGINAL_TYPES
                    typ=next(iter(types))
                    if typ in ORIGINAL_TYPES: fact['original_type']=typ
                for edge in sorted(edges,key=lambda e:e['content_entity_id']):
                    eid=edge['content_entity_id']; require(type(eid) is int and eid>0 and eid not in ids, 'Invalid physical edge'); ids.append(eid)
                    require(edge.get('fact_status')=='verified' and edge.get('evidence_status')=='checked' and edge.get('relation_basis')=='source_fact','Unverified edge')
                    require(edge['role'] in ('original_story','represents_work') if role=='original_work' else edge['role']==role, 'Physical role mismatch')
                    if eid in physical_registry: require(physical_registry[eid]==edge,'Conflicting physical edge')
                    else: physical_registry[eid]=deepcopy(edge)
                    for ev in sorted(edge.get('evidence',[]),key=lambda e:e['evidence_id']):
                        ident=ev['evidence_id']; require(type(ident) is int and ident>0 and ev.get('quote_valid') is not False,'Invalid evidence')
                        if ident not in er:
                            eref=f'E{len(er)+1}'; er[ident]=eref
                            evidence_registry[eref]={'edge_id':eid,'evidence':deepcopy(ev)}
                            entry={'ref':eref,'source':ev.get('source_name') or 'unknown'}
                            if ev.get('evidence_text'): entry['text']=clean_text(ev['evidence_text'],120)
                            context['evidence'].append(entry)
                        eref=er[ident]; require(evidence_registry[eref]=={'edge_id':eid,'evidence':ev},'Conflicting evidence identity'); evidence_refs.add(eref)
                if role=='original_work':
                    require({e['role'] for e in edges}=={'original_story','represents_work'},'Incomplete original bridge')
                fact['evidence_refs']=sorted(evidence_refs,key=lambda x:int(x[1:]))
                fact_registry[fref]={'relation_ref':rref,'role':role,'edge_ids':ids,'evidence_refs':fact['evidence_refs'][:], 'work_ids':deepcopy(group.get('work_ids',[]))}
                item['facts'].append(fact)
            context['relations'].append(item)
        context['paths'].append({'ref':pref,'nodes':[nr[k] for k in keys],'relations':[rr[r] for r in refs]})
    context['root']=nr[result['root_key']]
    require(set(nr)==set(nodes) and set(rr)==set(relations),'Unreferenced retrieval data')
    before=len(serialize_context(context)); actions=[]
    for collection,field in [('nodes','overview'),('evidence','text')]:
        if len(serialize_context(context))<=max_chars: break
        for item in context[collection]: item.pop(field,None)
        actions.append('removed_'+field)
    payload=serialize_context(context)
    require(len(payload)<=max_chars,'Required path facts exceed context budget; select a shorter path')
    # Include complete provenance in cache identity, not timing metrics.
    provenance=serialize_context({'context':context,'nodes':node_registry,'relations':relation_registry,'paths':pr})
    return {'context_version':VERSION,'context':context,'context_json':payload,'context_hash':sha256(payload.encode('utf-8')).hexdigest(),'provenance_hash':sha256(provenance.encode('utf-8')).hexdigest(),'node_registry':node_registry,'path_registry':{v:k for k,v in pr.items()},'relation_registry':relation_registry,'fact_registry':fact_registry,'physical_edge_registry':physical_registry,'evidence_registry':evidence_registry,'metrics':{'path_count':len(paths),'node_count':len(nr),'relation_count':len(rr),'fact_count':len(fr),'physical_edge_count':len(physical_registry),'evidence_count':len(er),'before_budget_chars':before,'context_chars':len(payload),'max_context_chars':max_chars,'budget_actions':actions,'elapsed_seconds':round(perf_counter()-started,6)}}
