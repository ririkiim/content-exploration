"""Read-only structured provider v6.
Pass genre_stats(conn) as stats to reuse a snapshot in the service.
Expandability is structured-only; final decisions belong to the integrated engine.
Scores are provider-local. Mixed-path adjacency validation belongs to the caller.
"""
from service.common.work_identity import normalize_work_keys, virtual_candidates, resolve_work_books
import math
import sys
from time import perf_counter
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar

ROLES = {'movie': ('cast','director','screenwriter','original_author','original_story','genre'), 'tv': ('cast','director','screenwriter','original_author','genre'), 'book': ('author','represents_work')}
BASE = {'cast': .62,'director': .78,'screenwriter': .70,'original_author': .86,'original_story': .92,'genre': .38,'author': .86,'represents_work': .92}
REVERSE = dict(BASE, cast=.65, director=.78, genre=.40)
ELIGIBLE_FILTER = "ce.fact_status='verified' AND ce.evidence_status='checked'\n AND ce.next_hop_eligible AND ce.relation_basis='source_fact' AND c.merge_status='ACTIVE'\n AND ((c.content_type='movie' AND ce.link_role IN ('cast','director','screenwriter','original_author','original_story','genre'))\n OR (c.content_type='tv' AND ce.link_role IN ('cast','director','screenwriter','original_author','genre'))\n OR (c.content_type='book' AND ce.link_role IN ('author','represents_work')))\n AND ((ce.link_role='genre' AND r.entity_type='GENRE') OR (ce.link_role IN ('original_story','represents_work') AND r.entity_type='WORK') OR (ce.link_role IN ('cast','director','screenwriter','original_author','author') AND r.entity_type='PERSON'))"
EDGE = """
SELECT ce.content_entity_id, ce.content_id, ce.entity_id,
       ce.root_id, ce.entity_name, ce.entity_type,
       ce.content_type, ce.title, ce.link_role
FROM service_api_v1.structured_edge_detail ce
CROSS JOIN LATERAL (
    SELECT ce.root_id AS entity_id
) r
WHERE TRUE
"""

def rows(conn, sql, params=(), *, label="query"):
    start = perf_counter()
    data = conn.execute(sql, params).fetchall()
    print(f"[SQL] {label}: {perf_counter()-start:.4f}s | rows={len(data):,}", file=sys.stderr, flush=True)
    return data


_identity_cache = ContextVar("structured_identity_cache", default=None)

@contextmanager
def identity_snapshot(conn):
    """Reuse identity reads only inside the caller's read-only snapshot."""
    token = _identity_cache.set((conn, {}, {}))
    try:
        yield
    finally:
        _identity_cache.reset(token)


def _identity_maps(conn):
    scope = _identity_cache.get()
    return (scope[1], scope[2]) if scope is not None and scope[0] is conn else ({}, {})


def canonical(conn, ids):
    ids = set(ids)
    if not ids: return {}
    cache, _ = _identity_maps(conn)
    missing = ids - cache.keys()
    if not missing:
        return {i: cache[i] for i in ids}
    data=rows(conn, '''SELECT e.entity_id, COALESCE(e.canonical_entity_id,e.entity_id) root_id,
    r.entity_id AS found, r.canonical_entity_id AS parent, e.entity_type, r.entity_type AS root_type
    FROM service_api_v1.structured_entity e LEFT JOIN service_api_v1.structured_entity r ON r.entity_id=COALESCE(e.canonical_entity_id,e.entity_id)
    WHERE e.entity_id=ANY(%s::bigint[])''',(sorted(missing),))
    if len(data)!=len(missing) or any(x['found'] is None or x['parent'] is not None or x['entity_type']!=x['root_type'] for x in data):
        raise ValueError('Unknown or invalid canonical entity')
    cache.update({x['entity_id']:x['root_id'] for x in data})
    return {i: cache[i] for i in ids}

def members(conn, roots):
    roots = set(roots)
    _, cache = _identity_maps(conn)
    missing = sorted(roots - cache.keys())
    if missing:
        out = defaultdict(list)
        for x in rows(conn, '''SELECT entity_id, entity_id root_id FROM service_api_v1.structured_entity WHERE entity_id=ANY(%s::bigint[])
        UNION ALL SELECT entity_id,canonical_entity_id FROM service_api_v1.structured_entity WHERE canonical_entity_id=ANY(%s::bigint[])''', (missing, missing)):
            out[x['root_id']].append(x['entity_id'])
        cache.update({i: tuple(out[i]) for i in missing})
    return defaultdict(list, {i: list(cache[i]) for i in roots if cache[i]})


