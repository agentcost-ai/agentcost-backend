# AgentCost Backend - Authentication Routes - API endpoints for user authentication, registration, and session management.

import time
from collections import defaultdict
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from typing import Optional, Annotated

from ..database import get_db
from ..models.auth_schemas import (
    UserRegister, UserLogin, UserResponse, TokenResponse, RegisterResponse,
    DefaultProjectInfo,
    PasswordChangeRequest, PasswordResetRequest, PasswordResetConfirm,
    EmailVerificationRequest, ResendVerificationRequest,
    SessionListResponse, SessionInfo, ProfileUpdate,
    RefreshTokenRequest, PolicyCheckResponse, PolicyConsentInput,
    GoogleAuthRequest, GitHubAuthRequest
)
from ..services.auth_service import AuthService, verify_google_id_token, exchange_github_code
from ..services.email_service import send_verification_email, send_password_reset_email, send_welcome_email
from ..services.event_service import ProjectService
from ..services.member_service import MemberService
from ..models.user_models import User
from ..models.db_models import UserMilestone
from ..config import get_settings
from ..utils.auth import get_required_user
from ..utils.rate_limiter import _client_ip


router = APIRouter(prefix="/v1/auth", tags=["Authentication"])

# Security scheme for JWT bearer token
security = HTTPBearer(auto_error=False)

# Per-identity limits for sensitive auth endpoints. These sit on top of the
# global per-IP middleware limit, which is sized for normal API traffic and is
# far too loose to stop password guessing or using us to mail-bomb an address.
#
# In-memory, like RateLimiter's default backend: with several workers each
# keeps its own counts, so the effective limit is N x the figures below.
_reset_attempts: dict[str, list[float]] = defaultdict(list)
_RESET_MAX_ATTEMPTS = 3
_RESET_WINDOW_SECONDS = 3600  # 1 hour

# Verification mail: same budget as password reset, per address.
_VERIFY_MAX_ATTEMPTS = 3
_VERIFY_WINDOW_SECONDS = 3600

# Failed logins per address. Generous enough for a person who mistypes,
# tight enough that guessing a password from one address list is hopeless.
_LOGIN_MAX_FAILURES = 10
_LOGIN_WINDOW_SECONDS = 900  # 15 minutes

# New accounts per client IP. Leaves room for a team signing up from one
# office network; stops scripted bulk registration.
_REGISTER_MAX_PER_IP = 10
_REGISTER_WINDOW_SECONDS = 3600


def _recent(key: str, window: float, now: float) -> list[float]:
    """Attempts for key still inside the window; forgets the key when none are."""
    attempts = [t for t in _reset_attempts.get(key, ()) if now - t < window]
    if attempts:
        _reset_attempts[key] = attempts
    else:
        _reset_attempts.pop(key, None)
    return attempts


def _check_rate_limit(
    key: str,
    max_attempts: int = _RESET_MAX_ATTEMPTS,
    window: float = _RESET_WINDOW_SECONDS,
) -> None:
    """Raise 429 if key has exceeded rate limit within the window, else count this attempt."""
    now = time.monotonic()
    if len(_recent(key, window, now)) >= max_attempts:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please try again later.",
        )
    _reset_attempts[key].append(now)


def _login_key(email: str) -> str:
    return f"login:{email.lower().strip()}"


def _check_login_allowed(email: str) -> None:
    """Refuse further attempts on an address that has failed too often.

    Checked before the password is, so a locked address costs no hashing
    and reveals nothing about whether the password would have matched.
    """
    now = time.monotonic()
    if len(_recent(_login_key(email), _LOGIN_WINDOW_SECONDS, now)) >= _LOGIN_MAX_FAILURES:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed sign-in attempts. Please wait 15 minutes or reset your password.",
        )


def _record_login_failure(email: str) -> None:
    _reset_attempts[_login_key(email)].append(time.monotonic())


def _clear_login_failures(email: str) -> None:
    _reset_attempts.pop(_login_key(email), None)


# ============== Dependencies ==============

async def get_auth_service(db: AsyncSession = Depends(get_db)) -> AuthService:
    """Get auth service instance"""
    return AuthService(db)


def get_client_info(request: Request) -> tuple[Optional[str], Optional[str]]:
    """Extract device info and IP from request"""
    device_info = request.headers.get("User-Agent", "Unknown")
    
    # Try to get real IP from proxy headers
    ip_address = (
        request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or
        request.headers.get("X-Real-IP") or
        request.client.host if request.client else None
    )
    
    return device_info, ip_address


# ============== Registration ==============

