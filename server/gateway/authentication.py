"""Google user authentication. Cloud IAM tokens are not application sessions."""
from dataclasses import dataclass
from functools import lru_cache
import os
from typing import Optional

import cachecontrol
from fastapi import HTTPException
from google.auth import exceptions as google_auth_exceptions
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2 import id_token
import requests


@dataclass(frozen=True)
class Principal:
    user_id: str
    email: Optional[str] = None
    name: Optional[str] = None


def _configuration() -> tuple[str, str]:
    mode = os.environ.get("AUTH_MODE", "google")
    audience = os.environ.get("GOOGLE_WEB_CLIENT_ID", "").strip()
    if mode == "development" and not os.environ.get("K_SERVICE"):
        return mode, ""
    if mode != "google" or not audience.endswith(".apps.googleusercontent.com"):
        raise HTTPException(503, "User authentication is not configured")
    return mode, audience


class _BoundedGoogleRequest(GoogleRequest):
    def __call__(self, url, method="GET", body=None, headers=None, timeout=5, **kwargs):
        return super().__call__(url, method, body, headers, timeout=min(timeout, 5), **kwargs)


@lru_cache(maxsize=1)
def _google_request():
    return _BoundedGoogleRequest(session=cachecontrol.CacheControl(requests.Session()))


def authenticate(authorization: Optional[str]) -> Principal:
    mode, audience = _configuration()
    if mode == "development":
        return Principal("local-development")
    unauthorized = HTTPException(401, "Sign in with Google to continue", headers={"WWW-Authenticate": "Bearer"})
    if not authorization:
        raise unauthorized
    scheme, separator, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not separator or not token or len(token) > 16_384 or " " in token:
        raise unauthorized
    try:
        claims = id_token.verify_oauth2_token(token, _google_request(), audience=audience)
    except google_auth_exceptions.TransportError:
        raise HTTPException(503, "Sign-in verification is temporarily unavailable") from None
    except (ValueError, google_auth_exceptions.GoogleAuthError):
        raise unauthorized from None
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
        raise unauthorized
    return Principal(subject, claims.get("email"), claims.get("name"))


def require_admin(principal: Principal) -> None:
    mode, _ = _configuration()
    if mode == "development":
        return
    administrators = {value.strip() for value in os.environ.get("AUTH_ADMIN_SUBJECTS", "").split(",") if value.strip()}
    if principal.user_id not in administrators:
        raise HTTPException(403, "Administrator access required")
