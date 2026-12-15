# Onboarding favorite works: search, hydrate and expand survey selections.

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from service.backend.content import search_contents, clean_image, ContentSummary, FIELDS

Aspect = Literal['cast','creator','theme','era','other']
class Favorite(BaseModel):
    model_config = ConfigDict(extra='forbid')
    kind: Literal['content']
    id: int = Field(gt=0, le=9007199254740991)
    aspects: list[Aspect] = Field(default_factory=list,max_length=5)

WORK='survey-work:'
PERSON='survey-person:'
TARGET='survey-target:'
PERSON_FEATURE='survey-person-feature:'
ERA_FEATURE='survey-era-feature:'
ROLES={'cast':('cast',),'creator':('director','screenwriter','author','original_author')}

def work_result(w):
    return dict(kind='content', id=w.content_id, label=w.display_title,
                content_type=w.content_type, year=w.release_year,
                image_url=w.image_url, image_source=w.image_source, has_image=w.has_image)

def search(conn,q,offset=0):
    page=search_contents(conn,q,None,20,offset)
    return {"items":[work_result(w) for w in page.items], "has_more":page.has_more}

def hydrate(conn, favorites):
    result=[]
    for f in favorites:
        row=conn.execute(f'SELECT {FIELDS} FROM service_api_v1.content s WHERE s.content_id=%s',(f.id,)).fetchone()
        if not row: raise ValueError('Unknown or inactive favorite')
        w=ContentSummary(**clean_image(row))
        if w.content_type=='book' and 'cast' in f.aspects: raise ValueError('Book cannot have cast preference')
        result.append({**work_result(w), 'aspects':f.aspects})
    return result

def restore(conn,rows):
    favorites=[]
    for row in rows:
        value=row['preference_value']
        if not value.startswith(WORK): continue
        ident,_,aspects=value[len(WORK):].partition(':')
        try:
            f=Favorite(kind='content',id=int(ident),aspects=aspects.split(',') if aspects else [])
            favorites.extend(hydrate(conn,[f]))
        except ValueError: continue
    return favorites

def expand(conn,favorites, *, hydrated=False):
    if not hydrated: hydrate(conn,favorites)
    weights={}
    def add(value,weight=1.,typ='keyword'):
        value=' '.join(value.split())
        if 0<len(value)<=200: weights[typ,value]=max(weights.get((typ,value),0),weight)
    seen=set()
    for f in favorites:
        if (f.kind,f.id) in seen: raise ValueError('Duplicate favorite')
        seen.add((f.kind,f.id))
        add(TARGET+f'{f.kind}:{f.id}')
        add(WORK+str(f.id)+':'+','.join(sorted(set(f.aspects))))
        roles=[r for a in f.aspects for r in ROLES.get(a,())]
        if roles:
            for row in conn.execute('''SELECT DISTINCT COALESCE(e.canonical_entity_id,e.entity_id) AS id
                FROM service_api_v1.structured_edge_detail ce JOIN service_api_v1.structured_entity e ON e.entity_id=ce.entity_id
                WHERE ce.content_id=%s AND ce.link_role=ANY(%s) AND e.entity_type='PERSON' ORDER BY id LIMIT 20''',(f.id,roles)).fetchall():
                add(PERSON_FEATURE+str(row['id']),.35)
        if 'theme' in f.aspects:
            for view,col,typ in [('feature_concept','concept_label','keyword'),('feature_topic','topic_label','topic')]:
                for row in conn.execute(f'SELECT DISTINCT {col} AS label FROM service_api_v1.{view} WHERE content_key=%s ORDER BY label LIMIT 30',(f'content:{f.id}',)).fetchall():
                    if row['label']: add(row['label'],.65,typ)
        if 'era' in f.aspects:
            for row in conn.execute("SELECT DISTINCT target_key FROM service_api_v1.temporal_candidate_edge WHERE source_key=%s ORDER BY target_key LIMIT 20",(f'content:{f.id}',)).fetchall():
                add(ERA_FEATURE+row['target_key'],.45)
    return [dict(preference_type=t,preference_value=v,target_content_type=None,preference_weight=w) for (t,v),w in weights.items()]