def entity_next_types(conn, root_ids, visited_c):
    pairs = [
        (root, eid)
        for root, ids in members(conn, root_ids).items()
        for eid in ids
    ]
    result = defaultdict(set)
    if not pairs:
        return result

    data = rows(conn, """
        WITH members AS (
            SELECT * FROM unnest(
                %s::bigint[], %s::bigint[]
            ) AS x(root_id, entity_id)
        )
        SELECT DISTINCT m.root_id, t.content_type
        FROM members m
        CROSS JOIN (VALUES ('movie'),('tv'),('book'))
            t(content_type)
        CROSS JOIN LATERAL (
            SELECT 1
            FROM service_api_v1.structured_edge_detail ce
            WHERE ce.entity_id=m.entity_id
              AND ce.content_type=t.content_type
              AND NOT (ce.content_id=ANY(%s::bigint[]))
            LIMIT 1
        ) hit
    """, (
        [x[0] for x in pairs],
        [x[1] for x in pairs],
        list(visited_c)
    ), label="entity_next_types")

    for row in data:
        result[row["root_id"]].add(row["content_type"])
    return result


def content_next_ids(conn, content_ids, visited_e, visited_c=()):
    if not content_ids:
        return set()
    edges = rows(conn, EDGE + " AND ce.content_id=ANY(%s::bigint[])", (list(content_ids),), label="content_next_edges")
    work_edges = [e for e in edges if e['link_role'] in ('original_story','represents_work')]
    books = resolve_work_books(conn, EDGE, {e['root_id'] for e in work_edges})
    reverse_roots = {e['root_id'] for e in work_edges if e['link_role']=='represents_work' and e['root_id'] in books}
    reverse = rows(conn, EDGE + " AND ce.link_role='original_story' AND r.entity_id=ANY(%s::bigint[]) AND NOT (ce.content_id=ANY(%s::bigint[]))", (sorted(reverse_roots),list(visited_c)), label="adaptation_next") if reverse_roots else []
    reverse_available = {e['root_id'] for e in reverse}
    result = set()
    for e in edges:
        root, cid, role = e['root_id'],e['content_id'],e['link_role']
        if role=='represents_work':
            available = root in reverse_available
        elif role=='original_story' and root in books:
            available = books[root][0]['content_id'] not in visited_c
        else:
            available = root not in visited_e
        if available:
            result.add(cid)
    return result


def billing(conn, edges):
    ids = [e["content_entity_id"] for e in edges
           if e["link_role"] == "cast"]
    out = defaultdict(dict)
    if ids:
        for r in rows(conn, """
            SELECT content_entity_id, source_name, min(ord) AS ord
            FROM service_api_v1.structured_billing
            WHERE content_entity_id=ANY(%s::bigint[])
            GROUP BY 1,2
        """, (ids,), label="billing"):
            out[r["content_entity_id"]][r["source_name"]] = r["ord"]
    return out

def genre_stats(conn):
    data = rows(
        conn,
        """
        SELECT content_type, root_id, df
        FROM service_api_v1.structured_genre_stats
        """,
        label="genre_stats",
    )
    return {
        (x["content_type"], x["root_id"]): x["df"]
        for x in data
    }

ORIGINAL_AUTHOR_PENALTY = .20

def original_author_support(conn, edges):
    ids = sorted({e["content_entity_id"] for e in edges
                  if e["link_role"] == "original_author"})
    if not ids:
        return set()
    return {r["content_entity_id"] for r in rows(conn, """
        SELECT DISTINCT content_entity_id
        FROM service_api_v1.structured_author_support
        WHERE content_entity_id=ANY(%s::bigint[])
    """, (ids,), label="original_author_support")}

def score(role, direction, order=None, idf=0., expandable=False, cross=False, *, conditional_original_author=False):
    base=(BASE if direction=='content_to_entity' else REVERSE)[role]
    if role=='original_author' and conditional_original_author:
        base -= ORIGINAL_AUTHOR_PENALTY
    bonus=(.18/(1+order/3) if order is not None else 0) if role=='cast' else (.18*idf if role=='genre' and direction=='content_to_entity' else 0)
    return round(min(1.,base+bonus+.04*expandable+.04*cross),6)

