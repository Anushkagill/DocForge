"""Authentication API endpoints: registration, login, refresh, logout, Google OAuth, and profile."""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import uuid4

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from docforge.adapters.db.repositories import RefreshTokenRepository, UserRepository
from docforge.api.csrf import generate_csrf_token
from docforge.api.dependencies import (
    get_current_user,
    get_db_session,
    get_oauth_provider,
    get_password_hasher,
    get_rate_limiter,
    get_token_handler,
)
from docforge.api.v1.schemas import (
    GoogleAuthUrlResponse,
    LoginRequest,
    MessageResponse,
    RegisterRequest,
    UserResponse,
)
from docforge.config.settings import Settings, get_settings
from docforge.domain.interfaces import (
    InvalidTokenError,
    OAuthProviderInterface,
    OAuthValidationError,
    PasswordHasherInterface,
    RateLimiterInterface,
    TokenExpiredError,
    TokenHandlerInterface,
    TokenReusedError,
    UserAlreadyExistsError,
    UserInactiveError,
)
from docforge.domain.models import User

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE_PATH = "/api/v1/auth"


def set_auth_cookies(
    response: Response,
    access_token: str,
    refresh_token: str,
    csrf_token: str,
    settings: Settings,
) -> None:
    """Set access_token, refresh_token, and csrf_token cookies according to security configuration."""
    response.set_cookie(
        key="access_token",
        value=access_token,
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        domain=settings.COOKIE_DOMAIN,
        path="/",
    )
    response.set_cookie(
        key="refresh_token",
        value=refresh_token,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        domain=settings.COOKIE_DOMAIN,
        path=REFRESH_COOKIE_PATH,
    )
    response.set_cookie(
        key="csrf_token",
        value=csrf_token,
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        httponly=False,  # Readable by frontend client to populate X-CSRF-Token header
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        domain=settings.COOKIE_DOMAIN,
        path="/",
    )


def clear_auth_cookies(response: Response, settings: Settings) -> None:
    """Clear access_token, refresh_token, and csrf_token cookies with matching path/domain attributes."""
    response.delete_cookie(
        key="access_token",
        path="/",
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )
    response.delete_cookie(
        key="refresh_token",
        path=REFRESH_COOKIE_PATH,
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )
    response.delete_cookie(
        key="csrf_token",
        path="/",
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )


def _get_client_ip(request: Request) -> str:
    """Resolve client IP address for rate-limiting."""
    if request.client and request.client.host:
        return request.client.host
    return "127.0.0.1"


@router.post("/register", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    hasher: Annotated[PasswordHasherInterface, Depends(get_password_hasher)],
    token_handler: Annotated[TokenHandlerInterface, Depends(get_token_handler)],
    rate_limiter: Annotated[RateLimiterInterface, Depends(get_rate_limiter)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserResponse:
    """Register a new user account with email and password."""
    client_ip = _get_client_ip(request)
    allowed = await rate_limiter.check_and_increment(
        key=f"rate:auth:register:{client_ip}",
        max_requests=settings.AUTH_RATE_LIMIT_REGISTRATION_MAX,
        window_seconds=settings.AUTH_RATE_LIMIT_REGISTRATION_WINDOW_SECONDS,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Registration rate limit exceeded. Please try again later.",
        )

    user_repo = UserRepository(session)
    refresh_repo = RefreshTokenRepository(session)

    password_hash = hasher.hash(body.password)
    try:
        user = await user_repo.create_user(email=body.email, password_hash=password_hash)
    except UserAlreadyExistsError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email address already exists.",
        ) from e

    # Issue 384-bit opaque refresh token
    raw_refresh = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw_refresh.encode("utf-8")).hexdigest()
    family_id = uuid4()
    expires_at = datetime.now(UTC) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)

    await refresh_repo.create_session(
        user_id=user.id,
        token_hash=token_hash,
        family_id=family_id,
        expires_at=expires_at,
    )

    access_token = token_handler.create_access_token(user_id=user.id, email=user.email)
    csrf_token = generate_csrf_token(settings.CSRF_SECRET_KEY)

    await session.commit()
    set_auth_cookies(response, access_token, raw_refresh, csrf_token, settings)

    return UserResponse(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        created_at=user.created_at,
    )


