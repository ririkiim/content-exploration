"""Read-only structured provider v3.
Pass genre_stats(conn) as stats to reuse a snapshot in the service.
Expandability is structured-only; final decisions belong to the integrated engine.
Scores are provisional, not cross-provider calibrated.
"""
import math
import sys
from time import perf_counter
from collections import defaultdict

ROLES = {'movie': ('cast','director','screenwriter','original_author','original_story','genre'), 'tv': ('cast','director','screenwriter','original_author','genre'), 'book': ('author','represents_work')}
BASE = {'cast': .62,'director': .78,'screenwriter': .70,'original_author': .86,'original_story': .92,'genre': .38,'author': .86,'represents_work': .92}
REVERSE = dict(BASE, cast=.65, director=.78, genre=.40)
ELIGIBLE_FILTER = "ce.fact_status='verified' AND ce.evidence_status='checked'\n AND ce.next_hop_eligible AND ce.relation_basis='source_fact' AND c.merge_status='ACTIVE'\n AND ((c.content_type='movie' AND ce.link_role IN ('cast','director','screenwriter','original_author','original_story','genre'))\n OR (c.content_type='tv' AND ce.link_role IN ('cast','director','screenwriter','original_author','genre'))\n OR (c.content_type='book' AND ce.link_role IN ('author','represents_work')))\n AND ((ce.link_role='genre' AND r.entity_type='GENRE') OR (ce.link_role IN ('original_story','represents_work') AND r.entity_type='WORK') OR (ce.link_role IN ('cast','director','screenwriter','original_author','author') AND r.entity_type='PERSON'))"
EDGE = 'SELECT ce.content_entity_id, ce.content_id, ce.entity_id,\n COALESCE(e.canonical_entity_id,e.entity_id) AS root_id, r.entity_name, r.entity_type,\n c.content_type, c.title, ce.link_role\n FROM public.content_entity ce JOIN public.entity e ON e.entity_id=ce.entity_id\n JOIN public.entity r ON r.entity_id=COALESCE(e.canonical_entity_id,e.entity_id)\n JOIN public.content c ON c.content_id=ce.content_id\n WHERE ' + ELIGIBLE_FILTER

def rows(conn, sql, params=(), *, label="query"):
    start = perf_counter()
    data = conn.execute(sql, params).fetchall()
    print(f"[SQL] {label}: {perf_counter()-start:.4f}s | rows={len(data):,}", file=sys.stderr, flush=True)
    return data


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

def entity_next_types(conn, root_ids, visited_c):
    sql = f"""
    WITH candidate_roots AS (SELECT unnest(%s::bigint[]) AS root_id),
    candidate_members AS (
        SELECT cr.root_id, e.entity_id FROM candidate_roots cr
        JOIN public.entity e ON e.entity_id=cr.root_id
        UNION ALL
        SELECT cr.root_id, e.entity_id FROM candidate_roots cr
        JOIN public.entity e ON e.canonical_entity_id=cr.root_id
    )
    SELECT cr.root_id, mt.content_type FROM candidate_roots cr
    CROSS JOIN (VALUES ('movie'),('tv'),('book')) mt(content_type)
    WHERE EXISTS (
        SELECT 1 FROM candidate_members cm
        JOIN public.content_entity ce ON ce.entity_id=cm.entity_id
        JOIN public.content c ON c.content_id=ce.content_id
        JOIN public.entity r ON r.entity_id=cm.root_id
        WHERE cm.root_id=cr.root_id AND c.content_type=mt.content_type
        AND NOT (ce.content_id=ANY(%s::bigint[])) AND {ELIGIBLE_FILTER}
    )"""
    result = defaultdict(set)
    for x in rows(conn, sql, (list(root_ids), visited_c), label="entity_next_types"):
        result[x['root_id']].add(x['content_type'])
    return result


def content_next_ids(conn, content_ids, visited_e):
    sql = f"""
    SELECT candidate.content_id FROM unnest(%s::bigint[]) candidate(content_id)
    WHERE EXISTS (
        SELECT 1 FROM public.content_entity ce
        JOIN public.content c ON c.content_id=ce.content_id
        JOIN public.entity e ON e.entity_id=ce.entity_id
        JOIN public.entity r ON r.entity_id=COALESCE(e.canonical_entity_id,e.entity_id)
        WHERE ce.content_id=candidate.content_id
        AND NOT (r.entity_id=ANY(%s::bigint[])) AND {ELIGIBLE_FILTER}
    )"""
    return {x['content_id'] for x in rows(conn, sql, (list(content_ids), visited_e), label="content_next_ids")}


