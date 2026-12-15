# Representative UI genres for onboarding and their source genre labels.

import re
ORDER=('드라마','로맨스','멜로','코미디','액션','모험','범죄','스릴러','미스터리','SF','판타지','공포','가족','역사','전쟁','애니메이션','다큐멘터리','정치','뮤지컬','음악','스포츠','무협','느와르','재난','시대극','청춘영화','서부','첩보','갱스터','예술','리얼리티','로드무비')
ALIASES={'sciencefiction':'SF','sf':'SF','공상과학':'SF','과학소설':'SF','fantasy':'판타지','판타지':'판타지','환타지':'판타지','action':'액션','adventure':'모험','어드벤처':'모험','romance':'로맨스','멜로드라마':'멜로','코메디':'코미디','comedy':'코미디','drama':'드라마','thriller':'스릴러','crime':'범죄','mystery':'미스터리','horror':'공포','animation':'애니메이션','documentary':'다큐멘터리','history':'역사','war':'전쟁','family':'가족','music':'음악','western':'서부','서부극':'서부','다큐':'다큐멘터리','사극':'시대극'}
MARK='survey-genre:'
def representatives(value):
    value=value.strip()
    parts=re.split(r'[/／·&,+]|\s+and\s+',value,flags=re.I)
    out=set()
    for part in parts:
        token=re.sub(r'\s+','',part).lower()
        if not token: continue
        canonical=ALIASES.get(token,part.strip())
        out.add(canonical)
    return out
def mapping(conn):
    result={}
    for row in conn.execute('SELECT content_type,value FROM service_api_v1.survey_genres').fetchall():
        if not row['value']: continue
        value=' '.join(row['value'].split())
        if not 0<len(value)<=200: continue
        for g in representatives(value): result.setdefault(g,set()).add((row['content_type'],value))
    return result
def option(g):
    return dict(preference_type='genre',preference_value=g,target_content_type=None)
