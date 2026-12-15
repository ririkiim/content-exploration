# Target groups (movie, tv, book, ...) and the SQL that selects contents for the queue.

TARGETS = (
    "all",
    "tv",
    "movie",
    "movie-popular",
    "book",
    "book-original",
    "book-fiction",
    "book-nonfiction",
    "book-other",
)


def target_filter(target, content_expr):
    if target not in TARGETS:
        raise ValueError(f"Unknown target: {target}")

    if target == "all":
        return "TRUE"

    if target in ("tv", "movie", "book"):
        return f"""
            EXISTS (
                SELECT 1
                FROM public.content c
                WHERE c.content_id = {content_expr}
                  AND c.content_type = '{target}'
            )
        """

    if target == "movie-popular":
        return f"""
            EXISTS (
                SELECT 1
                FROM public.content c
                JOIN public.content_source_map sm
                  ON sm.content_id = c.content_id
                JOIN public.raw_tmdb_movie rm
                  ON rm.tmdb_id::text = sm.source_id::text
                WHERE c.content_id = {content_expr}
                  AND c.content_type = 'movie'
                  AND sm.source_name = 'tmdb_movie'
            )
        """

    original = "b.has_original IS TRUE"

    fiction = """
        COALESCE(b.categories::text, '')
        ~ '소설|고전문학|신화와 설화|동화/우화'
    """

    other = """
        COALESCE(b.categories::text, '')
        ~ '시/희곡|비평/창작/이론|글쓰기'
    """

    rules = {
        "book-original": original,
        "book-fiction": f"""
            NOT ({original})
            AND ({fiction})
        """,
        "book-nonfiction": f"""
            NOT ({original})
            AND NOT ({fiction})
            AND NOT ({other})
        """,
        "book-other": f"""
            NOT ({original})
            AND NOT ({fiction})
            AND ({other})
        """,
    }

    return f"""
        EXISTS (
            SELECT 1
            FROM public.book_service_scope_v1 b
            JOIN public.content c
              ON c.content_id = b.content_id
            WHERE b.content_id = {content_expr}
              AND c.content_type = 'book'
              AND b.service_status = 'ON'
              AND ({rules[target]})
        )
    """


def target_order(target, content_expr):
    if target != "movie-popular":
        return ""

    return f"""
        (
            SELECT MAX(
                (rm.raw_payload::jsonb ->> 'vote_count')::numeric
            )
            FROM public.content_source_map sm
            JOIN public.raw_tmdb_movie rm
              ON rm.tmdb_id::text = sm.source_id::text
            WHERE sm.content_id = {content_expr}
              AND sm.source_name = 'tmdb_movie'
        ) DESC NULLS LAST,
        (
            SELECT MAX(
                (rm.raw_payload::jsonb ->> 'popularity')::numeric
            )
            FROM public.content_source_map sm
            JOIN public.raw_tmdb_movie rm
              ON rm.tmdb_id::text = sm.source_id::text
            WHERE sm.content_id = {content_expr}
              AND sm.source_name = 'tmdb_movie'
        ) DESC NULLS LAST,
    """
