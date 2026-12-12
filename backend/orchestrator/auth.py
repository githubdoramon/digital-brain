"""Authentication middleware for Google OAuth JWT validation."""

import os
import time

from fastapi import Header, HTTPException, Request, status
from google.oauth2 import id_token
from starlette.concurrency import run_in_threadpool

import personal_accounts
from google_token_transport import certificate_request
from graph_request_context import request_viewer
from observability.logger import get_runtime_logger

logger = get_runtime_logger(__name__)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


DEV_BYPASS_AUTH = _env_flag("DEV_BYPASS_AUTH")
DEV_USER_EMAIL = os.environ.get("DEV_USER_EMAIL", "").strip()


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def get_google_client_ids() -> list[str]:
    return list(dict.fromkeys(_split_csv(os.environ.get("GOOGLE_CLIENT_IDS", ""))))


GOOGLE_CLIENT_IDS = [] if DEV_BYPASS_AUTH else get_google_client_ids()
if not GOOGLE_CLIENT_IDS and not DEV_BYPASS_AUTH:
    raise ValueError("GOOGLE_CLIENT_IDS is not set")
if DEV_BYPASS_AUTH and not DEV_USER_EMAIL:
    raise ValueError("DEV_USER_EMAIL is required when DEV_BYPASS_AUTH is enabled")


def get_allowed_users() -> set[str]:
    """Get the required set of allowed user emails."""
    allowlist = os.environ.get("ALLOWED_USERS", "").strip()
    if not allowlist:
        raise ValueError(
            "ALLOWED_USERS must be configured and non-empty unless DEV_BYPASS_AUTH is enabled"
        )
    users = {email.strip() for email in allowlist.split(",") if email.strip()}
    if not users:
        raise ValueError("ALLOWED_USERS must contain at least one email address")
    return users


ALLOWED_USERS = set() if DEV_BYPASS_AUTH else get_allowed_users()
ORCHESTRATOR_API_KEY = os.environ.get("ORCHESTRATOR_API_KEY")


def require_service_api_key(
    x_service_api_key: str = Header(default="", alias="x-service-api-key"),
) -> None:
    """Validate internal service API key for service-to-service endpoints."""
    if not ORCHESTRATOR_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Service API key is not configured",
        )
    if x_service_api_key != ORCHESTRATOR_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid service API key",
        )


def verify_google_token(token: str) -> dict:
    """
    Verify Google ID token and return user info.

    Args:
        token: Google ID token from frontend

    Returns:
        dict with user info (email, name, etc.)

    Raises:
        HTTPException: If token is invalid or expired
    """
    try:
        last_error: ValueError | None = None
        request = certificate_request
        for client_id in GOOGLE_CLIENT_IDS:
            try:
                # Verify the token
                idinfo = id_token.verify_oauth2_token(token, request, client_id)
                # Token is valid, return user info
                return idinfo
            except ValueError as e:
                last_error = e

        raise last_error or ValueError("No Google OAuth client IDs configured")
    except Exception as exc:
        logger.warning(
            "Google ID token verification failed", extra={"error_type": type(exc).__name__}
        )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid Google ID token") from None


def check_user_allowed(email: str) -> None:
    """
    Check if user email is in allowlist.

    Args:
        email: User's email address

    Raises:
        HTTPException: If user is not allowed
    """
    if email not in ALLOWED_USERS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied. Your account is not authorized.",
        )


def verified_identity(claims: dict) -> tuple[str, str, str, int]:
    issuer = claims.get("iss")
    subject = claims.get("sub")
    email = claims.get("email")
    issued = claims.get("iat")
    if (
        issuer not in ("accounts.google.com", personal_accounts.GOOGLE_ISSUER)
        or not isinstance(subject, str)
        or not 1 <= len(subject) <= 255
        or not subject.isascii()
        or not subject.strip()
        or not isinstance(email, str)
        or not email
        or (claims.get("email_verified") is not True and claims.get("email_verified") != "true")
        or type(issued) is not int
    ):
        raise HTTPException(401, "Google identity or verified email missing")
    check_user_allowed(email)
    return personal_accounts.GOOGLE_ISSUER, subject, email, issued


def resolve_user(claims: dict, identity) -> dict:
    try:
        account_id, namespace = personal_accounts.resolve(*identity)
    except personal_accounts.AccountConflict as exc:
        raise HTTPException(403, str(exc)) from exc
    return {**claims, "account_id": account_id, "storage_namespace": namespace}


def allowed_account_ids():
    if DEV_BYPASS_AUTH:
        return personal_accounts.active_accounts([DEV_USER_EMAIL], personal_accounts.DEV_ISSUER)
    return personal_accounts.active_accounts(ALLOWED_USERS)


async def _current_user(authorization: str | None) -> dict:
    """
    FastAPI dependency to get and validate current user from JWT.

    Args:
        authorization: Authorization header with Bearer token

    Returns:
        dict with user info

    Raises:
        HTTPException: If token is missing, invalid, or user not allowed
    """
    if DEV_BYPASS_AUTH:
        claims = {"email": DEV_USER_EMAIL, "name": DEV_USER_EMAIL.split("@")[0]}
        return await run_in_threadpool(
            resolve_user,
            claims,
            (personal_accounts.DEV_ISSUER, "local", DEV_USER_EMAIL, int(time.time())),
        )

    if not authorization:
        logger.warning("Missing authorization header")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Extract token from "Bearer <token>"
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        logger.warning("Invalid authorization header format")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization header format. Expected: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = parts[1]

    # Verify token and get user info
    user_info = await run_in_threadpool(verify_google_token, token)

    return await run_in_threadpool(resolve_user, user_info, verified_identity(user_info))


async def get_current_user(
    authorization: str | None = Header(None),
    request: Request = None,
) -> dict:
    started = time.perf_counter()
    try:
        user = await _current_user(authorization)
        if request is not None:
            request_viewer.set(user["account_id"])
        return user
    finally:
        if request is not None:
            request.state.auth_duration_ms = round((time.perf_counter() - started) * 1000, 2)