@router.post("/register", response_model=RegisterResponse, status_code=status.HTTP_201_CREATED)
async def register(
    data: UserRegister,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Register a new user account.
    
    - **email**: Valid email address (must be unique)
    - **password**: Min 8 chars, must include uppercase, lowercase, and number
    - **name**: Optional display name
    - **accept_terms**: Must be true - explicit consent to Terms of Service
    - **accept_privacy**: Must be true - explicit consent to Privacy Policy
    - **terms_version**: Version of Terms being accepted (e.g., "1.0")
    - **privacy_version**: Version of Privacy Policy being accepted (e.g., "1.0")

    Legal consent is recorded with timestamp, IP address, and user agent for audit compliance.

    The user is logged in immediately: the response includes the same token payload
    as /login, plus a default project (API key shown ONCE) and whether the
    verification email was actually sent.
    """
    # Per-IP cap on new accounts. _client_ip, not get_client_info: the latter
    # trusts the caller-supplied left end of X-Forwarded-For, which would let a
    # script pick a fresh "IP" for every request.
    _check_rate_limit(
        f"register:{_client_ip(request)}",
        _REGISTER_MAX_PER_IP,
        _REGISTER_WINDOW_SECONDS,
    )

    # Extract client info for consent audit trail
    device_info, ip_address = get_client_info(request)
    
    try:
        user = await auth_service.create_user(
            data,
            ip_address=ip_address,
            user_agent=device_info
        )
        
        # Process any pending project invitations for this email
        member_service = MemberService(db)
        pending_count = await member_service.process_pending_invitations_for_user(user)
        if pending_count > 0:
            print(f"[AUTH] Processed {pending_count} pending invitation(s) for {user.email}")
        
        # Fire off verification email (non-blocking, won't fail registration if email fails)
        plaintext_token = getattr(user, '_plaintext_verification_token', None)
        email_sent = False
        if plaintext_token:
            email_sent = await send_verification_email(user.email, plaintext_token, user.name)
            if email_sent:
                # Track when verification email was sent
                user.email_verification_sent_at = datetime.now(timezone.utc)
                await db.flush()

        # Auto-create a default project so the user lands with a working API key.
        # Registration must still succeed if this fails.
        default_project = None
        try:
            project_service = ProjectService(db)
            project, plaintext_api_key = await project_service.create(
                name="My First Project",
                owner_id=user.id,
            )
            default_project = DefaultProjectInfo(
                id=project.id,
                name=project.name,
                api_key=plaintext_api_key,  # Show ONCE, then never again
            )
        except Exception as e:
            print(f"[AUTH] Default project creation failed for {user.email}: {e}")

        message = "Registration successful. Please check your email to verify your account."
        if pending_count > 0:
            message += f" You have {pending_count} pending project invitation(s) waiting for you."

        # Log the user in immediately (soft email verification): same token
        # payload as /login, so the frontend can go straight to the dashboard.
        tokens = await auth_service.login_user(
            user=user,
            remember_me=False,
            device_info=device_info,
            ip_address=ip_address,
        )

        return RegisterResponse(
            access_token=tokens.access_token,
            refresh_token=tokens.refresh_token,
            token_type=tokens.token_type,
            expires_in=tokens.expires_in,
            user=UserResponse(
                id=user.id,
                email=user.email,
                name=user.name,
                avatar_url=user.avatar_url,
                email_verified=user.email_verified,
                is_active=user.is_active,
                created_at=user.created_at,
                last_login_at=user.last_login_at,
                auth_provider=getattr(user, 'auth_provider', 'email'),
            ),
            message=message,
            verification_email_sent=email_sent,
            default_project=default_project,
        )
    
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )


# ============== Google OAuth ==============

@router.post("/google", response_model=TokenResponse)
async def google_auth(
    data: GoogleAuthRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticate or register with Google.
    
    Accepts a Google ID token (credential) from Google Identity Services.
    - If the user exists, signs them in.
    - If the user doesn't exist, creates a new account and signs them in.
    
    Google users get auto-verified email and no password is required.
    """
    settings = get_settings()
    
    if not settings.google_client_id:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="Google sign-in is not configured on this server",
        )
    
    # Verify the Google ID token
    google_info = verify_google_id_token(data.credential)
    
    if not google_info:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Google credentials. Please try again.",
        )
    
    device_info, ip_address = get_client_info(request)
    
    try:
        user, is_new_user = await auth_service.google_authenticate(
            google_id_info=google_info,
            terms_version=data.terms_version,
            privacy_version=data.privacy_version,
            ip_address=ip_address,
            user_agent=device_info,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )
    
    # Process pending invitations for new users
    if is_new_user:
        member_service = MemberService(db)
        pending_count = await member_service.process_pending_invitations_for_user(user)
        if pending_count > 0:
            print(f"[AUTH] Processed {pending_count} pending invitation(s) for {user.email}")
        
        # Send the welcome email (skip for superusers/admins)
        if user.user_number and not getattr(user, 'is_superuser', False):
            try:
                sent = await send_welcome_email(
                    email=user.email,
                    name=user.name,
                )
                if sent:
                    from sqlalchemy import update
                    await db.execute(
                        update(UserMilestone)
                        .where(
                            UserMilestone.user_id == user.id,
                            UserMilestone.milestone_type == "signup_position",
                        )
                        .values(notified=True)
                    )
                    await db.flush()
            except Exception:
                pass  # Don't fail auth if welcome email fails
    
    # First sign-in gets a default project, same as email registration.
    # Auth must still succeed if this fails.
    default_project = None
    if is_new_user:
        try:
            project_service = ProjectService(db)
            project, plaintext_api_key = await project_service.create(
                name="My First Project",
                owner_id=user.id,
            )
            default_project = DefaultProjectInfo(
                id=project.id,
                name=project.name,
                api_key=plaintext_api_key,  # Show ONCE, then never again
            )
        except Exception as e:
            print(f"[AUTH] Default project creation failed for {user.email}: {e}")

    # Generate tokens and create session (same as regular login)
    token_response = await auth_service.login_user(
        user=user,
        remember_me=True,  # Google users get extended session by default
        device_info=device_info,
        ip_address=ip_address,
    )
    token_response.default_project = default_project
    return token_response