@router.post("/login", response_model=UserResponse)
async def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    hasher: Annotated[PasswordHasherInterface, Depends(get_password_hasher)],
    token_handler: Annotated[TokenHandlerInterface, Depends(get_token_handler)],
    rate_limiter: Annotated[RateLimiterInterface, Depends(get_rate_limiter)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserResponse:
    """Authenticate with email and password, issuing access and refresh cookies."""
    client_ip = _get_client_ip(request)
    allowed = await rate_limiter.check_and_increment(
        key=f"rate:auth:login:{client_ip}",
        max_requests=settings.AUTH_RATE_LIMIT_LOGIN_MAX,
        window_seconds=settings.AUTH_RATE_LIMIT_LOGIN_WINDOW_SECONDS,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many login attempts. Please try again later.",
        )

    user_repo = UserRepository(session)
    refresh_repo = RefreshTokenRepository(session)

    user = await user_repo.get_by_email(body.email)
    if not user or not user.password_hash or not hasher.verify(body.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive or suspended.",
        )

    # Issue 384-bit opaque refresh token
    raw_refresh = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw_refresh.encode("utf-8")).hexdigest()
    family_id = uuid4()
    expires_at = datetime.now(UTC) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)

    await refresh_repo.create_session(
        user_id=user.id,
        token_hash=token_hash,
        family_id=family_id,
        expires_at=expires_at,
    )

    access_token = token_handler.create_access_token(user_id=user.id, email=user.email)
    csrf_token = generate_csrf_token(settings.CSRF_SECRET_KEY)

    await session.commit()
    set_auth_cookies(response, access_token, raw_refresh, csrf_token, settings)

    return UserResponse(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        created_at=user.created_at,
    )


@router.post("/refresh", response_model=UserResponse)
async def refresh_tokens(
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    token_handler: Annotated[TokenHandlerInterface, Depends(get_token_handler)],
    rate_limiter: Annotated[RateLimiterInterface, Depends(get_rate_limiter)],
    settings: Annotated[Settings, Depends(get_settings)],
    refresh_token: Annotated[str | None, Cookie()] = None,
) -> UserResponse:
    """Atomically rotate refresh token within its family, issuing a new access token and refresh token."""
    client_ip = _get_client_ip(request)
    allowed = await rate_limiter.check_and_increment(
        key=f"rate:auth:refresh:{client_ip}",
        max_requests=settings.AUTH_RATE_LIMIT_REFRESH_MAX,
        window_seconds=settings.AUTH_RATE_LIMIT_REFRESH_WINDOW_SECONDS,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many refresh attempts. Please try again later.",
        )

    if not refresh_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing refresh token.",
        )

    old_token_hash = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
    new_raw_refresh = secrets.token_urlsafe(48)
    new_token_hash = hashlib.sha256(new_raw_refresh.encode("utf-8")).hexdigest()
    new_expires_at = datetime.now(UTC) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)

    refresh_repo = RefreshTokenRepository(session)
    try:
        user, _ = await refresh_repo.rotate_token(
            token_hash=old_token_hash,
            new_token_hash=new_token_hash,
            new_expires_at=new_expires_at,
        )
    except TokenReusedError as e:
        clear_auth_cookies(response, settings)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token reuse detected. All sessions in this family have been revoked.",
        ) from e
    except (TokenExpiredError, InvalidTokenError) as e:
        clear_auth_cookies(response, settings)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token.",
        ) from e
    except UserInactiveError as e:
        clear_auth_cookies(response, settings)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive or suspended.",
        ) from e

    access_token = token_handler.create_access_token(user_id=user.id, email=user.email)
    csrf_token = generate_csrf_token(settings.CSRF_SECRET_KEY)

    await session.commit()
    set_auth_cookies(response, access_token, new_raw_refresh, csrf_token, settings)

    return UserResponse(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        created_at=user.created_at,
    )


@router.post("/logout", response_model=MessageResponse)
async def logout(
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    refresh_token: Annotated[str | None, Cookie()] = None,
) -> MessageResponse:
    """Revoke the current refresh token session and clear auth cookies."""
    if refresh_token:
        token_hash = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
        refresh_repo = RefreshTokenRepository(session)
        await refresh_repo.revoke_session(token_hash)
        await session.commit()

    clear_auth_cookies(response, settings)
    return MessageResponse(message="Logged out successfully.")


