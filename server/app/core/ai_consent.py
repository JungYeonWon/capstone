"""Request-local, single-call authorization for the exact external AI payload."""
from contextvars import ContextVar
from hashlib import sha256
from hmac import compare_digest

from fastapi import HTTPException

approved_payload = ContextVar('approved_ai_payload', default=None)


def authorize_payload(payload: str):
    approved_payload.set(sha256(payload.encode('utf-8')).hexdigest())


def consume_payload(payload: str):
    expected = approved_payload.get()
    approved_payload.set(None)
    actual = sha256(payload.encode('utf-8')).hexdigest()
    if expected is None or not compare_digest(expected, actual):
        raise HTTPException(403, '외부 AI에 전송할 내용을 다시 확인하고 동의하세요.')
