"""Directional, grounded hover text; no network or database access."""
from service.rag.rule_based import clean_label, format_content

ORIGINAL_TYPES = {'소설','웹툰','만화','영화','드라마','희곡','동화','수필'}

def describe_short(role, content, entity, *, forward, original_type=None):
    c = format_content(content)
    e = clean_label(entity['label'])
    media = {'movie':'영화','tv':'드라마','book':'도서'}[content['content_type']]
    work_type = original_type if original_type in ORIGINAL_TYPES else '작품'
    if forward:
        return {
            'cast': f'{c}에 출연한 배우입니다.',
            'director': f'{c}의 감독입니다.',
            'screenwriter': f'{c}의 각본가입니다.',
            'original_author': f'{c}의 원작자입니다.',
            'author': f'{c}의 저자입니다.',
            'original_story': f'{c}의 원작 {work_type}입니다.',
            'represents_work': f'{c}에 대응하는 작품입니다.',
            'genre': f'{c}에 해당하는 장르입니다.',
        }[role]
    return {
        'cast': f'{e}의 출연 {media}입니다.',
        'director': f'{e}의 연출 {media}입니다.',
        'screenwriter': f'{e}의 각본 {media}입니다.',
        'original_author': f'{e}의 원작을 기반으로 한 {media}입니다.',
        'author': f'{e}의 저술 도서입니다.',
        'original_story': f'원작 《{e}》에 기반한 {media}입니다.',
        'represents_work': f'작품 《{e}》에 해당하는 도서입니다.',
        'genre': f'{e} 장르에 해당하는 {media}입니다.',
    }[role]


def describe_virtual(left, right, edges):
    types = {e.get('original_type') for e in edges if e['role']=='original_story'}
    kind = next(iter(types)) if len(types)==1 else None
    kind = kind if kind in ORIGINAL_TYPES else '작품'
    if left['content_type']=='movie':
        return f'{format_content(left)}의 원작 {kind}입니다.'
    prefix = '소설' if kind=='소설' else '도서'
    return f"{prefix} 《{clean_label(left['label'])}》를 원작으로 한 영화입니다."


def attach_short_descriptions(conn, candidates):
    """Batch current-node metadata and original-work type evidence only."""
    from service.rag import retrieval
    if not candidates:
        return candidates
    keys = {c['from_key'] for c in candidates}
    if len(keys) != 1:
        raise ValueError('Expected one current node')
    current = next(iter(keys))
    nodes = retrieval.load_nodes(conn, [current])
    pairs = [(current,c['node']['key']) for c in candidates
             if any(r['role']=='original_story' for r in c['relations'])]
    edges = retrieval.load_edges(conn, pairs) if pairs else {}
    # Validate selected bridge IDs and fetch original types in one batch;
    # no evidence text or path-context construction on hover.
    from service.common.work_identity import virtual_pairs
    virtual = [(c, r) for c in candidates for r in c['relations'] if r['role']=='original_work']
    virtual_details = {}
    if virtual:
        pairs = [(retrieval.structured.parse(current)[1], c['node']['id']) for c,r in virtual]
        bridges = virtual_pairs(conn, retrieval.structured, pairs)
        physical_pairs = set()
        for items in bridges.values():
            for original, books in items:
                physical_pairs.add((f"content:{original['content_id']}", f"entity:{original['root_id']}"))
        loaded = retrieval.load_edges(conn, sorted(physical_pairs))
        for (c,r), pair in zip(virtual,pairs):
            ids = {x['id'] for x in r['edge_refs']}
            complete = set()
            originals = []
            for original, books in bridges.get(frozenset(pair), []):
                oid = original['content_entity_id']
                bids = {b['content_entity_id'] for b in books} & ids
                if oid in ids and bids:
                    complete.update({oid}|bids)
                    originals.extend(e for e in loaded[(original['content_id'],original['root_id'])] if e['content_entity_id']==oid)
            if not ids or complete != ids or not originals:
                raise ValueError('Original-work bridge changed during exploration')
            virtual_details[c['node']['key']] = originals
    for candidate in candidates:
        target = candidate['node']
        forward = current.startswith('content:')
        content, entity = (nodes[current],target) if forward else (target,nodes[current])
        for relation in candidate['relations']:
            if relation['role']=='original_work':
                relation['short_description'] = describe_virtual(nodes[current],target,virtual_details[target['key']])
                continue
            if relation['role']=='original_author' and relation.get('original_author_support')=='credit_only':
                relation['short_description'] = '스토리 크레딧에 기반한 원작자 후보입니다. 원작 작품은 확인되지 않았습니다.'
                continue
            original_type = None
            if relation['role']=='original_story':
                ids = {r['id'] for r in relation['edge_refs']}
                matched = [e for e in edges[retrieval.pair_identity(current,target['key'])] if e['content_entity_id'] in ids and e['role']=='original_story']
                if {e['content_entity_id'] for e in matched} != ids:
                    raise ValueError('Original relation changed during exploration')
                types = {e.get('original_type') for e in matched}
                if len(types)==1:
                    original_type = next(iter(types))
            relation['short_description'] = describe_short(relation['role'],content,entity,forward=forward,original_type=original_type)
    return candidates
