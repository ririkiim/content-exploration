"""Pure adapter; no raw logs, identifiers, or new preference scoring."""
from hashlib import sha256
from service.personalization.ranking.personalized_ranking import preference_index
from service.rag.text_utils import serialize_context

VERSION = 'path-personalization-v1'
TYPES = ('topic','keyword','exploration_style','genre','entity_type','content_type')

def build_personalization_context(profile=None):
    context = {'version': VERSION, 'interests': []}
    if profile is not None:
        index = preference_index(profile)
        for typ in TYPES:
            items = [(v,s,w) for (t,v,s),w in index.items() if t==typ and w>0 and isinstance(v,str) and 0<len(v.strip())<=100 and s in (None,'movie','tv','book') and not v.startswith('survey-')]
            for value,scope,weight in sorted(items,key=lambda x:(-x[2],x[0],x[1] or ''))[:3]:
                entry = {'ref':f'U{len(context["interests"])+1}','type':typ,'label':value.removeprefix('survey:') if typ=='topic' else value,'score':round(weight,3)}
                if scope: entry['content_type']=scope
                context['interests'].append(entry)
                if len(serialize_context(context))>1000:
                    context['interests'].pop()
    payload=serialize_context(context)
    return {'context':context,'personalization_context_hash':sha256(payload.encode()).hexdigest()}
