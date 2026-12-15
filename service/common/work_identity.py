# Read-only resolution of book editions to one WORK identity; ambiguous mappings fail closed.

from collections import defaultdict


def resolve_work_books(conn, edge_sql, work_ids):
    if not work_ids:
        return {}
    rows = conn.execute(edge_sql + " AND ce.link_role='represents_work' AND r.entity_id=ANY(%s::bigint[])", (sorted(set(work_ids)),)).fetchall()
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        groups[row['root_id']][row['content_id']].append(row)
    result = {}
    for work, books in groups.items():
        if len(books) != 1:
            raise ValueError(f'Ambiguous WORK mapping: {work}')
        result[work] = next(iter(books.values()))
    return result


def normalize_work_keys(conn, structured, keys):
    parsed = [structured.parse_path_key(k) for k in keys]
    roots = structured.canonical(conn, {i for k,i in parsed if k=='entity'})
    parsed = [(k,roots[i] if k=='entity' else i) for k,i in parsed]
    books = resolve_work_books(conn, structured.EDGE, {i for k,i in parsed if k=='entity'})
    return [f'content:{books[i][0]["content_id"]}' if k=='entity' and i in books else f'{k}:{i}' for k,i in parsed]


def virtual_candidates(conn, structured, content_id, content_type, edges, visited_c):
    """Return virtual candidates and WORK roots hidden by a valid mapping.

    A mapped WORK remains hidden even when its book has already been visited.
    Reverse lookup validates uniqueness using all eligible book mappings.
    """
    originals = [e for e in edges if e['link_role']=='original_story']
    mappings = [e for e in edges if e['link_role']=='represents_work']
    roots = {e['root_id'] for e in originals+mappings}
    books = resolve_work_books(conn, structured.EDGE, roots)
    hidden = set(books)
    if content_type=='book' and mappings:
        valid = {r for r in roots if r in books and books[r][0]['content_id']==content_id}
        originals = conn.execute(structured.EDGE + " AND ce.link_role='original_story' AND r.entity_id=ANY(%s::bigint[])", (sorted(valid),)).fetchall() if valid else []
    groups = defaultdict(list)
    for original in originals:
        root = original['root_id']
        if root not in books:
            continue
        book = books[root][0]
        target = book if content_type=='movie' else original
        if target['content_id'] in visited_c:
            continue
        groups[target['content_id']].append((original, books[root], target))
    return groups, hidden

def virtual_pairs(conn, structured, pairs):
    """Resolve exact movie/book pairs, preserving physical evidence rows."""
    if not pairs:
        return {}
    ids = sorted({i for pair in pairs for i in pair})
    edges = conn.execute(structured.EDGE + " AND ce.content_id=ANY(%s::bigint[]) AND ce.link_role IN ('original_story','represents_work')", (ids,)).fetchall()
    originals = [e for e in edges if e['link_role']=='original_story']
    books = resolve_work_books(conn, structured.EDGE, {e['root_id'] for e in originals})
    wanted = {frozenset(p) for p in pairs}
    out = defaultdict(list)
    for e in originals:
        mapped = books.get(e['root_id'], [])
        if mapped:
            key = frozenset((e['content_id'], mapped[0]['content_id']))
            if key in wanted:
                out[key].append((e, mapped))
    return out