# ============== GitHub OAuth ==============

@router.post("/github", response_model=TokenResponse)
async def github_auth(
    data: GitHubAuthRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
    db: AsyncSession = Depends(get_db)
):
    """
    Authenticate or register with GitHub.

    Accepts the authorization code from GitHub's OAuth redirect.
    - If the user exists, signs them in.
    - If the user doesn't exist, creates a new account and signs them in.

    GitHub users get auto-verified email and no password is required.
    """
    settings = get_settings()

    if not settings.github_client_id or not settings.github_client_secret:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="GitHub sign-in is not configured on this server",
        )

    # Exchange the code for the user's verified GitHub profile
    github_info = await exchange_github_code(data.code)

    if not github_info:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="GitHub sign-in failed. Please try again.",
        )

    device_info, ip_address = get_client_info(request)

    try:
        user, is_new_user = await auth_service.github_authenticate(
            github_info=github_info,
            terms_version=data.terms_version,
            privacy_version=data.privacy_version,
            ip_address=ip_address,
            user_agent=device_info,
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    # Process pending invitations for new users
    if is_new_user:
        member_service = MemberService(db)
        pending_count = await member_service.process_pending_invitations_for_user(user)
        if pending_count > 0:
            print(f"[AUTH] Processed {pending_count} pending invitation(s) for {user.email}")

        # Send the welcome email (skip for superusers/admins)
        if user.user_number and not getattr(user, 'is_superuser', False):
            try:
                sent = await send_welcome_email(
                    email=user.email,
                    name=user.name,
                )
                if sent:
                    from sqlalchemy import update
                    await db.execute(
                        update(UserMilestone)
                        .where(
                            UserMilestone.user_id == user.id,
                            UserMilestone.milestone_type == "signup_position",
                        )
                        .values(notified=True)
                    )
                    await db.flush()
            except Exception:
                pass  # Don't fail auth if welcome email fails

    # First sign-in gets a default project, same as email registration.
    # Auth must still succeed if this fails.
    default_project = None
    if is_new_user:
        try:
            project_service = ProjectService(db)
            project, plaintext_api_key = await project_service.create(
                name="My First Project",
                owner_id=user.id,
            )
            default_project = DefaultProjectInfo(
                id=project.id,
                name=project.name,
                api_key=plaintext_api_key,  # Show ONCE, then never again
            )
        except Exception as e:
            print(f"[AUTH] Default project creation failed for {user.email}: {e}")

    # Generate tokens and create session (same as regular login)
    token_response = await auth_service.login_user(
        user=user,
        remember_me=True,  # OAuth users get extended session by default
        device_info=device_info,
        ip_address=ip_address,
    )
    token_response.default_project = default_project
    return token_response


# ============== Policy Consent ==============

@router.get("/policies/current")
async def get_current_policy_versions():
    """
    Get current policy versions.
    
    Use this to display correct versions to users during signup
    and to check if policies have been updated.
    """
    settings = get_settings()
    return {
        "terms_version": settings.terms_of_service_version,
        "privacy_version": settings.privacy_policy_version,
    }


@router.get("/policies/status", response_model=PolicyCheckResponse)
async def check_policy_status(
    user: User = Depends(get_required_user),
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Check if current user has accepted the latest policy versions.
    
    Returns status for both Terms of Service and Privacy Policy,
    including whether re-acceptance is required.
    """
    return await auth_service.get_policy_consent_status(user.id)


@router.post("/policies/accept", response_model=PolicyCheckResponse)
async def accept_policies(
    consents: list[PolicyConsentInput],
    request: Request,
    user: User = Depends(get_required_user),
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Accept updated policy versions.
    
    Use this when policies have been updated and user needs to re-accept.
    Records consent with timestamp, IP, and user agent for audit trail.
    """
    device_info, ip_address = get_client_info(request)
    
    for consent in consents:
        await auth_service.record_policy_consent(
            user_id=user.id,
            policy_type=consent.policy_type,
            policy_version=consent.policy_version,
            ip_address=ip_address,
            user_agent=device_info
        )
    
    return await auth_service.get_policy_consent_status(user.id)


# ============== Login ==============

@router.post("/login", response_model=TokenResponse)
async def login(
    data: UserLogin,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Authenticate user and get access token.
    
    - **email**: User's email address
    - **password**: User's password
    - **remember_me**: If true, session lasts 30 days instead of 7
    """
    _check_login_allowed(data.email)

    user = await auth_service.authenticate_user(data.email, data.password)
    
    if not user:
        _record_login_failure(data.email)
        # Check if this is a Google-only user trying to log in with password
        google_check = await auth_service.get_user_by_email(data.email)
        if google_check and google_check.auth_provider == "google" and not google_check.password_hash:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This account uses Google sign-in. Please use the 'Continue with Google' button.",
            )
        
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    _clear_login_failures(data.email)

    # Soft email verification: unverified users may log in and use the product.
    # The response includes user.email_verified so the frontend can show a
    # "verify your email" banner.
    device_info, ip_address = get_client_info(request)
    
    return await auth_service.login_user(
        user=user,
        remember_me=data.remember_me,
        device_info=device_info,
        ip_address=ip_address
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(
    data: RefreshTokenRequest,
    request: Request,
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Get a new access token using a refresh token.
    
    Use this when your access token expires.
    """
    device_info, ip_address = get_client_info(request)
    
    result = await auth_service.refresh_session(
        refresh_token=data.refresh_token,
        device_info=device_info,
        ip_address=ip_address
    )
    
    if not result:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    return result


# ============== Logout ==============

@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)],
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Logout and invalidate current session.
    """
    if credentials:
        await auth_service.logout_user(credentials.credentials)
    
    return None


@router.post("/logout-all", status_code=status.HTTP_204_NO_CONTENT)
async def logout_all(
    user: User = Depends(get_required_user),
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Logout from all devices and invalidate all sessions.
    
    Requires authentication.
    """
    await auth_service.logout_all_sessions(user.id)
    return None


# ============== Current User ==============

@router.get("/me", response_model=UserResponse)
async def get_me(
    user: User = Depends(get_required_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Get current authenticated user's profile.
    
    Requires authentication.
    Also updates last_active_at to track user activity (debounced to 5 mins).
    """
    # Update last_active_at at most once every 5 minutes to reduce write load.
    # Some Postgres rows may have naive timestamps (legacy TIMESTAMP column
    # without time zone), so normalize to UTC-aware before subtracting.
    now = datetime.now(timezone.utc)
    should_update = True

    if user.last_active_at:
        last = user.last_active_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        elapsed = (now - last).total_seconds()
        if elapsed < 300:  # 5 minutes
            should_update = False

    if should_update:
        user.last_active_at = now
        await db.commit()

    from ..services.outreach_service import verification_state
    deadline, restricted = await verification_state(db, user)
    
    return UserResponse(
        id=user.id,
        email=user.email,
        name=user.name,
        avatar_url=user.avatar_url,
        email_verified=user.email_verified,
        is_active=user.is_active,
        created_at=user.created_at,
        last_login_at=user.last_login_at,
        auth_provider=getattr(user, 'auth_provider', 'email'),
        verification_deadline=deadline,
        verification_required=restricted,
    )


@router.patch("/me", response_model=UserResponse)
async def update_me(
    data: ProfileUpdate,
    user: User = Depends(get_required_user),
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Update current user's profile.
    
    Requires authentication.
    """
    updated = await auth_service.update_profile(user.id, data)
    
    return UserResponse(
        id=updated.id,
        email=updated.email,
        name=updated.name,
        avatar_url=updated.avatar_url,
        email_verified=updated.email_verified,
        is_active=updated.is_active,
        created_at=updated.created_at,
        last_login_at=updated.last_login_at,
        auth_provider=getattr(updated, 'auth_provider', 'email'),
    )


# ============== Password Management ==============

@router.post("/password/change", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    data: PasswordChangeRequest,
    user: User = Depends(get_required_user),
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Change password for current user.
    
    Requires authentication and current password.
    """
    # Google-only users cannot change a password they don't have
    if getattr(user, 'auth_provider', 'email') == 'google' and not user.password_hash:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This account uses Google sign-in and has no password to change. Use 'Forgot Password' to set one."
        )
    
    success = await auth_service.change_password(
        user_id=user.id,
        current_password=data.current_password,
        new_password=data.new_password
    )
    
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect"
        )
    
    return None


@router.post("/password/reset-request", status_code=status.HTTP_204_NO_CONTENT)
async def request_password_reset(
    data: PasswordResetRequest,
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Request a password reset email.
    
    For security, always returns 204 even if email doesn't exist.
    Rate limited to 3 requests per email per hour.
    """
    _check_rate_limit(f"reset:{data.email.lower().strip()}")

    user = await auth_service.get_user_by_email(data.email)
    token = await auth_service.request_password_reset(data.email)
    
    if token and user:
        # Send password reset email with user's name for personalization
        await send_password_reset_email(data.email, token, user.name)
    
    return None


@router.post("/password/reset", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password(
    data: PasswordResetConfirm,
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Reset password using token from email.
    """
    success = await auth_service.reset_password(
        token=data.token,
        new_password=data.new_password
    )
    
    if not success:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired reset token"
        )
    
    return None


# ============== Email Verification ==============

@router.post("/verify-email", status_code=status.HTTP_204_NO_CONTENT)
async def verify_email(
    data: EmailVerificationRequest,
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Verify email address using token from email.
    """
    user = await auth_service.verify_email(data.token)
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token"
        )
    
    # Send the welcome email now that the address is confirmed (skip for superusers/admins)
    if user.user_number and not getattr(user, 'is_superuser', False):
        try:
            sent = await send_welcome_email(
                email=user.email,
                name=user.name,
            )
            if sent:
                from sqlalchemy import update
                await auth_service.db.execute(
                    update(UserMilestone)
                    .where(
                        UserMilestone.user_id == user.id,
                        UserMilestone.milestone_type == "signup_position",
                    )
                    .values(notified=True)
                )
                await auth_service.db.flush()
        except Exception:
            pass  # Don't fail verification if welcome email fails
    
    return None


@router.post("/resend-verification", status_code=status.HTTP_204_NO_CONTENT)
async def resend_verification(
    data: ResendVerificationRequest,
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Resend email verification link.
    
    For security, always returns 204 even if email doesn't exist.
    Rate limited to 3 requests per email per hour, so the endpoint cannot be
    used to flood someone's inbox with mail from our domain.
    """
    _check_rate_limit(
        f"verify:{data.email.lower().strip()}",
        _VERIFY_MAX_ATTEMPTS,
        _VERIFY_WINDOW_SECONDS,
    )

    user = await auth_service.get_user_by_email(data.email)
    
    if user and not user.email_verified:
        # Regenerate token and send fresh verification email
        new_token = await auth_service.regenerate_verification_token(user.id)
        if new_token:
            await send_verification_email(user.email, new_token, user.name)
            # Track when verification email was sent
            user.email_verification_sent_at = datetime.now(timezone.utc)
            await auth_service.db.flush()
    
    return None


# ============== Session Management ==============

@router.get("/sessions", response_model=SessionListResponse)
async def list_sessions(
    user: User = Depends(get_required_user),
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(security)] = None,
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    List all active sessions for current user.
    
    Requires authentication.
    """
    sessions = await auth_service.get_active_sessions(user.id)

    session_list = [
        SessionInfo(
            id=s.id,
            device_info=s.device_info,
            ip_address=s.ip_address,
            created_at=s.created_at,
            last_used_at=s.last_used_at,
            expires_at=s.expires_at,
            is_current=False,  # Would need refresh token to determine
        )
        for s in sessions
    ]
    
    return SessionListResponse(
        sessions=session_list,
        total=len(session_list)
    )


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_session(
    session_id: str,
    user: User = Depends(get_required_user),
    auth_service: AuthService = Depends(get_auth_service)
):
    """
    Revoke a specific session.
    
    Requires authentication.
    """
    success = await auth_service.revoke_session(user.id, session_id)
    
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found"
        )
    
    return None
