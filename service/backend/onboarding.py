"""Anonymous browser profile and explicit onboarding preferences (same-origin API)."""
import hashlib
import os
import re
import secrets
from math import sqrt
from typing import Literal
from fastapi import APIRouter, HTTPException, Request, Response, Query
from service.backend import onboarding_favorites as fav
from service.backend import onboarding_genres as genres
from psycopg.errors import QueryCanceled
import logging
import time
log = logging.getLogger(__name__)
from pydantic import BaseModel, ConfigDict, Field
from psycopg import connect
from psycopg.rows import dict_row
from service.personalization.db import database_url
from service.personalization.storage.user_preference import validate_preferences

from service.backend.onboarding_themes import THEMES, PREFIX, expand_themes

router = APIRouter(prefix='/api/profile', tags=['profile'])
COOKIE = 'ce_profile'
DONE = 'ce_onboarding_done'
AGE = 60 * 60 * 24 * 365
KEY_PATTERN = re.compile(r'anon_[A-Za-z0-9_-]{43}')

class Preference(BaseModel):
    model_config = ConfigDict(extra='forbid')
    preference_type: Literal['content_type', 'genre', 'topic', 'exploration_style']
    preference_value: str = Field(min_length=1, max_length=200)
    target_content_type: Literal['movie', 'tv', 'book'] | None = None

class Submission(BaseModel):
    model_config = ConfigDict(extra='forbid')
    preferences: list[Preference] = Field(max_length=100)
    favorites: list[fav.Favorite] = Field(default_factory=list,max_length=10)


def cookie(response, name, value):
    response.set_cookie(name, value, max_age=AGE, httponly=True,
                        secure=os.getenv('PROFILE_SECURE_COOKIE', '0') == '1',
                        samesite='strict', path='/api')


def require_json(request):
    if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json' or request.headers.get('sec-fetch-site') == 'cross-site':
        raise HTTPException(403, 'Same-origin JSON request required')


def key_from(request):
    key = request.cookies.get(COOKIE, '')
    return key if KEY_PATTERN.fullmatch(key) else None


def options(conn, mapping=None):
    if mapping is None: mapping = genres.mapping(conn)
    result = [{'preference_type':'content_type','preference_value':v,'target_content_type':None} for v in ('movie','tv','book')]
    result += [genres.option(g) for g in genres.ORDER if g in mapping]
    result += [{'preference_type':'topic','preference_value':PREFIX+v,'target_content_type':None} for v in THEMES]
    return result


def identity(p):
    return p['preference_type'], p['preference_value'], p['target_content_type']


def saved(conn, user_id):
    rows = conn.execute("""SELECT preference_type, preference_value, target_content_type
        FROM public.user_preference WHERE user_id=%s AND preference_source='explicit'
        AND preference_weight > 0 AND (preference_type IN ('content_type','genre') OR (preference_type='topic' AND preference_value LIKE 'survey:%%') OR (preference_type='keyword' AND preference_value LIKE 'survey-genre:%%'))
        ORDER BY preference_type, preference_value, target_content_type""", (user_id,)).fetchall()
    markers={r['preference_value'][len(genres.MARK):] for r in rows if r['preference_type']=='keyword'}
    if not markers:
        markers={g for r in rows if r['preference_type']=='genre' for g in genres.representatives(r['preference_value'])}
    return [r for r in rows if r['preference_type'] in ('content_type','topic')] + [genres.option(g) for g in genres.ORDER if g in markers]



def saved_favorites(conn, reader, uid):
    rows=conn.execute("""SELECT preference_value FROM public.user_preference WHERE user_id=%s
        AND preference_source='explicit' AND preference_type='keyword' AND preference_weight>0
        AND preference_value LIKE 'survey-work:%%' ORDER BY preference_value""",(uid,)).fetchall()
    return fav.restore(reader,rows)

@router.get('/favorites/search')
def favorite_search(request: Request, q: str=Query(min_length=1,max_length=100), offset: int=Query(default=0,ge=0,le=10000)):
    if not q.strip(): return {"items":[],"has_more":False}
    with request.app.state.pool.connection() as reader:
        return fav.search(reader,q.strip(),offset)


def find_user(conn, key, lock=False):
    if not key: return None
    return conn.execute('SELECT user_id FROM public.user_profile WHERE external_user_key=%s' + (' FOR UPDATE' if lock else ''), (key,)).fetchone()


@router.post('/bootstrap')
def bootstrap(payload: dict, request: Request, response: Response):
    require_json(request)
    key = key_from(request)
    with request.app.state.pool.connection() as reader, connect(database_url(role="write"), row_factory=dict_row) as conn, conn.transaction():
        row = find_user(conn, key)
        fresh = row is None
        if fresh:
            key = 'anon_' + secrets.token_urlsafe(32)
            row = conn.execute('INSERT INTO public.user_profile(external_user_key) VALUES (%s) RETURNING user_id', (key,)).fetchone()
        prefs = saved(conn, row['user_id'])
        choices = options(reader)
        favorites = saved_favorites(conn,reader,row['user_id'])
    cookie(response, COOKIE, key)
    if fresh: response.delete_cookie(DONE, path='/api')
    completed = not fresh and (request.cookies.get(DONE) == '1' or bool(prefs) or bool(favorites))
    response.headers['Cache-Control'] = 'no-store'
    return {'completed':completed, 'preferences':prefs, 'options':choices,'favorites':favorites,
            'participant_code': 'SYN-' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:24].upper()}