@router.get("/google/authorize", response_model=GoogleAuthUrlResponse)
async def google_authorize(
    request: Request,
    response: Response,
    oauth_provider: Annotated[OAuthProviderInterface, Depends(get_oauth_provider)],
    rate_limiter: Annotated[RateLimiterInterface, Depends(get_rate_limiter)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> GoogleAuthUrlResponse:
    """Generate Google OAuth 2.0 authorization URL with PKCE security parameters."""
    client_ip = _get_client_ip(request)
    allowed = await rate_limiter.check_and_increment(
        key=f"rate:auth:google:{client_ip}",
        max_requests=settings.AUTH_RATE_LIMIT_GOOGLE_MAX,
        window_seconds=settings.AUTH_RATE_LIMIT_GOOGLE_WINDOW_SECONDS,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many Google authorization attempts. Please try again later.",
        )

    auth_url, state, nonce, verifier = oauth_provider.generate_authorization_url()

    # Store signed state payload in short-lived HttpOnly cookie: {state}:{nonce}:{verifier}.{signature}
    raw_payload = f"{state}:{nonce}:{verifier}"
    sig = hmac.new(
        settings.JWT_SECRET_KEY.encode("utf-8"), raw_payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    cookie_val = f"{raw_payload}.{sig}"

    response.set_cookie(
        key="oauth_state",
        value=cookie_val,
        max_age=600,  # 10 minutes
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
        domain=settings.COOKIE_DOMAIN,
        path=REFRESH_COOKIE_PATH,
    )

    return GoogleAuthUrlResponse(auth_url=auth_url)


@router.get("/google/callback", response_model=UserResponse)
async def google_callback(
    code: Annotated[str, Query()],
    state: Annotated[str, Query()],
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db_session)],
    oauth_provider: Annotated[OAuthProviderInterface, Depends(get_oauth_provider)],
    token_handler: Annotated[TokenHandlerInterface, Depends(get_token_handler)],
    settings: Annotated[Settings, Depends(get_settings)],
    oauth_state: Annotated[str | None, Cookie()] = None,
) -> UserResponse:
    """Handle Google OAuth 2.0 authorization code return, verifying PKCE and ID token claims."""
    if not oauth_state or "." not in oauth_state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing or invalid OAuth state cookie.",
        )

    raw_payload, sig = oauth_state.split(".", 1)
    expected_sig = hmac.new(
        settings.JWT_SECRET_KEY.encode("utf-8"),
        raw_payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(sig, expected_sig):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tampered OAuth state signature.",
        )

    parts = raw_payload.split(":")
    if len(parts) != 3:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed OAuth state payload.",
        )

    expected_state, expected_nonce, code_verifier = parts
    if not hmac.compare_digest(state, expected_state):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state mismatch.",
        )

    try:
        email, provider_user_id = await oauth_provider.verify_callback(
            code=code,
            code_verifier=code_verifier,
            expected_nonce=expected_nonce,
        )
    except OAuthValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Google OIDC validation failed: {e}",
        ) from e

    user_repo = UserRepository(session)
    refresh_repo = RefreshTokenRepository(session)

    # 1. Check if user already linked via Google OAuth
    user = await user_repo.get_by_oauth(provider="google", provider_user_id=provider_user_id)
    if not user:
        # 2. Check if user exists with matching email
        user = await user_repo.get_by_email(email)
        if not user:
            # Create new user without password
            user = await user_repo.create_user(email=email, password_hash=None)
        # Link Google OAuth identity
        await user_repo.link_oauth_identity(
            user_id=user.id,
            provider="google",
            provider_user_id=provider_user_id,
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive or suspended.",
        )

    # Issue refresh session
    raw_refresh = secrets.token_urlsafe(48)
    token_hash = hashlib.sha256(raw_refresh.encode("utf-8")).hexdigest()
    family_id = uuid4()
    expires_at = datetime.now(UTC) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)

    await refresh_repo.create_session(
        user_id=user.id,
        token_hash=token_hash,
        family_id=family_id,
        expires_at=expires_at,
    )

    access_token = token_handler.create_access_token(user_id=user.id, email=user.email)
    csrf_token = generate_csrf_token(settings.CSRF_SECRET_KEY)

    await session.commit()

    # Clear oauth_state cookie and set auth cookies
    response.delete_cookie(
        key="oauth_state",
        path=REFRESH_COOKIE_PATH,
        domain=settings.COOKIE_DOMAIN,
        secure=settings.COOKIE_SECURE,
        samesite=settings.COOKIE_SAMESITE,
    )
    set_auth_cookies(response, access_token, raw_refresh, csrf_token, settings)

    return UserResponse(
        id=user.id,
        email=user.email,
        is_active=user.is_active,
        created_at=user.created_at,
    )


@router.get("/me", response_model=UserResponse)
async def get_me(current_user: Annotated[User, Depends(get_current_user)]) -> UserResponse:
    """Retrieve profile of the currently authenticated user."""
    return UserResponse(
        id=current_user.id,
        email=current_user.email,
        is_active=current_user.is_active,
        created_at=current_user.created_at,
    )
