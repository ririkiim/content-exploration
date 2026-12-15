# Repository-wide paths: ROOT is the repo root and DATA_DIR holds all generated data (git-ignored).
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
B03_DIR = DATA_DIR / "enrichment/enrichment_v2/b03_incremental"
TOPIC_PRIORITY_DIR = DATA_DIR / "topic_priority"