def parse(key):
    kind, sep, value=key.partition(':')
    if not sep or kind not in ('content','entity') or not value.isascii() or not value.isdigit() or not 0<int(value)<2**63: raise ValueError('Invalid structured node key')
    return kind,int(value)

# Caps count every retained relation role, not just the primary role.
# A multi-role node consumes one slot in each of its roles; evidence is never removed.
DEFAULT_POOL_LIMIT = 6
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


def parse_path_key(key):
    # Keep parse() strict for existing structured-only callers.
    if not isinstance(key, str):
        raise ValueError('Invalid path key')
    kind, sep, value = key.partition(':')
    if kind in ('content', 'entity'):
        return parse(key)
    if sep and kind in ('concept', 'topic', 'era') and value and not any(ch.isspace() for ch in value):
        return kind, value
    raise ValueError('Invalid path key')


ROLE_LABELS = {
    'cast': ('출연 배우', '출연 작품'),
    'director': ('감독', '연출 작품'),
    'screenwriter': ('각본가', '각본 작품'),
    'original_author': ('원작자', '원작 기반 작품'),
    'original_story': ('원작', '원작 기반 작품'),
    'genre': ('장르', '해당 장르 작품'),
    'author': ('저자', '저술 작품'),
    'represents_work': ('해당 작품', '해당 도서'),
    'original_work': ('원작', '각색 작품'),
}


