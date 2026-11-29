"""Read-only structured provider. Scores are provisional, not cross-provider calibrated."""
import math
from collections import defaultdict

ROLES = {'movie': ('cast','director','screenwriter','original_author','original_story','genre'), 'tv': ('cast','director','screenwriter','original_author','genre'), 'book': ('author','represents_work')}
BASE = {'cast': .62,'director': .78,'screenwriter': .70,'original_author': .86,'original_story': .92,'genre': .38,'author': .86,'represents_work': .92}
REVERSE = dict(BASE, cast=.65, director=.78, genre=.40)
EDGE = '''SELECT ce.content_entity_id, ce.content_id, ce.entity_id,
 COALESCE(e.canonical_entity_id,e.entity_id) AS root_id, r.entity_name, r.entity_type,
 c.content_type, c.title, ce.link_role
 FROM public.content_entity ce JOIN public.entity e ON e.entity_id=ce.entity_id
 JOIN public.entity r ON r.entity_id=COALESCE(e.canonical_entity_id,e.entity_id)
 JOIN public.content c ON c.content_id=ce.content_id
 WHERE ce.fact_status='verified' AND ce.evidence_status='checked'
 AND ce.next_hop_eligible AND ce.relation_basis='source_fact' AND c.merge_status='ACTIVE'
 AND ((c.content_type='movie' AND ce.link_role IN ('cast','director','screenwriter','original_author','original_story','genre'))
 OR (c.content_type='tv' AND ce.link_role IN ('cast','director','screenwriter','original_author','genre'))
 OR (c.content_type='book' AND ce.link_role IN ('author','represents_work')))
 AND ((ce.link_role='genre' AND r.entity_type='GENRE') OR (ce.link_role IN ('original_story','represents_work') AND r.entity_type='WORK') OR (ce.link_role IN ('cast','director','screenwriter','original_author','author') AND r.entity_type='PERSON'))'''

def rows(conn, sql, params=()):
    return conn.execute(sql, params).fetchall()

def canonical(conn, ids):
    if not ids: return {}
    data=rows(conn, '''SELECT e.entity_id, COALESCE(e.canonical_entity_id,e.entity_id) root_id,
    r.entity_id AS found, r.canonical_entity_id AS parent, e.entity_type, r.entity_type AS root_type
    FROM public.entity e LEFT JOIN public.entity r ON r.entity_id=COALESCE(e.canonical_entity_id,e.entity_id)
    WHERE e.entity_id=ANY(%s::bigint[])''',(list(ids),))
    if len(data)!=len(set(ids)) or any(x['found'] is None or x['parent'] is not None or x['entity_type']!=x['root_type'] for x in data):
        raise ValueError('Unknown or invalid canonical entity')
    return {x['entity_id']:x['root_id'] for x in data}

def members(conn, roots):
    out=defaultdict(list)
    if roots:
        for x in rows(conn, '''SELECT entity_id, entity_id root_id FROM public.entity WHERE entity_id=ANY(%s::bigint[])
        UNION ALL SELECT entity_id,canonical_entity_id FROM public.entity WHERE canonical_entity_id=ANY(%s::bigint[])''',(list(roots),list(roots))): out[x['root_id']].append(x['entity_id'])
    return out

def billing(conn, edges):
    ids=[x['content_entity_id'] for x in edges if x['link_role']=='cast']
    if not ids: return {}
    data=rows(conn, '''SELECT content_entity_id,source_name, MIN((evidence_location #>> '{credit,billing_order}')::integer) AS ord
    FROM public.content_entity_evidence WHERE content_entity_id=ANY(%s::bigint[]) AND evidence_type='metadata'
    AND source_name IN ('kmdb','tmdb') AND (evidence_location #>> '{credit,billing_order}') ~ '^[0-9]{1,6}$'
    GROUP BY 1,2''',(ids,))
    out=defaultdict(dict)
    for x in data: out[x['content_entity_id']][x['source_name']]=x['ord']
    return out

def genre_stats(conn):
    data=rows(conn, 'WITH edges AS ('+EDGE+" AND ce.link_role='genre') SELECT content_type,root_id,COUNT(DISTINCT content_id) df FROM edges GROUP BY GROUPING SETS ((content_type,root_id),(content_type))")
    return {(x['content_type'],x['root_id']):x['df'] for x in data}

def score(role, direction, order=None, idf=0., expandable=False, cross=False):
    base=(BASE if direction=='content_to_entity' else REVERSE)[role]
    bonus=(.18/(1+order/3) if order is not None else 0) if role=='cast' else (.18*idf if role=='genre' else 0)
    return min(1.,base+bonus+.04*expandable+.04*cross)

def parse(key):
    kind, sep, value=key.partition(':')
    if not sep or kind not in ('content','entity') or not value.isascii() or not value.isdigit() or not 0<int(value)<2**63: raise ValueError('Invalid structured node key')
    return kind,int(value)

