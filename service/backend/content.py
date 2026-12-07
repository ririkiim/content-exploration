
from typing import Any, Literal
from urllib.parse import urlsplit
import logging
from service.common.display_title import build_display_title

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel
from psycopg import Error
from psycopg_pool import PoolTimeout


router = APIRouter(
    prefix="/api/contents",
    tags=["contents"],
)

log = logging.getLogger(__name__)

Media = Literal["movie", "tv", "book"]


# =========================================================
# 1. Response models
# =========================================================

class ContentSummary(BaseModel):
    content_id: int
    content_key: str
    content_type: Media
    title: str
    display_title: str
    original_title: str | None
    release_year: int | None
    image_url: str | None
    image_source: str | None
    has_image: bool


class ContentDetail(ContentSummary):
    overview: str | None
    genres: Any = None
    representative_edition_id: int | None
    representative_isbn13: str | None
    publisher: str | None
    pub_year: int | None
    contributors: Any = None
    description_source: str | None
    has_overview: bool


class SearchResponse(BaseModel):
    items: list[ContentSummary]
    limit: int
    offset: int
    has_more: bool


# =========================================================
# 2. SQL fields
# =========================================================

FIELDS = """
    s.content_id,
    s.content_key,
    s.content_type,
    s.title,
    s.original_title,
    s.release_year,
    s.image_url,
    s.image_source,
    s.has_image,
    s.contributors
"""

DETAIL_FIELDS = FIELDS + """,
    s.overview,
    s.genres,
    s.representative_edition_id,
    s.representative_isbn13,
    s.publisher,
    s.pub_year,
    s.description_source,
    s.has_overview
"""


# =========================================================
# 3. Utility functions
# =========================================================

def escape_like(value: str) -> str:
    return (
        value.replace("!", "!!")
        .replace("%", "!%")
        .replace("_", "!_")
    )


def clean_image(row: dict) -> dict:
    row = dict(row)
    row["display_title"] = build_display_title(
        row["title"], row["content_type"], row.get("contributors")
    )

    url = (row.get("image_url") or "").strip()

    try:
        parsed = urlsplit(url)

        valid = (
            parsed.scheme.lower() in ("http", "https")
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
        )

    except ValueError:
        valid = False

    row["image_url"] = url if valid else None
    row["has_image"] = bool(valid)

    if not valid:
        row["image_source"] = None

    return row


# =========================================================
# 4. Content search
# =========================================================

def search_contents(
    conn,
    q: str,
    content_type: Media | None,
    limit: int,
    offset: int,
):
    q = q.strip()

    if not q:
        raise ValueError("Empty search query")

    escaped = escape_like(q)

    # Search lightweight catalogue first;
    # enrich only the requested page.
    sql = f"""
        WITH matches AS MATERIALIZED (
            SELECT
                c.content_id,

                CASE
                    WHEN lower(c.title) = lower(%s)
                        THEN 0

                    WHEN lower(c.original_title) = lower(%s)
                        THEN 1

                    WHEN c.title ILIKE %s ESCAPE '!'
                        THEN 2

                    ELSE 3
                END AS match_rank

            FROM service_api_v1.content_search c

            WHERE c.merge_status = 'ACTIVE'

              AND c.content_type IN ('movie', 'tv', 'book')

              AND (
                  c.title ILIKE %s ESCAPE '!'
                  OR c.original_title ILIKE %s ESCAPE '!'
              )

              {"AND c.content_type = %s" if content_type else ""}

            ORDER BY
                match_rank,
                c.content_id

            LIMIT %s
            OFFSET %s
        )

        SELECT
            {FIELDS}

        FROM matches m

        JOIN LATERAL (
                SELECT *
                FROM service_api_v1.content c
                WHERE c.content_id = m.content_id
                OFFSET 0
            ) s ON TRUE

        ORDER BY
            m.match_rank,
            m.content_id
    """

    params = [
        q,
        q,
        escaped + "%",
        "%" + escaped + "%",
        "%" + escaped + "%",
    ]

    if content_type:
        params.append(content_type)

    params.extend([
        limit + 1,
        offset,
    ])

    rows = conn.execute(
        sql,
        params,
    ).fetchall()

    if len({r["content_id"] for r in rows}) != len(rows):
        raise RuntimeError("Duplicate serving content rows")

    return SearchResponse(
        items=[
            ContentSummary(**clean_image(row))
            for row in rows[:limit]
        ],
        limit=limit,
        offset=offset,
        has_more=len(rows) > limit,
    )


# =========================================================
# 5. Content search API
# =========================================================

@router.get(
    "/search",
    response_model=SearchResponse,
)
def search(
    request: Request,

    q: str = Query(
        min_length=1,
        max_length=100,
    ),

    content_type: Media | None = None,

    limit: int = Query(
        default=20,
        ge=1,
        le=50,
    ),

    offset: int = Query(
        default=0,
        ge=0,
        le=10000,
    ),
):
    if not q.strip():
        raise HTTPException(
            status_code=422,
            detail="Search query must not be blank",
        )

    try:
        with request.app.state.pool.connection() as conn:
            return search_contents(
                conn,
                q,
                content_type,
                limit,
                offset,
            )

    except (Error, PoolTimeout):
        log.exception("Content search failed")

        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from None


# =========================================================
# 6. Content detail API
# =========================================================

@router.get(
    "/{content_id}",
    response_model=ContentDetail,
)
def detail(
    request: Request,

    content_id: int = Path(
        ge=1,
        le=9223372036854775807,
    ),
):
    try:
        with request.app.state.pool.connection() as conn:

            rows = conn.execute(
                f"""
                    SELECT
                        {DETAIL_FIELDS}

                    FROM service_api_v1.content s

                    WHERE s.content_id = %s

                    LIMIT 2
                """,
                (content_id,),
            ).fetchall()

    except (Error, PoolTimeout):
        log.exception("Content detail failed")

        raise HTTPException(
            status_code=503,
            detail="Database unavailable",
        ) from None

    if not rows:
        raise HTTPException(
            status_code=404,
            detail="Content not found",
        )

    if len(rows) != 1:
        raise HTTPException(
            status_code=500,
            detail="Duplicate serving content rows",
        )

    return ContentDetail(
        **clean_image(rows[0])
    )
