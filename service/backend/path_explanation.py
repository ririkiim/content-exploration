# API: explain one user-selected exploration path with the LLM.

import logging
from time import perf_counter
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from psycopg import Error
from psycopg_pool import PoolTimeout
from service.backend.relation_detail import EdgeRef
from service.backend.onboarding import resolve_profile_key
from service.common.exploration_policy import MAX_PATH_NODES, MAX_NODE_KEY_LENGTH
from service.rag.path_retrieval import MAX_EDGE_REFS_PER_HOP, retrieve_selected_paths
from service.rag.path_context_builder import build_path_context
from service.rag.path_service import GenerationUnavailable
from service.rag.config import llm_enabled
from service.personalization.profiles.unified_preference_profile import build_unified_preference_profile

router = APIRouter(prefix='/api', tags=['path-explanation'])
logger = logging.getLogger(__name__)

class Hop(BaseModel):
    model_config = ConfigDict(extra='forbid')
    edge_refs: list[EdgeRef] = Field(min_length=1, max_length=MAX_EDGE_REFS_PER_HOP)

class SelectedPath(BaseModel):
    model_config = ConfigDict(extra='forbid')
    path_id: str = Field(min_length=1, max_length=128)
    nodes: list[str] = Field(min_length=2, max_length=MAX_PATH_NODES)
    hops: list[Hop] = Field(min_length=1, max_length=MAX_PATH_NODES-1)

class PathExplainRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    root_key: str = Field(min_length=1, max_length=MAX_NODE_KEY_LENGTH)
    paths: list[SelectedPath] = Field(min_length=1, max_length=1)
    external_user_key: str | None = Field(default=None, min_length=1, max_length=128)
    personalize: StrictBool = True

@router.post('/exploration/explain')
def explain_path(payload: PathExplainRequest, request: Request):
    started = perf_counter()

    try:
        with request.app.state.pool.connection() as conn:
            with conn.transaction():
                conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                retrieval = retrieve_selected_paths(
                    conn,
                    payload.model_dump(include={'root_key', 'paths'})
                )

        if not llm_enabled():
            raise HTTPException(
                503,
                detail={'code': 'generation_disabled'}
            )

        bundle = build_path_context(retrieval)
        retrieval_elapsed = perf_counter()-started
        profile = None
        key = resolve_profile_key(request, payload.external_user_key)
        if payload.personalize and key is not None:
            profile = build_unified_preference_profile(key)
        profile_elapsed = perf_counter()-started-retrieval_elapsed
        result = request.app.state.path_explanation_service.explain(bundle, profile=profile)
    except GenerationUnavailable as exc:
        raise HTTPException(exc.status, detail={'code':exc.code}) from None
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from None
    except (Error, PoolTimeout):
        logger.exception('Path explanation database failure')
        raise HTTPException(503, detail={'code':'database_unavailable'}) from None
    except (RuntimeError, KeyError, TypeError):
        logger.exception('Path explanation processing failure')
        raise HTTPException(500, detail={'code':'processing_failed'}) from None
    result['path'] = retrieval['paths'][0]
    result['references'] = {name: bundle[name] for name in ('node_registry','path_registry','relation_registry','fact_registry')}
    result['personalization_requested'] = payload.personalize
    result['personalization_applied'] = bool(result['explanation']['preference_refs'])
    result['metrics'].update(retrieval_context_seconds=round(retrieval_elapsed,6),
        profile_seconds=round(profile_elapsed,6), total_elapsed_seconds=round(perf_counter()-started,6))
    return result
