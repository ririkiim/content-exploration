"""Append-only evaluation events; independent of personalization."""
from datetime import datetime
from typing import Literal
from uuid import UUID
import json
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from service.backend.onboarding import find_user, key_from, require_json
from service.personalization.db import database_url

router = APIRouter(prefix='/api/evaluation', tags=['evaluation'])

class Event(BaseModel):
    event_uuid: UUID
    session_id: UUID
    exploration_id: UUID | None = None
    event_type: Literal['session_start','search','search_select','exploration_start','node_select','node_expand','path_change','detail_view','rag_request','rag_success','rag_failure','rag_view','exploration_end','expansion_feedback']
    root_key: str | None = Field(default=None, max_length=512)
    target_key: str | None = Field(default=None, max_length=512)
    hop_depth: int | None = Field(default=None, ge=0, le=10)
    path: dict | None = None
    metadata: dict = Field(default_factory=dict)
    client_created_at: datetime

@router.post('')
def record_event(payload: Event, request: Request):
    require_json(request)
    if payload.client_created_at.utcoffset() is None:
        raise HTTPException(422, 'Timezone required')
    for value, limit in ((payload.path, 65536), (payload.metadata, 8192)):
        if value is not None and len(json.dumps(value, ensure_ascii=True).encode()) > limit:
            raise HTTPException(422, 'Event too large')
    try:
        with psycopg.connect(database_url(role='write'), row_factory=dict_row, connect_timeout=5) as conn:
            user = find_user(conn, key_from(request))
            if not user:
                raise HTTPException(401, 'Profile required')
            conn.execute('''INSERT INTO public.user_evaluation_event
                (event_uuid,user_id,session_id,exploration_id,event_type,root_key,target_key,hop_depth,path,metadata,client_created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (event_uuid) DO NOTHING''',
                (payload.event_uuid,user['user_id'],payload.session_id,payload.exploration_id,payload.event_type,payload.root_key,payload.target_key,payload.hop_depth,Jsonb(payload.path) if payload.path is not None else None,Jsonb(payload.metadata),payload.client_created_at))
    except psycopg.Error:
        raise HTTPException(503, 'Evaluation unavailable') from None
    return {'ok': True}
