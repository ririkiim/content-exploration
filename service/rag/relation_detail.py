# Read exact details and evidence of selected links (no generation).

from service.rag.short_description import describe_short, describe_virtual
from service.rag.path_retrieval import retrieve_selected_paths
from service.rag.retrieval import structured
from service.rag.rule_based import describe_fact


def retrieve_relation_detail(conn, from_key, to_key, edge_refs):
    result = retrieve_selected_paths(conn, {
        'root_key': from_key,
        'paths': [{'path_id': 'detail', 'nodes': [from_key, to_key],
                   'hops': [{'edge_refs': edge_refs}]}],
    })
    path = result['paths'][0]
    left, right = path['nodes']
    relation = result['relations'][path['relation_refs'][0]]
    nodes = result['nodes']
    forward = left.startswith('content:')
    content, entity = (left, right) if forward else (right, left)
    groups = []
    for group in relation['relations']:
        role = group['role']
        contextual = {
            'assigned_keyword': ('키워드', '작품에 부여된 키워드 연결입니다.'),
            'extracted_topic': ('주제', '작품에서 추출된 주제 연결입니다.'),
            'semantic_association': ('의미적 연관성', '의미적으로 연관된 개념 또는 주제입니다.'),
            'topic_similarity_candidate': ('유사 토픽', '의미적 유사성에 기반한 탐색 후보입니다.'),
            'approved_temporal_background': ('시대적 배경', '등록된 시대적 배경 연결입니다.'),
        }
        if role in contextual:
            label, description = contextual[role]
            groups.append({**group, 'role_label': label,
                           'explanation': description,
                           'short_description': description,
                           'edge_refs': [e['edge_ref'] for e in group['edges']]})
            continue

        if role == 'original_work':
            description = describe_virtual(nodes[left],nodes[right],group['edges'])
            groups.append({**group,'role_label':'원작' if relation['direction']=='movie_to_book' else '각색 작품','explanation':description,'short_description':description,'edge_refs':[{'table':'public.content_entity','id':e['content_entity_id']} for e in group['edges']]})
            continue
        types = {e.get('original_type') for e in group['edges']}
        original_type = next(iter(types)) if len(types) == 1 else None
        fact = {'content': content, 'entity': entity, 'role': role,
                'original_type': original_type}
        if role == 'original_author' and not any(e.get('original_author_support') == 'source_work' for e in group['edges']):
            description = '스토리 크레딧에 기반한 원작자 후보입니다. 원작 작품은 확인되지 않았습니다.'
            groups.append({**group, 'original_author_support': 'credit_only', 'role_label': '원작자 후보' if forward else '스토리 크레딧 작품', 'explanation': description, 'short_description': description, 'edge_refs': [{'table': 'public.content_entity', 'id': e['content_entity_id']} for e in group['edges']]})
            continue
        groups.append({**group, 'role_label': structured.ROLE_LABELS[role][0 if forward else 1],
                       'explanation': describe_fact(fact, nodes),
                       'short_description': describe_short(role, nodes[content], nodes[entity], forward=forward, original_type=original_type),
                       'edge_refs': [{'table': 'public.content_entity', 'id': e['content_entity_id']} for e in group['edges']]})
    # Overviews are not needed for a link detail response.
    return {'version': 'relation-detail-v1', 'provider_scope': result['provider_scope'],
            'generation_source': 'rule_based', 'from_key': left, 'to_key': right,
            'direction': relation['direction'],
            'nodes': {k: {a:b for a,b in v.items() if a != 'overview'} for k,v in nodes.items()},
            'relations': groups, 'metrics': result['metrics']}
