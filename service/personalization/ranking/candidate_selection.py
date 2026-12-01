"""Diversity-first selection over a validated unique pool; no DB access."""
from collections import Counter
from copy import deepcopy
from math import floor
from service.personalization.config import PROVIDER_FINAL_LIMIT, MAX_RELATION_SHARE
from .personalized_ranking import bounded


def select_candidates(candidates, *, limit=PROVIDER_FINAL_LIMIT, score_field='ranking', max_share=MAX_RELATION_SHARE):
    """Each node counts once in its assigned primary relation group.
    The engine may supply diversity_group; otherwise use structured primary_role.
    Relax share only after all feasible under-cap candidates are exhausted.
    """
    if not isinstance(limit,int) or isinstance(limit,bool) or not 1<=limit<=PROVIDER_FINAL_LIMIT: raise ValueError('Invalid limit')
    max_share=bounded(max_share,0,1)
    pending=[]; seen=set()
    for original in candidates:
        c=deepcopy(original); key=c['node']['key']
        if key in seen: raise ValueError('Duplicate candidate')
        seen.add(key)
        group=c.get('diversity_group') or c['score'].get('features',{}).get('primary_role')
        if not isinstance(group,str) or not group.strip(): raise ValueError('Missing diversity group')
        c['diversity_group']=group.strip().lower()
        if score_field == 'ranking':
            alpha = bounded(c['score']['personalization_alpha'],0,1)
            bounded(c['score']['ranking'],-alpha,1+alpha)
        else:
            bounded(c['score'][score_field],0,1)
        pending.append(c)
    pending.sort(key=lambda c:(-c['score'][score_field],-c['score'].get('base',0),c['node']['key']))
    target=min(limit,len(pending)); cap=max(1,floor(target*max_share)); counts=Counter(); selected=[]
    while pending and len(selected)<target:
        if any(c['node'].get('entity_type')=='WORK' for c in selected):
            pending=[c for c in pending if c['node'].get('entity_type')!='WORK']
        if not pending: break
        available=[c for c in pending if counts[c['diversity_group']]<cap]
        relaxed=not available
        options=available or pending
        # Prefer unrepresented groups, then best score. During relaxation prefer least represented.
        c=min(options,key=lambda c:((counts[c['diversity_group']] if relaxed else int(counts[c['diversity_group']]>0)),-c['score'][score_field],-c['score'].get('base',0),c['node']['key']))
        pending.remove(c); counts[c['diversity_group']]+=1
        c['selection']={'rank':len(selected)+1,'share_relaxed':relaxed,'group_cap':cap}
        selected.append(c)
    return selected
