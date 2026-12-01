"""Service settings; no database connection or environment loading at import."""
from pathlib import Path
from dataclasses import dataclass
import os

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MAX_HOPS = 3
FINAL_LIMIT = 5
PROVIDER_LIMIT = 30
LOCAL_DB = 'content_exploration_shared_20261128'

@dataclass(frozen=True)
class DatabaseConfig:
    dsn: str
    database: str

    @classmethod
    def from_env(cls):
        from dotenv import load_dotenv
        from psycopg.conninfo import make_conninfo, conninfo_to_dict
        load_dotenv(PROJECT_ROOT / '.env')
        url = os.environ.get('DATABASE_URL')
        db = os.environ.get('INTEGRATED_DATABASE_NAME')
        if not url or db != LOCAL_DB:
            raise RuntimeError('Missing DATABASE_URL or unexpected integrated database')
        opts = {'dbname': db, 'connect_timeout': 8}
        if conninfo_to_dict(url).get('host') == 'localhost':
            opts['host'] = '127.0.0.1'
        return cls(make_conninfo(url, **opts), db)
