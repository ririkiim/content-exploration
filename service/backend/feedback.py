# API: explicit like/dislike feedback (append-only, latest state wins).

from typing import Literal
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from fastapi import APIRouter, HTTPException, Request, Query
from pydantic import BaseModel, Field

from service.backend.onboarding import key_from, require_json
from service.personalization.db import database_url, canonical_map
from service.personalization.storage.user_interaction import _find_user_id, _insert_interaction

router = APIRouter(prefix="/api/feedback", tags=["feedback"])
Target = Literal["content", "entity"]

class FeedbackInput(BaseModel):
    target_type: Target
    target_id: int = Field(gt=0, le=9007199254740991)
    session_id: UUID
    feedback: Literal["like", "unlike"]


def resolve(conn, request, target_type, target_id):
    key = key_from(request)
    uid = _find_user_id(conn, key) if key else None
    if uid is None:
        raise HTTPException(401, "Profile required")
    if target_type == "entity":
        target_id = canonical_map(conn, [target_id])[target_id]
    return uid, target_id


def latest(conn, uid, target_type, target_id):
    if target_type == "content":
        row = conn.execute("""SELECT ui.event_type FROM public.user_interaction ui
            WHERE ui.user_id=%s AND ui.target_type='content' AND ui.content_id=%s
              AND ui.event_type IN ('like','dislike','unlike')
            ORDER BY ui.created_at DESC, ui.event_id DESC LIMIT 1""",
            (uid, target_id)).fetchone()
    else:
        row = conn.execute("""WITH members AS (
            SELECT entity_id FROM service_api_v1.structured_entity
            WHERE entity_id=%s AND canonical_entity_id IS NULL
            UNION ALL
            SELECT entity_id FROM service_api_v1.structured_entity
            WHERE canonical_entity_id=%s
        )
        SELECT ui.event_type FROM members m
        JOIN public.user_interaction ui ON ui.entity_id=m.entity_id
        WHERE ui.user_id=%s AND ui.target_type='entity'
          AND ui.event_type IN ('like','dislike','unlike')
        ORDER BY ui.created_at DESC, ui.event_id DESC LIMIT 1""",
            (target_id, target_id, uid)).fetchone()
    return row['event_type'] if row else None


@router.get("")
def get_feedback(request: Request, target_type: Target, target_id: int = Query(gt=0, le=9007199254740991)):
    try:
        with psycopg.connect(database_url(role="write"), row_factory=dict_row) as conn:
            uid, target_id = resolve(conn, request, target_type, target_id)
            return {"feedback": latest(conn, uid, target_type, target_id)}
    except ValueError:
        raise HTTPException(422, "Invalid feedback target") from None
    except psycopg.Error:
        raise HTTPException(503, "Feedback unavailable") from None


@router.post("")
def save_feedback(payload: FeedbackInput, request: Request):
    require_json(request)
    try:
        with psycopg.connect(database_url(role="write"), row_factory=dict_row) as conn:
            uid, target_id = resolve(conn, request, payload.target_type, payload.target_id)
            # Serialize writes to the same user/target, without UPDATE grants.
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                         (f"synapse-feedback:{uid}:{payload.target_type}:{target_id}",))
            if latest(conn, uid, payload.target_type, target_id) != payload.feedback:
                _insert_interaction(conn, user_id=uid, session_id=payload.session_id, event={
                    "event_type": payload.feedback, "target_type": payload.target_type,
                    "content_id": target_id if payload.target_type == "content" else None,
                    "entity_id": target_id if payload.target_type == "entity" else None,
                })
            return {"feedback": payload.feedback}
    except (ValueError, psycopg.errors.ForeignKeyViolation):
        raise HTTPException(422, "Invalid feedback target") from None
    except psycopg.Error:
        raise HTTPException(503, "Feedback unavailable") from None