@router.post('/preferences')
def save(payload: Submission, request: Request, response: Response):
    require_json(request)
    started=time.monotonic()
    key=key_from(request)
    if not key: raise HTTPException(401,'Profile session expired')
    # Authenticate before doing potentially expensive feature retrieval, without holding a row lock.
    with connect(database_url(role="write"), row_factory=dict_row) as conn:
        if not find_user(conn,key): raise HTTPException(401,'Profile session expired')
    try:
        with request.app.state.pool.connection() as reader:
            mapping=genres.mapping(reader)
            choices={identity(p) for p in options(reader,mapping)}
            raw=[p.model_dump() for p in payload.preferences]
            if any(identity(p) not in choices for p in raw): raise HTTPException(422,'Unknown preference option')
            selected_genres={p['preference_value'] for p in raw if p['preference_type']=='genre'}
            validated=validate_preferences([p for p in raw if p['preference_type']!='genre'])
            themes=[p['preference_value'][len(PREFIX):] for p in validated if p['preference_type']=='topic']
            favorites=fav.hydrate(reader,payload.favorites)
            expanded=expand_themes(reader,themes)+fav.expand(reader,payload.favorites, hydrated=True)
            for g in sorted(selected_genres):
                w=1/sqrt(len(selected_genres))
                expanded.append(dict(preference_type='keyword',preference_value=genres.MARK+g,target_content_type=None,preference_weight=w))
                expanded.extend(dict(preference_type='genre',preference_value=v,target_content_type=t,preference_weight=w) for t,v in sorted(mapping[g]))
    except ValueError as exc: raise HTTPException(409,str(exc)) from None
    except QueryCanceled:
        log.exception('Survey feature retrieval timed out')
        raise HTTPException(503,'선호 정보 조회 시간이 초과되었습니다.') from None
    merged={}
    for p in validated+expanded:
        k=identity(p)
        if k not in merged or p['preference_weight']>merged[k]['preference_weight']: merged[k]=p
    with connect(database_url(role="write"), row_factory=dict_row) as conn, conn.transaction():
        row=find_user(conn,key,lock=True)
        if not row: raise HTTPException(401,'Profile session expired')
        uid=row['user_id']
        values=list(merged.values())
        types=[p['preference_type'] for p in values]; labels=[p['preference_value'] for p in values]; targets=[p['target_content_type'] for p in values]; weights=[p['preference_weight'] for p in values]
        conn.execute("""UPDATE public.user_preference p SET preference_weight=0,updated_at=NOW()
            WHERE p.user_id=%s AND p.preference_source='explicit' AND p.preference_weight>0
            AND p.preference_type IN ('content_type','genre','topic','keyword','exploration_style')
            AND NOT EXISTS (SELECT 1 FROM unnest(%s::text[],%s::text[],%s::text[]) v(t,l,c)
                WHERE p.preference_type=v.t AND p.preference_value=v.l AND p.target_content_type IS NOT DISTINCT FROM v.c)""",(uid,types,labels,targets))
        conn.execute("""INSERT INTO public.user_preference(user_id,preference_type,preference_value,target_content_type,preference_weight,preference_source)
            SELECT %s,t,l,c,w,'explicit' FROM unnest(%s::text[],%s::text[],%s::text[],%s::double precision[]) v(t,l,c,w)
            ON CONFLICT (user_id,preference_type,preference_value,(COALESCE(target_content_type,'__all__')),preference_source)
            DO UPDATE SET preference_weight=EXCLUDED.preference_weight,updated_at=NOW()
            WHERE user_preference.preference_weight IS DISTINCT FROM EXCLUDED.preference_weight""",(uid,types,labels,targets,weights))
        conn.execute('UPDATE public.user_profile SET updated_at=NOW() WHERE user_id=%s',(uid,))
        prefs=saved(conn,uid)
    log.info('Survey saved: %d features in %.3fs',len(merged),time.monotonic()-started)
    cookie(response, DONE, '1')
    response.headers['Cache-Control'] = 'no-store'
    return {'completed':True,'preferences':prefs,'favorites':favorites}


def resolve_profile_key(request, supplied):
    """Cookie identity wins; legacy test keys are local-only in secure mode."""
    key = key_from(request)
    if supplied and supplied != key and (key or supplied.startswith('anon_') or os.getenv('PROFILE_SECURE_COOKIE') == '1'):
        raise HTTPException(403, 'Profile identity mismatch')
    return key or supplied
