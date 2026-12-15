# OpenAI-compatible client used by the topic v3.2 pilot runner in API mode (OPENAI_API_KEY, OPENAI_MODEL).
import os

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

MODEL_NAME = os.getenv("OPENAI_MODEL", "gpt-5.6")


def get_client():
    return OpenAI(api_key=os.environ["OPENAI_API_KEY"], timeout=120.0, max_retries=2)