def billing(conn, edges):
    ids=[x['content_entity_id'] for x in edges if x['link_role']=='cast']
    if not ids: return {}
    data=rows(conn, '''SELECT content_entity_id,source_name, MIN((evidence_location #>> '{credit,billing_order}')::integer) AS ord
    FROM public.content_entity_evidence WHERE content_entity_id=ANY(%s::bigint[]) AND evidence_type='metadata'
    AND source_name IN ('kmdb','tmdb') AND (evidence_location #>> '{credit,billing_order}') ~ '^[0-9]{1,6}$'
    GROUP BY 1,2''',(ids,), label='cast_billing_order')
    out=defaultdict(dict)
    for x in data: out[x['content_entity_id']][x['source_name']]=x['ord']
    return out

def genre_stats(conn):
    data=rows(conn, 'WITH edges AS ('+EDGE+" AND ce.link_role='genre') SELECT content_type,root_id,COUNT(DISTINCT content_id) df FROM edges GROUP BY GROUPING SETS ((content_type,root_id),(content_type))", label="genre_stats")
    return {(x['content_type'],x['root_id']):x['df'] for x in data}

def score(role, direction, order=None, idf=0., expandable=False, cross=False):
    base=(BASE if direction=='content_to_entity' else REVERSE)[role]
    bonus=(.18/(1+order/3) if order is not None else 0) if role=='cast' else (.18*idf if role=='genre' and direction=='content_to_entity' else 0)
    return round(min(1.,base+bonus+.04*expandable+.04*cross),6)

def parse(key):
    kind, sep, value=key.partition(':')
    if not sep or kind not in ('content','entity') or not value.isascii() or not value.isdigit() or not 0<int(value)<2**63: raise ValueError('Invalid structured node key')
    return kind,int(value)

# Caps count every retained relation role, not just the primary role.
# A multi-role node consumes one slot in each of its roles; evidence is never removed.
MAX_CAST_CANDIDATES = 5
MAX_CANDIDATES_PER_RELATION = 10


def select_provider_pool(candidates, *, forward, limit):
    ordered = sorted(candidates, key=lambda c: (-c['score']['raw'], c['node']['key']))
    selected = []
    keys = set()
    counts = defaultdict(int)
    covered = set()

    def roles(c):
        return {r['role'] for r in c['relations']}

    def coverage(c):
        # Preserve media coverage for reverse genre lookup without multiplying its cap.
        return {(r, c['node']['content_type'] if not forward and r == 'genre' else None)
                for r in roles(c)}

    def cap(role):
        return MAX_CAST_CANDIDATES if forward and role == 'cast' else MAX_CANDIDATES_PER_RELATION

    def add(c):
        key = c['node']['key']
        rs = roles(c)
        if len(selected) >= limit or key in keys or any(counts[r] >= cap(r) for r in rs):
            return False
        selected.append(c)
        keys.add(key)
        for r in rs:
            counts[r] += 1
        covered.update(coverage(c))
        return True

    # First cover relation types (and reverse genre media), then fill by score.
    for c in ordered:
        if coverage(c) - covered:
            add(c)
    for c in ordered:
        if len(selected) >= limit:
            break
        add(c)
    return sorted(selected, key=lambda c: (-c['score']['raw'], c['node']['key']))


