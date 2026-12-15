# Database connection pools for the read and write service accounts.

import os
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from service.personalization.db import database_url


def verify_database(conn):
    row = conn.execute('SELECT current_database() AS database').fetchone()
    if row['database'] != os.environ['INTEGRATED_DATABASE_NAME']:
        raise RuntimeError('Unexpected database')
    conn.execute('SELECT content_id FROM service_api_v1.content LIMIT 0')
    return row['database']


def create_pool():
    return ConnectionPool(conninfo=database_url(role="read"), min_size=1, max_size=4,
                          timeout=10, open=False,
                          kwargs={'row_factory': dict_row, 'autocommit': True})
