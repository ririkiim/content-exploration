# API: read-only detail and evidence for selected edges.

import logging
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, model_validator
from typing import Literal
from psycopg import Error
from psycopg_pool import PoolTimeout
from service.common.exploration_policy import MAX_NODE_KEY_LENGTH
from service.rag.path_retrieval import MAX_EDGE_REFS_PER_HOP, validate_edge_ref
from service.rag.relation_detail import retrieve_relation_detail

router = APIRouter(prefix='/api', tags=['relations'])
logger = logging.getLogger(__name__)

class EdgeRef(BaseModel):
    model_config = ConfigDict(extra='forbid')
    table: Literal["public.content_entity", "graph_store_v1.edge"]
    id: StrictInt | StrictStr

    @model_validator(mode="after")
    def check_reference(self):
        validate_edge_ref(self.model_dump())
        return self

class RelationDetailRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    from_key: str = Field(min_length=1, max_length=MAX_NODE_KEY_LENGTH)
    to_key: str = Field(min_length=1, max_length=MAX_NODE_KEY_LENGTH)
    edge_refs: list[EdgeRef] = Field(min_length=1, max_length=MAX_EDGE_REFS_PER_HOP)

@router.post('/relations/detail')
def relation_detail(payload: RelationDetailRequest, request: Request):
    try:
        with request.app.state.pool.connection() as conn:
            with conn.transaction():
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                return retrieve_relation_detail(conn, payload.from_key, payload.to_key,
                                                [r.model_dump() for r in payload.edge_refs])
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except (Error, PoolTimeout):
        logger.exception('Relation detail database failure')
        raise HTTPException(status_code=503, detail='Database unavailable') from None
    except (RuntimeError, KeyError, TypeError):
        logger.exception('Relation detail processing failure')
        raise HTTPException(status_code=500, detail='Relation detail failed') from None