def get_structured_candidates(conn, path, limit=30, stats=None):
    started = perf_counter()
    if not 1<=len(path)<=4 or not 1<=limit<=100: raise ValueError('Invalid path or limit')
    parsed=[parse(k) for k in path]
    roots=canonical(conn,{i for k,i in parsed if k=='entity'})
    path=[f'{k}:{roots[i] if k=="entity" else i}' for k,i in parsed]
    if len(set(path))!=len(path): raise ValueError('Repeated node')
    kind, ident=parse(path[-1]); forward=kind=='content'; direction='content_to_entity' if forward else 'entity_to_content'
    visited_c=[i for k,i in map(parse,path) if k=='content']; visited_e=[i for k,i in map(parse,path) if k=='entity']
    source_type=None
    if visited_c:
        cs=rows(conn,"SELECT content_id,content_type FROM public.content WHERE content_id=ANY(%s::bigint[]) AND merge_status='ACTIVE'",(visited_c,))
        types={x['content_id']:x['content_type'] for x in cs}
        if len(types)!=len(visited_c): raise ValueError('Unknown or inactive content')
        source_type=types[visited_c[-1]]
    if len(path)==4: return []
    if forward:
        edges=rows(conn,EDGE+' AND ce.content_id=%s AND NOT (r.entity_id=ANY(%s::bigint[]))',(ident,visited_e), label="content_to_entity_edges")
    else:
        edges=rows(conn,EDGE+' AND ce.entity_id=ANY(%s::bigint[]) AND NOT (ce.content_id=ANY(%s::bigint[]))',(members(conn,[ident])[ident],visited_c), label="entity_to_content_edges")
    if not edges: return []
    groups=defaultdict(list)
    for x in edges: groups[x['root_id'] if forward else x['content_id']].append(x)
    orders=billing(conn,edges)
    if forward and stats is None and any(x['link_role']=='genre' for x in edges): stats=genre_stats(conn)
    stats=stats or {}
    if forward:
        next_types=entity_next_types(conn,list(groups),visited_c)
    else:
        next_ids=content_next_ids(conn,list(groups),visited_e) if len(path)<3 else set()
    scoring_started=perf_counter()
    result=[]
    for gid, group in groups.items():
        x=group[0]; has_next=bool(next_types[gid]) if forward else gid in next_ids
        expandable=has_next and len(path)<3
        cross=bool(source_type and (any(t!=source_type for t in next_types[gid]) if forward else x['content_type']!=source_type))
        rel=[]
        for role in sorted({y['link_role'] for y in group}):
            rr=[y for y in group if y['link_role']==role]; by_source=defaultdict(list)
            for y in rr:
                for s,o in orders.get(y['content_entity_id'],{}).items(): by_source[s].append(o)
            preferred=['kmdb','tmdb'] if x['content_type']=='movie' else ['tmdb']
            src=next((s for s in preferred if by_source[s]),None); order=min(by_source[src]) if src else None
            n=stats.get((x['content_type'],None),0); df=stats.get((x['content_type'],x['root_id']),0)
            idf=math.log((n+1)/(df+1))/math.log(n+1) if forward and n and role=='genre' else 0.
            rel.append(dict(role=role,direction=direction,edge_refs=[{'table':'public.content_entity','id':y['content_entity_id'],'original_entity_id':y['entity_id']} for y in sorted(rr,key=lambda y:y['content_entity_id'])],canonical_entity_id=x['root_id'],fact_status='verified',evidence_status='checked',relation_basis='source_fact',next_hop_eligible=True,billing_source=src,billing_order=order,idf=idf,score=score(role,direction,order,idf,expandable,cross)))
        rel.sort(key=lambda r:(-r['score'],r['role']))
        node=dict(key=f'{"entity" if forward else "content"}:{gid}',kind='entity' if forward else 'content',id=gid,label=x['entity_name'] if forward else x['title'])
        node['entity_type' if forward else 'content_type']=x['entity_type'] if forward else x['content_type']
        result.append(dict(node=node,from_key=path[-1],depth=len(path),provider='structured',score=dict(raw=rel[0]['score'],calibrated=None,version='structured-v3',features=dict(primary_role=rel[0]['role'],cross_media=cross, expansion_scope='structured_only')),relations=rel,is_expandable=expandable,terminal_reason=None if expandable else ('hop_limit' if len(path)==3 else 'no_structured_neighbor')))
    selected = select_provider_pool(result, forward=forward, limit=limit)
    role_counts = defaultdict(int)
    for c in selected:
        for role in {r['role'] for r in c['relations']}:
            role_counts[role] += 1
    print(f"[POOL] role_counts={dict(sorted(role_counts.items()))}", file=sys.stderr, flush=True)
    print(f"[PYTHON] scoring_and_selection: {perf_counter()-scoring_started:.4f}s | eligible_candidates={len(result):,}", file=sys.stderr, flush=True)
    print(f"[PROVIDER] structured: {perf_counter()-started:.4f}s | edges={len(edges):,} | groups={len(groups):,} | selected={len(selected):,}", file=sys.stderr, flush=True)
    return sorted(selected,key=lambda c:(-c['score']['raw'],c['node']['key']))