def get_structured_candidates(conn, path, limit=DEFAULT_POOL_LIMIT, stats=None, *, visited_node_keys=()):
    started = perf_counter()
    if not path or not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError('Invalid path or limit')
    module = sys.modules[__name__]
    path_len = len(path)
    phase = perf_counter()
    normalized = normalize_work_keys(conn, module, list(path) + list(visited_node_keys))
    print(f"[PHASE] structured_normalize: {perf_counter()-phase:.4f}s", file=sys.stderr, flush=True)
    path = normalized[:path_len]
    extra = [parse_path_key(k) for k in normalized[path_len:]]
    parsed = [parse_path_key(k) for k in path]
    if len(set(path)) != len(path):
        raise ValueError('Repeated node')
    kind, ident = parsed[-1]
    forward = kind == 'content'
    direction = 'content_to_entity' if forward else 'entity_to_content'
    path_c = [i for k, i in parsed if k == 'content']
    visited_c = sorted({i for k, i in parsed + extra if k == 'content'})
    visited_e = sorted({i for k, i in parsed + extra if k == 'entity'})
    source_type=None
    if visited_c:
        cs=rows(conn,"SELECT content_id,content_type FROM service_api_v1.content_search WHERE content_id=ANY(%s::bigint[]) AND merge_status='ACTIVE'",(visited_c,))
        types={x['content_id']:x['content_type'] for x in cs}
        if len(types)!=len(visited_c): raise ValueError('Unknown or inactive content')
        source_type=types[path_c[-1]] if path_c else None
    if kind not in ('content', 'entity'): return []
    if not forward:
        kind_rows=rows(conn, 'SELECT entity_type FROM service_api_v1.structured_entity WHERE entity_id=%s', (ident,))
        if kind_rows[0]['entity_type']=='WORK': return []
    if forward:
        edges=rows(conn,EDGE+" AND ce.content_id=%s AND (ce.link_role='represents_work' OR NOT (r.entity_id=ANY(%s::bigint[])))",(ident,visited_e), label="content_to_entity_edges")
    else:
        edges=rows(conn,EDGE+' AND ce.entity_id=ANY(%s::bigint[]) AND NOT (ce.content_id=ANY(%s::bigint[]))',(members(conn,[ident])[ident],visited_c), label="entity_to_content_edges")
    virtual = {}
    if forward:
        phase = perf_counter()
        virtual, hidden = virtual_candidates(conn, module, ident, source_type, edges, visited_c)
        print(f"[PHASE] virtual_candidates: {perf_counter()-phase:.4f}s", file=sys.stderr, flush=True)
        edges = [e for e in edges if e['link_role']!='represents_work' and e['root_id'] not in hidden]
    if not edges and not virtual: return []
    groups=defaultdict(list)
    for x in edges: groups[x['root_id'] if forward else x['content_id']].append(x)
    orders=billing(conn,edges)
    supported_authors=original_author_support(conn,edges)
    if forward and stats is None and any(x['link_role']=='genre' for x in edges): stats=genre_stats(conn)
    stats=stats or {}
    if forward:
        next_types=entity_next_types(conn,[g for g in groups if groups[g][0]['entity_type']!='WORK'],visited_c)
    else:
        next_ids=content_next_ids(conn,list(groups),sorted(set(visited_e)|{ident}),visited_c)
    scoring_started=perf_counter()
    result=[]
    for gid, group in groups.items():
        x=group[0]; has_next=bool(next_types[gid]) if forward else gid in next_ids
        expandable=has_next and x['entity_type']!='WORK' if forward else has_next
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
            conditional = role=='original_author' and not any(y['content_entity_id'] in supported_authors for y in rr)
            rel.append(dict(role=role,role_label=ROLE_LABELS[role][0 if forward else 1],direction=direction,edge_refs=[{'table':'public.content_entity','id':y['content_entity_id'],'original_entity_id':y['entity_id']} for y in sorted(rr,key=lambda y:y['content_entity_id'])],canonical_entity_id=x['root_id'],fact_status='verified',evidence_status='checked',relation_basis='source_fact',next_hop_eligible=True,billing_source=src,billing_order=order,idf=idf,score=score(role,direction,order,idf,expandable,cross,conditional_original_author=conditional)))
            if role=='original_author':
                rel[-1]['original_author_support'] = 'credit_only' if conditional else 'source_work'
                if conditional:
                    rel[-1]['role_label'] = '원작자 후보' if forward else '스토리 크레딧 작품'
                if conditional:
                    rel[-1]['role_label'] = '원작자 후보' if forward else '원작 기반 후보 작품'
        rel.sort(key=lambda r:(-r['score'],r['role']))
        node=dict(key=f'{"entity" if forward else "content"}:{gid}',kind='entity' if forward else 'content',id=gid,label=x['entity_name'] if forward else x['title'])
        node['entity_type' if forward else 'content_type']=x['entity_type'] if forward else x['content_type']
        result.append(dict(node=node,from_key=path[-1],depth=len(path),provider='structured',score=dict(raw=rel[0]['score'],calibrated=None,version='structured-v6',features=dict(primary_role=rel[0]['role'],cross_media=cross, expansion_scope='structured_only')),relations=rel,is_expandable=expandable,terminal_reason=None if expandable else ('unlinked_work' if forward and x['entity_type']=='WORK' else 'no_structured_neighbor')))
    # Virtual content-to-content relations retain both physical edge types.
    if virtual:
        next_ids = content_next_ids(conn, list(virtual), visited_e, visited_c)
        for gid, items in virtual.items():
            target = items[0][2]
            # A represents_work edge alone is not an expandable neighbor.
            expandable = gid in next_ids
            physical = {e['content_entity_id']:e for original, books, _ in items for e in [original]+books}
            work_ids = sorted({original['root_id'] for original, _, _ in items})
            raw = score('original_story','content_to_entity',expandable=expandable,cross=True)
            relation = dict(role='original_work',role_label='원작' if source_type=='movie' else '각색 작품',direction='movie_to_book' if source_type=='movie' else 'book_to_movie',edge_refs=[{'table':'public.content_entity','id':i,'original_entity_id':physical[i]['entity_id']} for i in sorted(physical)],work_ids=work_ids,fact_status='verified',evidence_status='checked',relation_basis='source_fact',next_hop_eligible=True,score=raw)
            result.append(dict(node=dict(key=f'content:{gid}',kind='content',id=gid,label=target['title'],content_type=target['content_type']),from_key=path[-1],depth=len(path),provider='structured',score=dict(raw=raw,calibrated=None,version='structured-v6',features=dict(primary_role='original_work',cross_media=True,expansion_scope='structured_only')),relations=[relation],is_expandable=expandable,terminal_reason=None if expandable else 'no_structured_neighbor'))
    selected = select_provider_pool(result, forward=forward, limit=limit)
    role_counts = defaultdict(int)
    for c in selected:
        for role in {r['role'] for r in c['relations']}:
            role_counts[role] += 1
    print(f"[POOL] role_counts={dict(sorted(role_counts.items()))}", file=sys.stderr, flush=True)
    print(f"[PYTHON] scoring_and_selection: {perf_counter()-scoring_started:.4f}s | eligible_candidates={len(result):,}", file=sys.stderr, flush=True)
    print(f"[PROVIDER] structured: {perf_counter()-started:.4f}s | edges={len(edges):,} | groups={len(groups):,} | selected={len(selected):,}", file=sys.stderr, flush=True)
    return sorted(selected,key=lambda c:(-c['score']['raw'],c['node']['key']))
