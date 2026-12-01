
import base64
import hashlib
import hmac
import os
import secrets
from fastapi import Request, Response, HTTPException


def validate_xsrf_secret():
    secret = os.getenv("CSRF_SECRET", "")
    if len(secret.encode("utf-8")) < 32:
        raise RuntimeError("CSRF_SECRET must contain at least 32 bytes of random data.")


def _secret_bytes():
    validate_xsrf_secret()
    return os.environ["CSRF_SECRET"].encode("utf-8")


def _signature(nonce: str) -> str:
    digest = hmac.new(_secret_bytes(), nonce.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def generate_xsrf_token():
    """Generate a signed double-submit token that cannot be forged by setting a cookie."""
    nonce = secrets.token_urlsafe(32)
    return f"{nonce}.{_signature(nonce)}"


def is_valid_xsrf_token(token: str) -> bool:
    if not isinstance(token, str) or len(token) > 128 or token.count(".") != 1:
        return False
    nonce, supplied_signature = token.split(".", 1)
    if not nonce or not supplied_signature:
        return False
    try:
        expected_signature = _signature(nonce)
    except (UnicodeEncodeError, RuntimeError):
        return False
    return secrets.compare_digest(supplied_signature, expected_signature)


def set_xsrf_cookie(response: Response, token: str):
    """Store the XSRF token in a cookie accessible to JavaScript."""
    response.set_cookie(
        key="xsrf_token",
        value=token,
        httponly=False,
        secure=os.getenv("COOKIE_SECURE", "false").strip().lower() in {"1", "true", "yes"},
        samesite="lax",
        max_age=3600,
        path="/"
    )


def verify_xsrf_token(request: Request):
    """Verify that the request's header matches its XSRF cookie."""
    cookie_token = request.cookies.get("xsrf_token")
    header_token = request.headers.get("X-XSRF-Token")

    if not cookie_token or not header_token:
        raise HTTPException(
            status_code=403,
            detail="Missing XSRF token"
        )

    if not isinstance(cookie_token, str) or not isinstance(header_token, str):
        raise HTTPException(status_code=403, detail="Invalid XSRF token")
    if not secrets.compare_digest(cookie_token.encode("utf-8"), header_token.encode("utf-8")):
        raise HTTPException(
            status_code=403,
            detail="Invalid XSRF token"
        )

    if not is_valid_xsrf_token(cookie_token):
        raise HTTPException(
            status_code=403,
            detail="Invalid XSRF token"
        )
