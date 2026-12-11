"""Read-only reranking of validated, deduplicated candidates from one provider."""
from copy import deepcopy
from math import isfinite
from service.personalization.config import PERSONALIZATION_ALPHA, STRUCTURED_POOL_LIMIT


def bounded(value, low=-1., high=1.):
    if isinstance(value, bool) or not isfinite(float(value)):
        raise ValueError('Invalid score')
    value = float(value)
    if not low <= value <= high:
        raise ValueError('Score outside allowed range')
    return value


def preference_index(profile):
    # Explicit stored > current behavior-derived > stored implicit.
    result = {}
    for typ, sources in profile.get('initial_preferences', {}).items():
        for item in sources.get('implicit', []):
            result[(typ,item['preference_value'],item.get('target_content_type'))] = bounded(item['effective_weight'])
    for item in profile.get('feature_signals', []):
        result[(item['preference_type'],item['preference_value'],item.get('target_content_type'))] = bounded(item['score'])
    for typ, sources in profile.get('initial_preferences', {}).items():
        for item in sources.get('explicit', []):
            result[(typ,item['preference_value'],item.get('target_content_type'))] = bounded(item['effective_weight'])
    return result


def rerank_candidates(candidates, profile, features_by_key, *, alpha=PERSONALIZATION_ALPHA, pool_limit=STRUCTURED_POOL_LIMIT):
    """features_by_key maps node key to iterable of (type,value,content scope).
    Input score.base is mandatory (0..1). Call separately for each provider.
    Context providers may pass their own positive pool_limit.
    Direct target feedback takes precedence over generalized features.
    """
    alpha = bounded(alpha,0,1)
    if type(pool_limit) is not int or pool_limit < 1:
        raise ValueError('Invalid pool limit')
    if len(candidates)>pool_limit:
        raise ValueError('Provider pool exceeds configured limit')
    index = preference_index(profile)
    direct = {}
    for kind in ('entity','content'):
        for item in profile.get('behavioral_preferences',{}).get(kind+'_interests',[]):
            direct[f'{kind}:{item[kind+"_id"]}'] = bounded(item['signal_score'])
    # Explicit favorite identity is independent of generalized feature matches.
    for (typ,value,scope),weight in index.items():
        if typ=='keyword' and scope is None and value.startswith('survey-target:') and weight>0:
            direct.setdefault(value[len('survey-target:'):],weight)
    output=[]; seen=set()
    for original in candidates:
        c=deepcopy(original); key=c['node']['key']
        if key in seen: raise ValueError('Duplicate candidate key')
        seen.add(key)
        base=bounded(c['score']['base'],0,1)
        groups={}
        for typ,value,scope in set(features_by_key.get(key,())):
            match=(typ,value,scope)
            if match not in index: match=(typ,value,None)
            if match in index: groups.setdefault(typ,[]).append(index[match])
        means={k:sum(v)/len(v) for k,v in groups.items()}
        p=direct.get(key, sum(means.values())/len(means) if means else 0.)
        # Keep the unbounded additive score for ordering; final is a bounded display value.
        ranking = base + alpha * p
        c['score'].update(personalization=p, ranking=ranking, final=max(0.,min(1.,ranking)), personalization_alpha=alpha, personalization_version='personalization-v2', personalization_features=means,direct_interest=direct.get(key))
        output.append(c)
    return sorted(output,key=lambda c:(-c['score']['ranking'],-c['score']['base'],c['node']['key']))


def load_candidate_features(candidates, *, database_url=None, profile=None):
    """One batched feature lookup. Concept/topic nodes use supplied labels;
    integrated engine must supply validated canonical keys and relation groups."""
    from service.personalization.features.preference_feature_mapping import load_feature_data, ROLE_TO_STYLE
    from service.personalization.db import canonical_map, database_url as resolve_url
    import psycopg
    from psycopg.rows import dict_row
    ids=[c['node']['id'] for c in candidates if c['node']['kind']=='entity']
    if ids:
        with psycopg.connect(resolve_url(database_url),row_factory=dict_row) as conn:
            conn.execute('SET TRANSACTION READ ONLY')
            mapping=canonical_map(conn,ids)
        if any(k!=v for k,v in mapping.items()): raise ValueError('Candidate entity IDs must be canonical')
    data=load_feature_data([c['node']['id'] for c in candidates if c['node']['kind']=='content'],ids,[],database_url=database_url)
    # Match canonical people and temporal context on content candidates only.
    content_ids=[c['node']['id'] for c in candidates if c['node']['kind']=='content']
    extra={}
    index = preference_index(profile) if profile is not None else {}
    need_person = profile is None or any(t=='keyword' and v.startswith('survey-person-feature:') and w>0 for (t,v,_),w in index.items())
    need_era = profile is None or any(t=='keyword' and v.startswith('survey-era-feature:') and w>0 for (t,v,_),w in index.items())
    if content_ids and (need_person or need_era):
        with psycopg.connect(resolve_url(database_url),row_factory=dict_row) as conn:
            conn.execute('SET TRANSACTION READ ONLY')
            if need_person:
                for row in conn.execute("""SELECT DISTINCT ce.content_id,COALESCE(e.canonical_entity_id,e.entity_id) AS person_id
                    FROM service_api_v1.structured_edge_detail ce JOIN service_api_v1.structured_entity e ON e.entity_id=ce.entity_id
                    WHERE ce.content_id=ANY(%s) AND e.entity_type='PERSON' AND ce.link_role IN ('cast','director','screenwriter','author','original_author')""",(content_ids,)):
                    extra.setdefault(f"content:{row['content_id']}",set()).add(('keyword',f"survey-person-feature:{row['person_id']}",None))
            if need_era:
                for row in conn.execute("""SELECT source_key,target_key FROM service_api_v1.temporal_candidate_edge
                    WHERE source_key=ANY(%s::text[])""",([f'content:{i}' for i in content_ids],)):
                    extra.setdefault(row['source_key'],set()).add(('keyword','survey-era-feature:'+row['target_key'],None))
    result={}
    for c in candidates:
        n=c['node']; kind=n['kind']; i=n['id']; f=set(extra.get(n['key'],()))
        if kind=='content':
            ct=data['contents'].get(i)
            if ct is None: raise ValueError('Inactive or unknown content')
            f.add(('content_type',ct,None))
            for typ,field in [('genre','genres'),('topic','topics'),('keyword','keywords')]:
                f.update((typ,v,ct) for v in data[field].get(i,()))
        elif kind=='entity':
            typ=data['entities'][i]; f.add(('entity_type',typ,None))
            if typ=='PERSON': f.add(('keyword',f'survey-person-feature:{i}',None))
            if typ=='GENRE':
                ct=c.get('source_content_type')
                if ct in ('movie','tv'): f.add(('genre',n['label'],ct))
        elif kind in ('concept','topic'):
            f.add(('topic',n['label'],c.get('source_content_type')))
            if kind=='concept': f.add(('keyword',n['label'],c.get('source_content_type')))
        elif kind=='era':
            pass
        else: raise ValueError('Unsupported node kind')
        if kind=='era':
            result[n['key']]=set()
            continue
        for r in c['relations']:
            role = r.get('role','').lower()
            style = ROLE_TO_STYLE.get(role) or {
                'concept': 'theme',
                'related_concept': 'theme',
                'related_co_topic': 'theme',
                'topic': 'theme',
                'related_topic': 'theme',
            }.get(role)
            if style: f.add(('exploration_style',style,None))
        result[n['key']]=f
    return result
