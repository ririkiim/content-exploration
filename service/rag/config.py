
"""
Configuration for RAG explanation generation.
"""

import os

from pathlib import Path
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[2]

load_dotenv(PROJECT_ROOT / ".env")


# =========================================================
# API configuration
# =========================================================

BASE_URL = os.getenv("SOMSOM_BASE_URL", "").strip().rstrip("/")
API_URL = BASE_URL + "/chat/completions" if BASE_URL else ""

MODEL_NAME = (
    os.getenv("SOMSOM_LLM_MODEL") or os.getenv("SOMSOM_MODEL_NAME")
)

API_TIMEOUT_SECONDS = 30.0


def get_api_key():

    api_key = os.getenv("SOMSOM_API_KEY", "").strip()

    if not api_key:
        raise RuntimeError(
            "SOMSOM_API_KEY is not configured"
        )

    if not API_URL or not MODEL_NAME:
        raise RuntimeError("SOMSOM endpoint or model is not configured")

    return api_key


def llm_enabled():

    return os.getenv(
        "RAG_LLM_ENABLED",
        "false",
    ).strip().lower() in {
        "true",
        "1",
        "yes",
        "on",
    }
