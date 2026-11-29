
"""
Configuration for RAG explanation generation.
"""

import os

from pathlib import Path
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parents[1]

load_dotenv(PROJECT_ROOT / ".env")


# =========================================================
# API configuration
# =========================================================

API_URL = (
    "https://factchat-cloud.mindlogic.ai/v1/gateway/"
    "chatbots/54857/chat/completions"
)

MODEL_NAME = os.getenv("SOMSOM_MODEL_NAME")

API_TIMEOUT_SECONDS = 30.0


def get_api_key():

    api_key = os.getenv("SOMSOM_API_KEY", "").strip()

    if not api_key:
        raise RuntimeError(
            "SOMSOM_API_KEY is not configured"
        )

    return api_key


# =========================================================
# Generation configuration
# =========================================================

PROMPT_VERSION = "rag-explanation-v2"

GENERATOR_VERSION = "rag-generator-v3"

MAX_EXPLANATION_CHARS = 200

MAX_RESPONSE_CHARS = 20000

MAX_CANDIDATES = 5
