"""FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from backend.db.neo4j import create_driver
from backend.routers import search, graph


@asynccontextmanager
async def lifespan(app: FastAPI):
    driver = create_driver()

    try:
        driver.verify_connectivity()
        app.state.driver = driver
        yield
    finally:
        driver.close()


app = FastAPI(
    title="KONTEXT API",
    version="0.1.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5500",
        "http://127.0.0.1:5500"
    ],
    allow_methods=["GET"],
    allow_headers=["*"]
)

app.include_router(search.router, prefix="/api")
app.include_router(graph.router, prefix="/api")


@app.get("/api/health")
def health(request: Request):
    request.app.state.driver.verify_connectivity()

    return {
        "status": "ok",
        "database": "connected"
    }
