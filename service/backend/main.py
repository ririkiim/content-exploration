# FastAPI app entry point: mounts all routers and health checks.
# Run: uv run python -X utf8 -m uvicorn service.backend.main:app --port 8000

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from psycopg import Error
from psycopg_pool import PoolTimeout
from pydantic import BaseModel

from service.backend.db import create_pool, verify_database
from service.backend.content import router as content_router
from service.backend.exploration import router as exploration_router
from service.backend.relation_detail import router as relation_detail_router

from service.backend.path_explanation import router as path_explanation_router
from service.rag.path_service import PathExplanationService

class HealthResponse(BaseModel):
    status: str


@asynccontextmanager
async def lifespan(app: FastAPI):

    pool = create_pool()

    try:

        pool.open(
            wait=True,
            timeout=15,
        )

        with pool.connection() as conn:
            verify_database(conn)

        app.state.pool = pool
        app.state.path_explanation_service = PathExplanationService()

        yield

    finally:
        pool.close()


app = FastAPI(
    title="Content Exploration API",
    version="0.1.0",
    lifespan=lifespan,
)


@app.get(
    "/api/health",
    response_model=HealthResponse,
)
def health():

    return HealthResponse(
        status="ok"
    )


@app.get(
    "/api/health/db",
    response_model=HealthResponse,
)
def database_health(request: Request):

    try:

        with request.app.state.pool.connection() as conn:
            verify_database(conn)

    except (Error, PoolTimeout, RuntimeError):

        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from None

    return HealthResponse(
        status="ok"
    )


app.include_router(content_router)
app.include_router(exploration_router)
app.include_router(relation_detail_router)

app.include_router(path_explanation_router)

from service.backend.onboarding import router as onboarding_router
app.include_router(onboarding_router)

from service.backend.feedback import router as feedback_router
app.include_router(feedback_router)

from service.backend.evaluation import router as evaluation_router
app.include_router(evaluation_router)

from service.backend.ai_recommendation import router as ai_recommendation_router
app.include_router(ai_recommendation_router)
