
"""
Explanation API.

POST /api/explain

- Read-only evidence retrieval
- Hybrid explanation generation
- Candidate-level cache
- Release database connection before LLM calls
"""

import logging

from time import perf_counter
from typing import Any, Literal

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
)

from pydantic import (
    BaseModel,
    Field,
)

from psycopg import Error

from psycopg_pool import PoolTimeout

from service.personalization.config import (
    MAX_HOPS,
    MAX_FINAL_CANDIDATES,
)

from service.rag.retrieval import (
    retrieve_explanation_context,
)

from service.rag.service import (
    explain_candidates,
)


router = APIRouter(
    prefix="/api",
    tags=["explanation"],
)

logger = logging.getLogger(__name__)


# =========================================================
# 1. Request and response models
# =========================================================

class ExplainRequest(BaseModel):

    path: list[str] = Field(
        min_length=1,
        max_length=MAX_HOPS,
    )

    candidate_keys: list[str] = Field(
        min_length=1,
        max_length=MAX_FINAL_CANDIDATES,
    )

    mode: Literal[
        "auto",
        "rule_based",
        "llm",
    ] = "auto"


class ExplainResponse(BaseModel):

    service_version: str

    policy_version: str

    prompt_version: str

    path: list[str]

    current_key: str

    mode: str

    llm_enabled: bool

    generation_source: str

    explanations: list[
        dict[str, Any]
    ]

    metrics: dict[str, Any]


# =========================================================
# 2. Explanation endpoint
# =========================================================

@router.post(
    "/explain",
    response_model=ExplainResponse,
)
def explain(
    payload: ExplainRequest,
    request: Request,
):

    started = perf_counter()

    pool = request.app.state.pool

    # -----------------------------------------------------
    # 2-1. Retrieve evidence
    # -----------------------------------------------------

    try:

        with pool.connection() as conn:

            with conn.transaction():

                conn.execute(
                    """
                    SET TRANSACTION
                    ISOLATION LEVEL REPEATABLE READ,
                    READ ONLY
                    """
                )

                retrieval = (
                    retrieve_explanation_context(
                        conn,
                        payload.path,
                        payload.candidate_keys,
                    )
                )

    except ValueError as exc:

        raise HTTPException(
            status_code=422,
            detail=str(exc),
        ) from None

    except (Error, PoolTimeout):

        logger.exception(
            "Explanation retrieval failed"
        )

        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from None

    except RuntimeError:

        logger.exception(
            "Invalid retrieval data"
        )

        raise HTTPException(
            status_code=500,
            detail="Explanation retrieval failed",
        ) from None

    # -----------------------------------------------------
    # 2-2. Generate explanations
    #
    # The DB transaction and pooled connection
    # have already been released.
    # -----------------------------------------------------

    try:

        result = explain_candidates(
            retrieval,
            mode=payload.mode,
        )

    except (
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
    ):

        logger.exception(
            "Explanation generation failed"
        )

        raise HTTPException(
            status_code=500,
            detail="Explanation processing failed",
        ) from None

    # -----------------------------------------------------
    # 2-3. Add retrieval and total latency
    # -----------------------------------------------------

    result["metrics"][
        "retrieval_elapsed_seconds"
    ] = retrieval["metrics"][
        "elapsed_seconds"
    ]

    result["metrics"][
        "physical_edge_count"
    ] = retrieval["metrics"][
        "physical_edge_count"
    ]

    result["metrics"][
        "retrieved_evidence_count"
    ] = retrieval["metrics"][
        "evidence_count"
    ]

    result["metrics"][
        "total_elapsed_seconds"
    ] = round(
        perf_counter() - started,
        6,
    )

    return result
