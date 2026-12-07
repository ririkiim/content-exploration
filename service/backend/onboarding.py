"""Anonymous browser profile and explicit onboarding preferences (same-origin API)."""
import os
import re
import secrets
from typing import Literal
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from psycopg import connect
from psycopg.rows import dict_row
from service.personalization.db import database_url
from service.personalization.storage.user_preference import validate_preferences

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


def options(conn):
    genres = conn.execute('''SELECT DISTINCT c.content_type, ce.entity_name AS value
        FROM service_api_v1.structured_edge_detail ce
        JOIN service_api_v1.content c ON c.content_id=ce.content_id
        WHERE ce.link_role='genre' AND ce.entity_type='GENRE' AND c.content_type IN ('movie','tv')
        ORDER BY 1,2''').fetchall()
    topics = conn.execute('''SELECT regexp_replace(btrim(topic_label), '[[:space:]]+', ' ', 'g') AS value,
        count(DISTINCT content_id) AS frequency FROM service_api_v1.feature_topic
        WHERE topic_label IS NOT NULL
        GROUP BY 1 HAVING length(regexp_replace(btrim(topic_label), '[[:space:]]+', ' ', 'g')) BETWEEN 1 AND 200
        ORDER BY frequency DESC, value LIMIT 30''').fetchall()
    result = [{'preference_type':'content_type','preference_value':v,'target_content_type':None} for v in ('movie','tv','book')]
    result += [{'preference_type':'genre','preference_value':' '.join(r['value'].split()),'target_content_type':r['content_type']} for r in genres if r['value'] and 0 < len(' '.join(r['value'].split())) <= 200]
    result += [{'preference_type':'topic','preference_value':r['value'],'target_content_type':None} for r in topics]
    result += [{'preference_type':'exploration_style','preference_value':v,'target_content_type':None} for v in ('creator','performer','context','theme')]
    return result


def identity(p):
    return p['preference_type'], p['preference_value'], p['target_content_type']


def saved(conn, user_id):
    return conn.execute('''SELECT preference_type, preference_value, target_content_type
        FROM public.user_preference WHERE user_id=%s AND preference_source='explicit'
        AND preference_weight > 0 AND preference_type IN ('content_type','genre','topic','exploration_style')
        ORDER BY preference_type, preference_value, target_content_type''', (user_id,)).fetchall()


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
    cookie(response, COOKIE, key)
    if fresh: response.delete_cookie(DONE, path='/api')
    completed = not fresh and (request.cookies.get(DONE) == '1' or bool(prefs))
    response.headers['Cache-Control'] = 'no-store'
    return {'completed':completed, 'preferences':prefs, 'options':choices}


@router.post('/preferences')
def save(payload: Submission, request: Request, response: Response):
    require_json(request)
    with request.app.state.pool.connection() as reader, connect(database_url(role="write"), row_factory=dict_row) as conn, conn.transaction():
        row = find_user(conn, key_from(request), lock=True)
        if not row: raise HTTPException(401, 'Profile session expired')
        uid = row['user_id']
        try: validated = validate_preferences([p.model_dump() for p in payload.preferences])
        except ValueError as exc: raise HTTPException(422, str(exc)) from None
        allowed = {identity(p) for p in options(reader)} | {identity(p) for p in saved(conn, uid)}
        if any(identity(p) not in allowed for p in validated):
            raise HTTPException(422, 'Unknown preference option')
        conn.execute("UPDATE public.user_preference SET preference_weight=0, updated_at=NOW() WHERE user_id=%s AND preference_source='explicit' AND preference_type IN ('content_type','genre','topic','exploration_style')", (uid,))
        for p in validated:
            conn.execute('''INSERT INTO public.user_preference(user_id,preference_type,preference_value,target_content_type,preference_weight,preference_source)
                VALUES (%s,%s,%s,%s,%s,'explicit') ON CONFLICT (user_id, preference_type, preference_value, (COALESCE(target_content_type, '__all__')), preference_source) DO UPDATE SET preference_weight=EXCLUDED.preference_weight, updated_at=NOW()''', (uid,*identity(p),p['preference_weight']))
        conn.execute('UPDATE public.user_profile SET updated_at=NOW() WHERE user_id=%s',(uid,))
        prefs = saved(conn,uid)
    cookie(response, DONE, '1')
    response.headers['Cache-Control'] = 'no-store'
    return {'completed':True,'preferences':prefs}


def resolve_profile_key(request, supplied):
    """Cookie identity wins; legacy test keys are local-only in secure mode."""
    key = key_from(request)
    if supplied and supplied != key and (key or supplied.startswith('anon_') or os.getenv('PROFILE_SECURE_COOKIE') == '1'):
        raise HTTPException(403, 'Profile identity mismatch')
    return key or supplied