def get_structured_candidates(conn, path, limit=30, stats=None):
    if not 1<=len(path)<=4 or not 1<=limit<=100: raise ValueError('Invalid path or limit')
    parsed=[parse(k) for k in path]
    roots=canonical(conn,{i for k,i in parsed if k=='entity'})
    path=[f'{k}:{roots[i] if k=="entity" else i}' for k,i in parsed]
    if len(set(path))!=len(path): raise ValueError('Repeated node')
    if len(path)==4: return []
    kind, ident=parse(path[-1]); forward=kind=='content'; direction='content_to_entity' if forward else 'entity_to_content'
    visited_c=[i for k,i in map(parse,path) if k=='content']; visited_e=[i for k,i in map(parse,path) if k=='entity']
    source_type=None
    if visited_c:
        cs=rows(conn,"SELECT content_id,content_type FROM public.content WHERE content_id=ANY(%s::bigint[]) AND merge_status='ACTIVE'",(visited_c,))
        types={x['content_id']:x['content_type'] for x in cs}
        if len(types)!=len(visited_c): raise ValueError('Unknown or inactive content')
        source_type=types[visited_c[-1]]
    if forward:
        edges=rows(conn,EDGE+' AND ce.content_id=%s AND NOT (r.entity_id=ANY(%s::bigint[]))',(ident,visited_e))
    else:
        edges=rows(conn,EDGE+' AND ce.entity_id=ANY(%s::bigint[]) AND NOT (ce.content_id=ANY(%s::bigint[]))',(members(conn,[ident])[ident],visited_c))
    if not edges: return []
    groups=defaultdict(list)
    for x in edges: groups[x['root_id'] if forward else x['content_id']].append(x)
    orders=billing(conn,edges)
    if stats is None and any(x['link_role']=='genre' for x in edges): stats=genre_stats(conn)
    stats=stats or {}
    # One batched adjacency query; only distinct candidate/type pairs returned.
    if forward:
        mm=members(conn,list(groups)); all_ids=[i for v in mm.values() for i in v]
        adj=rows(conn,'SELECT DISTINCT root_id,content_type FROM ('+EDGE+' AND ce.entity_id=ANY(%s::bigint[]) AND NOT (ce.content_id=ANY(%s::bigint[]))) q',(all_ids,visited_c))
        next_types=defaultdict(set)
        for x in adj: next_types[x['root_id']].add(x['content_type'])
    else:
        adj=rows(conn,'SELECT DISTINCT content_id FROM ('+EDGE+' AND ce.content_id=ANY(%s::bigint[]) AND NOT (r.entity_id=ANY(%s::bigint[]))) q',(list(groups),visited_e))
        next_ids={x['content_id'] for x in adj}
    result=[]
    for gid, group in groups.items():
        x=group[0]; has_next=bool(next_types[gid]) if forward else gid in next_ids
        expandable=has_next and len(path)<3
        if forward and not has_next and x['entity_type']!='WORK': continue
        cross=bool(source_type and (any(t!=source_type for t in next_types[gid]) if forward else x['content_type']!=source_type))
        rel=[]
        for role in sorted({y['link_role'] for y in group}):
            rr=[y for y in group if y['link_role']==role]; by_source=defaultdict(list)
            for y in rr:
                for s,o in orders.get(y['content_entity_id'],{}).items(): by_source[s].append(o)
            preferred=['kmdb','tmdb'] if x['content_type']=='movie' else ['tmdb']
            src=next((s for s in preferred if by_source[s]),None); order=min(by_source[src]) if src else None
            n=stats.get((x['content_type'],None),0); df=stats.get((x['content_type'],x['root_id']),0)
            idf=math.log((n+1)/(df+1))/math.log(n+1) if n and role=='genre' else 0.
            rel.append(dict(role=role,direction=direction,edge_refs=[{'table':'public.content_entity','id':y['content_entity_id'],'original_entity_id':y['entity_id']} for y in sorted(rr,key=lambda y:y['content_entity_id'])],canonical_entity_id=x['root_id'],fact_status='verified',evidence_status='checked',relation_basis='source_fact',next_hop_eligible=True,billing_source=src,billing_order=order,idf=idf,score=score(role,direction,order,idf,expandable,cross)))
        rel.sort(key=lambda r:(-r['score'],r['role']))
        node=dict(key=f'{"entity" if forward else "content"}:{gid}',kind='entity' if forward else 'content',id=gid,label=x['entity_name'] if forward else x['title'])
        node['entity_type' if forward else 'content_type']=x['entity_type'] if forward else x['content_type']
        result.append(dict(node=node,from_key=path[-1],depth=len(path),provider='structured',score=dict(raw=rel[0]['score'],calibrated=None,version='structured-v1',features=dict(primary_role=rel[0]['role'],cross_media=cross)),relations=rel,is_expandable=expandable,terminal_reason=None if expandable else ('hop_limit' if len(path)==3 else 'no_structured_neighbor')))
    result.sort(key=lambda c:(-c['score']['raw'],c['node']['key']))
    # Round-robin role coverage in provider pool, then preserve score order.
    selected=[]; seen=set()
    for c in result:
        role=c['score']['features']['primary_role']
        if role not in seen and len(selected)<limit: selected.append(c); seen.add(role)
    keys={c['node']['key'] for c in selected}
    selected.extend(c for c in result if c['node']['key'] not in keys and len(selected)<limit)
    return sorted(selected,key=lambda c:(-c['score']['raw'],c['node']['key']))
