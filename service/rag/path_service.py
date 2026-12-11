"""Selected-path generation, TTL/LRU cache and per-process single flight.
No DB access. Never substitute a rule-based explanation on failure.
"""
from concurrent.futures import Future, TimeoutError as FutureTimeout
from copy import deepcopy
from hashlib import sha256
from threading import Lock
from time import perf_counter
import httpx
from service.rag import path_generator as generator
from service.rag.config import API_URL, MODEL_NAME, get_api_key
from service.rag.text_utils import serialize_context
from service.rag.personalization_context import build_personalization_context
from service.rag.cache import ExplanationCache
from service.rag.llm_client import CallBudgetError


class GenerationUnavailable(Exception):
    def __init__(self, code, status):
        super().__init__(code)
        self.code, self.status = code, status


class PathExplanationService:
    def __init__(self, *, cache=None, max_inflight=8, wait_seconds=35):
        if max_inflight < 1 or wait_seconds <= 0:
            raise ValueError('Invalid generation limits')
        self.cache = cache if cache is not None else ExplanationCache()
        self.max_inflight = max_inflight
        self.wait_seconds = wait_seconds
        self.lock = Lock()
        self.inflight = {}

    def explain(self, bundle, *, profile=None, client=None):
        started = perf_counter()
        personal = build_personalization_context(profile)
        prompt = generator.build_prompt(bundle, personal)
        # Include actual prompt hash, even if a developer forgets to bump version.
        key = sha256(serialize_context([bundle['context_hash'], bundle['provenance_hash'],
            personal['personalization_context_hash'], generator.PROMPT_VERSION,
            API_URL, MODEL_NAME, sha256(prompt.encode('utf-8')).hexdigest()]).encode()).hexdigest()
        with self.lock:
            cached = self.cache.get(key)
            if cached is not None:
                return self._response(cached, 'hit', 0, started)
            future = self.inflight.get(key)
            leader = future is None
            if leader:
                if len(self.inflight) >= self.max_inflight:
                    raise GenerationUnavailable('generation_busy', 503)
                future = Future()
                self.inflight[key] = future
        if not leader:
            try:
                result = future.result(timeout=self.wait_seconds)
            except FutureTimeout:
                raise GenerationUnavailable('generation_wait_timeout', 504) from None
            return self._response(result, 'shared', 0, started)
        try:
            result = self._generate(bundle, personal, prompt, client)
            with self.lock:
                self.cache.put(key, result)
                future.set_result(result)
            return self._response(result, 'miss', 1, started)
        except BaseException as exc:
            future.set_exception(exc)
            raise
        finally:
            with self.lock:
                self.inflight.pop(key, None)

    @staticmethod
    def _generate(bundle, personal, prompt, client):
        try:
            api_key = get_api_key()
        except RuntimeError:
            raise GenerationUnavailable('generation_not_configured', 503) from None
        started = perf_counter()
        try:
            if client is None:
                with httpx.Client() as owned:
                    answer, model, usage = generator.request_model(owned, prompt, api_key)
            else:
                answer, model, usage = generator.request_model(client, prompt, api_key)
            explanation = generator.validate_answer(answer, bundle, personal)
        except CallBudgetError as exc:
            raise GenerationUnavailable(exc.code, 429 if exc.code == "generation_budget_exhausted" else 503) from None
        except httpx.TimeoutException:
            raise GenerationUnavailable('generation_timeout', 504) from None
        except (httpx.HTTPStatusError, httpx.RequestError):
            raise GenerationUnavailable('generation_upstream_error', 502) from None
        except generator.ResponseValidationError:
            raise GenerationUnavailable('invalid_model_response', 502) from None
        return {'prompt_version': generator.PROMPT_VERSION, 'context_hash': bundle['context_hash'],
                'provenance_hash': bundle['provenance_hash'],
                'personalization_context_hash': personal['personalization_context_hash'],
                'generation_source': 'llm', 'model': model, 'explanation': explanation,
                'original_generation_metrics': {'api_elapsed_seconds': round(perf_counter()-started,6),
                    'prompt_chars': len(prompt), 'usage': usage}}

    @staticmethod
    def _response(result, cache_status, calls, started):
        response = deepcopy(result)
        response['cache_status'] = cache_status
        response['metrics'] = {'api_calls': calls, 'elapsed_seconds': round(perf_counter()-started,6)}
        return response
