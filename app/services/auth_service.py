"""
AgentCost Backend - Authentication Service

Handles password hashing, JWT generation/validation, and session management.
"""

import asyncio
import os
import secrets
import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, func as sa_func
from sqlalchemy.exc import IntegrityError

from ..models.user_models import User, UserSession, PolicyConsent
from ..models.db_models import UserMilestone
from ..models.auth_schemas import (
    UserRegister, UserResponse, TokenResponse, ProfileUpdate,
    PolicyConsentStatus, PolicyCheckResponse
)
from ..config import get_settings

logger = logging.getLogger(__name__)


pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    """Hash a password using bcrypt"""
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against its hash"""
    return pwd_context.verify(plain_password, hashed_password)


# bcrypt is deliberately slow (~235 ms per call here) and the app runs a single
# uvicorn worker, so calling it inline stalls the event loop for every other
# request. Async callers must use these; the sync versions remain for startup
# and tests, which have no loop to block.
async def hash_password_async(password: str) -> str:
    """Hash a password without blocking the event loop."""
    return await asyncio.to_thread(pwd_context.hash, password)


async def verify_password_async(plain_password: str, hashed_password: str) -> bool:
    """Verify a password without blocking the event loop."""
    return await asyncio.to_thread(pwd_context.verify, plain_password, hashed_password)


settings = get_settings()
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", settings.secret_key)
JWT_ALGORITHM = settings.algorithm
ACCESS_TOKEN_EXPIRE_MINUTES = settings.access_token_expire_minutes
REFRESH_TOKEN_EXPIRE_DAYS = settings.refresh_token_expire_days
EXTENDED_SESSION_DAYS = settings.extended_session_days


def create_access_token(
    user_id: str,
    email: str,
    expires_delta: Optional[timedelta] = None,
    reactivated: bool = False,
    session_id: Optional[str] = None,
) -> Tuple[str, datetime]:
    """
    Create a JWT access token.

    session_id binds the token to a UserSession so revoking the session kills
    the token immediately (see get_current_user). Without it the token stays
    valid until exp regardless of revocation.

    Returns:
        Tuple of (token, expiry_datetime)
    """
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

    payload = {
        "sub": user_id,
        "email": email,
        "type": "access",
        "exp": expire,
        "iat": datetime.now(timezone.utc),
    }

    if reactivated:
        payload["grace_period_reactivated"] = True
    if session_id:
        payload["sid"] = session_id
    
    token = jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)
    return token, expire


def create_refresh_token(
    user_id: str,
    remember_me: bool = False
) -> Tuple[str, datetime]:
    """
    Create a refresh token for obtaining new access tokens.
    
    Returns:
        Tuple of (token, expiry_datetime)
    """
    if remember_me:
        expire = datetime.now(timezone.utc) + timedelta(days=EXTENDED_SESSION_DAYS)
    else:
        expire = datetime.now(timezone.utc) + timedelta(days=REFRESH_TOKEN_EXPIRE_DAYS)
    
    payload = {
        "sub": user_id,
        "type": "refresh",
        "exp": expire,
        "iat": datetime.now(timezone.utc),
        "jti": secrets.token_hex(16),
    }
    
    token = jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)
    return token, expire


def decode_token(token: str) -> Optional[dict]:
    """
    Decode and validate a JWT token.
    
    Returns:
        Decoded payload dict or None if invalid
    """
    try:
        payload = jwt.decode(token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        return payload
    except JWTError:
        return None


def hash_token(token: str) -> str:
    """Hash a token for secure storage in database"""
    return hashlib.sha256(token.encode()).hexdigest()


def generate_verification_token() -> str:
    """Generate a secure email verification token"""
    return secrets.token_urlsafe(32)


def generate_password_reset_token() -> str:
    """Generate a secure password reset token"""
    return secrets.token_urlsafe(32)


def verify_google_id_token(credential: str) -> Optional[dict]:
    """
    Verify a Google ID token using Google's public keys.
    
        credential: The ID token string from Google Identity Services
    Returns:
        Decoded token payload with user info (sub, email, name, picture, etc.)
        or None if verification fails
    """
    from google.oauth2 import id_token
    from google.auth.transport import requests as google_requests
    
    settings = get_settings()
    google_client_id = settings.google_client_id
    
    if not google_client_id:
        logger.error("Google OAuth: GOOGLE_CLIENT_ID is not configured")
        return None
    
    try:
        # Verify the token against Google's public keys
        idinfo = id_token.verify_oauth2_token(
            credential,
            google_requests.Request(),
            google_client_id
        )
        
        # Verify the issuer
        if idinfo["iss"] not in ("accounts.google.com", "https://accounts.google.com"):
            logger.warning("Google OAuth: Invalid issuer: %s", idinfo.get("iss"))
            return None
        
        # Ensure email is verified by Google
        if not idinfo.get("email_verified", False):
            logger.warning("Google OAuth: Email not verified by Google for %s", idinfo.get("email"))
            return None
        
        return idinfo
    except ValueError as e:
        logger.warning("Google OAuth: Token verification failed: %s", e)
        return None
    except Exception as e:
        logger.error("Google OAuth: Unexpected error during verification: %s", e)
        return None


async def exchange_github_code(code: str) -> Optional[dict]:
    """
    Exchange a GitHub OAuth authorization code for the user's profile.

    Flow: code -> access token (github.com) -> profile + verified primary
    email (api.github.com, needs the user:email scope).

    Returns:
        {"id", "email", "name", "avatar_url"} or None if any step fails
    """
    import httpx

    settings = get_settings()

    if not settings.github_client_id or not settings.github_client_secret:
        logger.error("GitHub OAuth: GITHUB_CLIENT_ID / GITHUB_CLIENT_SECRET is not configured")
        return None

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            token_resp = await client.post(
                "https://github.com/login/oauth/access_token",
                headers={"Accept": "application/json"},
                data={
                    "client_id": settings.github_client_id,
                    "client_secret": settings.github_client_secret,
                    "code": code,
                },
            )
            token_data = token_resp.json()
            access_token = token_data.get("access_token")
            if not access_token:
                logger.warning(
                    "GitHub OAuth: code exchange failed: %s",
                    token_data.get("error_description") or token_data.get("error"),
                )
                return None

            headers = {
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/vnd.github+json",
            }
            user_resp = await client.get("https://api.github.com/user", headers=headers)
            if user_resp.status_code != 200:
                logger.warning("GitHub OAuth: /user request failed (%s)", user_resp.status_code)
                return None
            profile = user_resp.json()

            # The public profile email is usually null; fetch the verified
            # primary address instead. Unverified emails are never accepted.
            email = profile.get("email")
            if not email:
                emails_resp = await client.get(
                    "https://api.github.com/user/emails", headers=headers
                )
                if emails_resp.status_code == 200:
                    emails = emails_resp.json()
                    chosen = next(
                        (e for e in emails if e.get("primary") and e.get("verified")),
                        None,
                    ) or next((e for e in emails if e.get("verified")), None)
                    if chosen:
                        email = chosen["email"]
            if not email:
                logger.warning(
                    "GitHub OAuth: no verified email for user %s", profile.get("login")
                )
                return None

            return {
                "id": str(profile["id"]),
                "email": email,
                "name": profile.get("name") or profile.get("login"),
                "avatar_url": profile.get("avatar_url"),
            }
    except Exception as e:
        logger.error("GitHub OAuth: unexpected error during code exchange: %s", e)
        return None


class AuthService:
    """Service class for authentication operations"""
    
    def __init__(self, db: AsyncSession):
        self.db = db

    # Badge metadata used by both create_user and google_authenticate
    _BADGE_CONFIG = {
        "top_20":  (20,   "Top 20 Early Adopter",  "Among the first 20 users to join AgentCost"),
        "top_50":  (50,   "Top 50 Early Adopter",  "Among the first 50 users to join AgentCost"),
        "top_100": (100,  "Top 100 Early Adopter", "Among the first 100 users to join AgentCost"),
        "top_1000":(1000, "Top 1,000 Early Adopter","Among the first 1,000 users to join AgentCost"),
    }

    def _assign_milestone(self, user: "User") -> None:
        """
        Set ``milestone_badge`` on *user* and create an immutable
        ``UserMilestone`` record for the signup position.

        Superusers (admins) are excluded
        """
        number = user.user_number
        if not number:
            return

        # Admins/superusers must never get badges or milestones
        if getattr(user, 'is_superuser', False):
            return

        badge = None
        if number <= 20:
            badge = "top_20"
        elif number <= 50:
            badge = "top_50"
        elif number <= 100:
            badge = "top_100"
        elif number <= 1000:
            badge = "top_1000"

        user.milestone_badge = badge

        if badge:
            _, name, description = self._BADGE_CONFIG[badge]
            self.db.add(UserMilestone(
                user_id=user.id,
                milestone_type="signup_position",
                milestone_name=name,
                milestone_description=description,
                metadata_json={"user_number": number, "badge": badge},
            ))
    
    async def get_user_by_email(self, email: str) -> Optional[User]:
        """Get user by email address"""
        result = await self.db.execute(
            select(User).where(User.email == email.lower())
        )
        return result.scalar_one_or_none()
    
    async def _assign_user_number(self, user: User, max_retries: int = 3) -> None:
        """
        Assign a sequential user_number, with retry logic to handle
        race conditions where two concurrent registrations read the
        same MAX(user_number) before either commits.
        """
        for attempt in range(max_retries):
            max_num_query = select(
                sa_func.coalesce(sa_func.max(User.user_number), 0)
            )
            max_num = (await self.db.execute(max_num_query)).scalar() or 0
            user.user_number = max_num + 1
            try:
                await self.db.flush()
                return  # Success
            except IntegrityError as e:
                error_msg = str(e).lower()
                # If the collision is on user_number, retry with next number
                if "user_number" in error_msg or "uq_" in error_msg:
                    await self.db.rollback()
                    # Re-add the user to the session after rollback
                    self.db.add(user)
                    # Reset stale user_number before next iteration reads MAX again
                    user.user_number = None
                    logger.warning(
                        f"user_number collision on attempt {attempt + 1}, retrying"
                    )
                    continue
                # Not a user_number collision — re-raise
                raise
        # All retries exhausted — assign with a larger gap to avoid further collisions
        max_num = (await self.db.execute(
            select(sa_func.coalesce(sa_func.max(User.user_number), 0))
        )).scalar() or 0
        user.user_number = max_num + 1
        await self.db.flush()
    
    async def get_user_by_id(self, user_id: str) -> Optional[User]:
        """Get user by ID"""
        result = await self.db.execute(
            select(User).where(User.id == user_id)
        )
        return result.scalar_one_or_none()
    
    async def create_user(
        self, 
        data: UserRegister,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None
    ) -> User:
        """
        Create a new user account with legal consent tracking.
        
        Args:
            data: Registration data including consent flags
            ip_address: Client IP for consent audit trail
            user_agent: Client user agent for consent audit trail
        
        Raises:
            ValueError: If email already exists or consent not given
        """
        # Validate consent flags (should be caught by Pydantic, but double-check)
        if not data.accept_terms or not data.accept_privacy:
            raise ValueError("You must accept the Terms of Service and Privacy Policy")
        
        # Normalize email to lowercase for consistent comparison
        normalized_email = data.email.lower().strip()
        
        # Check if email already exists
        existing = await self.get_user_by_email(normalized_email)
        if existing:
            # Allow adding password to Google-only accounts (account linking)
            if (
                existing.auth_provider == "google"
                and not existing.password_hash
            ):
                existing.password_hash = await hash_password_async(data.password)
                existing.auth_provider = "google+email"
                if data.name and not existing.name:
                    existing.name = data.name
                await self.db.flush()
                await self.db.refresh(existing)
                return existing
            raise ValueError("Email already registered")
        
        # Generate verification token - keep plaintext for email, store hash in DB
        _plaintext_verification_token = generate_verification_token()
        
        password_hash = await hash_password_async(data.password)
        user = User(
            email=normalized_email,
            password_hash=password_hash,
            name=data.name,
            email_verification_token=hash_token(_plaintext_verification_token),
        )
        
        try:
            self.db.add(user)
            await self.db.flush()  # Get user ID without committing

            # Assign sequential user_number with retry logic for race conditions
            await self._assign_user_number(user)

            # Assign milestone badge and create UserMilestone record
            self._assign_milestone(user)
            
            # Record consent for Terms of Service
            terms_consent = PolicyConsent(
                user_id=user.id,
                policy_type="terms",
                policy_version=data.terms_version,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            self.db.add(terms_consent)
            
            # Record consent for Privacy Policy
            privacy_consent = PolicyConsent(
                user_id=user.id,
                policy_type="privacy",
                policy_version=data.privacy_version,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            self.db.add(privacy_consent)
            
            await self.db.flush()
            await self.db.refresh(user)
        except IntegrityError:
            # Race condition: someone registered this email between our check and insert
            await self.db.rollback()
            raise ValueError("Email already registered")
        
        # Attach plaintext token for email sending (not persisted)
        user._plaintext_verification_token = _plaintext_verification_token
        return user
    
    async def record_policy_consent(
        self,
        user_id: str,
        policy_type: str,
        policy_version: str,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None
    ) -> PolicyConsent:
        """
        Record a new policy consent (for re-acceptance after policy updates).
        
        Args:
            user_id: The user accepting the policy
            policy_type: 'terms' or 'privacy'
            policy_version: Version being accepted
            ip_address: Client IP for audit
            user_agent: Client user agent for audit
        
        Returns:
            The created PolicyConsent record
        """
        consent = PolicyConsent(
            user_id=user_id,
            policy_type=policy_type,
            policy_version=policy_version,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        self.db.add(consent)
        await self.db.flush()
        await self.db.refresh(consent)
        return consent
    
    async def get_policy_consent_status(self, user_id: str) -> PolicyCheckResponse:
        """
        Check if user has accepted current versions of all policies.
        
        Returns:
            PolicyCheckResponse with status for each policy
        """
        from ..config import get_settings
        settings = get_settings()
        
        # Get latest consent for each policy type
        terms_consent = await self._get_latest_consent(user_id, "terms")
        privacy_consent = await self._get_latest_consent(user_id, "privacy")
        
        terms_status = PolicyConsentStatus(
            policy_type="terms",
            current_version=settings.terms_of_service_version,
            accepted_version=terms_consent.policy_version if terms_consent else None,
            accepted_at=terms_consent.consented_at if terms_consent else None,
            is_current=(
                terms_consent is not None and 
                terms_consent.policy_version == settings.terms_of_service_version
            ),
        )
        
        privacy_status = PolicyConsentStatus(
            policy_type="privacy",
            current_version=settings.privacy_policy_version,
            accepted_version=privacy_consent.policy_version if privacy_consent else None,
            accepted_at=privacy_consent.consented_at if privacy_consent else None,
            is_current=(
                privacy_consent is not None and 
                privacy_consent.policy_version == settings.privacy_policy_version
            ),
        )
        
        return PolicyCheckResponse(
            policies_accepted=terms_status.is_current and privacy_status.is_current,
            terms=terms_status,
            privacy=privacy_status,
        )
    
    async def _get_latest_consent(
        self, 
        user_id: str, 
        policy_type: str
    ) -> Optional[PolicyConsent]:
        """Get the most recent consent record for a user and policy type."""
        result = await self.db.execute(
            select(PolicyConsent)
            .where(
                PolicyConsent.user_id == user_id,
                PolicyConsent.policy_type == policy_type
            )
            .order_by(PolicyConsent.consented_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()
    
    async def _reactivate_user(self, user: User) -> None:
        """Reactivate a soft-deleted user if within grace period."""
        user.is_deleted = False
        user.deleted_at = None
        user.is_active = True
        
        self.db.add(user)
        # Flush to ensure DB knows about changes, commit happens at request end
        await self.db.flush()

    def _is_within_grace_period(self, user: User) -> bool:
        """Check if deleted user is still within grace period."""
        if not user.deleted_at:
            return False
            
        settings = get_settings()
        grace_days = settings.deletion_grace_days
        
        # Ensure deleted_at is timezone-aware (assume UTC if naive)
        # SQLite/SQLAlchemy might strip timezone info
        deleted_at = user.deleted_at
        if deleted_at.tzinfo is None:
            deleted_at = deleted_at.replace(tzinfo=timezone.utc)
            
        cutoff = deleted_at + timedelta(days=grace_days)
        
        return datetime.now(timezone.utc) < cutoff

    async def authenticate_user(
        self,
        email: str,
        password: str
    ) -> Optional[User]:
        """
        Authenticate user with email and password.
        
        Returns:
            User if authentication successful, None otherwise
        """
        user = await self.get_user_by_email(email)
        
        if not user:
            return None
        
        # Soft-deleted users: check grace period
        if getattr(user, 'is_deleted', False):
            if self._is_within_grace_period(user):
                await self._reactivate_user(user)
                # Mark for token generation
                user.grace_period_reactivated = True
            else:
                return None
        
        # Google-only users cannot log in with password
        if not user.password_hash:
            return None
        
        if not await verify_password_async(password, user.password_hash):
            return None
        
        if not user.is_active:
            return None
        
        return user
    
    async def google_authenticate(
        self,
        google_id_info: dict,
        terms_version: str = "1.0",
        privacy_version: str = "1.0",
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Tuple[User, bool]:
        """
        Authenticate or register a user via Google OAuth.
        
        If the user exists (matched by google_id or email), sign them in.
        If the user doesn't exist, create a new account.
        
        Args:
            google_id_info: Verified payload from Google ID token
            terms_version: Terms of Service version accepted
            privacy_version: Privacy Policy version accepted
            ip_address: Client IP for consent audit trail
            user_agent: Client user agent for consent audit trail
        
        Returns:
            Tuple of (User, is_new_user)
        
        Raises:
            ValueError: If the account exists with email/password auth only
        """
        google_sub = google_id_info["sub"]
        email = google_id_info["email"].lower().strip()
        name = google_id_info.get("name")
        picture = google_id_info.get("picture")
        
        # 1. Try to find by Google ID first (returning user via Google)
        result = await self.db.execute(
            select(User).where(User.google_id == google_sub)
        )
        user = result.scalar_one_or_none()
        
        if user:
            # Soft-deleted users: check grace period
            if getattr(user, 'is_deleted', False):
                if self._is_within_grace_period(user):
                    await self._reactivate_user(user)
                    user.grace_period_reactivated = True
                else:
                    raise ValueError("This account has been deleted. Please contact support.")
            
            if not user.is_active:
                raise ValueError("This account has been deactivated. Please contact support.")
            # Update avatar if Google provides a new one
            if picture and not user.avatar_url:
                user.avatar_url = picture
            return user, False
        
        # 2. Check if email already exists (email/password user linking to Google)
        user = await self.get_user_by_email(email)
        
        if user:
            if getattr(user, 'is_deleted', False):
                if self._is_within_grace_period(user):
                    await self._reactivate_user(user)
                    user.grace_period_reactivated = True
                else:
                    raise ValueError("This account has been deleted. Please contact support.")

            if not user.is_active:
                raise ValueError("This account has been deactivated. Please contact support.")
            
            # Link Google to existing email account. Claim first: it may drop
            # the password, which decides the provider below.
            await self._claim_unverified_account(user)
            user.google_id = google_sub
            if user.password_hash:
                user.auth_provider = "google+email"
            else:
                user.auth_provider = "google"
            
            # Set avatar from Google if user doesn't have one
            if picture and not user.avatar_url:
                user.avatar_url = picture
            
            # Set name from Google if user doesn't have one
            if name and not user.name:
                user.name = name
            
            await self.db.flush()
            await self.db.refresh(user)
            return user, False
        
        # 3. New user — create account
        user = User(
            email=email,
            password_hash=None,  # No password for Google-only users
            name=name,
            avatar_url=picture,
            auth_provider="google",
            google_id=google_sub,
            email_verified=True,  # Google already verified the email
        )
        
        try:
            self.db.add(user)
            await self.db.flush()
            
            # Assign sequential user_number with retry logic for race conditions
            await self._assign_user_number(user)
            
            # Assign milestone badge and create UserMilestone record
            self._assign_milestone(user)
            
            # Record consent for Terms of Service
            terms_consent = PolicyConsent(
                user_id=user.id,
                policy_type="terms",
                policy_version=terms_version,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            self.db.add(terms_consent)
            
            # Record consent for Privacy Policy
            privacy_consent = PolicyConsent(
                user_id=user.id,
                policy_type="privacy",
                policy_version=privacy_version,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            self.db.add(privacy_consent)
            
            await self.db.flush()
            await self.db.refresh(user)
        except IntegrityError:
            await self.db.rollback()
            # Race condition: account was created between check and insert.
            # Retry lookup and link Google to the existing account.
            user = await self.get_user_by_email(email)
            if user:
                await self._claim_unverified_account(user)
                user.google_id = google_sub
                if user.password_hash:
                    user.auth_provider = "google+email"
                else:
                    user.auth_provider = "google"
                if picture and not user.avatar_url:
                    user.avatar_url = picture
                if name and not user.name:
                    user.name = name
                await self.db.flush()
                await self.db.refresh(user)
                return user, False
            raise ValueError("An account with this email already exists")
        
        return user, True
    
    async def github_authenticate(
        self,
        github_info: dict,
        terms_version: str = "1.0",
        privacy_version: str = "1.0",
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Tuple[User, bool]:
        """
        Authenticate or register a user via GitHub OAuth.

        Mirrors google_authenticate: match by github_id, then by email
        (linking GitHub to an existing account), else create a new user.

        Args:
            github_info: Profile dict from exchange_github_code
                         ({id, email, name, avatar_url})

        Returns:
            Tuple of (User, is_new_user)

        Raises:
            ValueError: If the account is deleted or deactivated
        """
        github_id = github_info["id"]
        email = github_info["email"].lower().strip()
        name = github_info.get("name")
        avatar = github_info.get("avatar_url")

        # 1. Try to find by GitHub ID first (returning user via GitHub)
        result = await self.db.execute(
            select(User).where(User.github_id == github_id)
        )
        user = result.scalar_one_or_none()

        if user:
            if getattr(user, 'is_deleted', False):
                if self._is_within_grace_period(user):
                    await self._reactivate_user(user)
                    user.grace_period_reactivated = True
                else:
                    raise ValueError("This account has been deleted. Please contact support.")

            if not user.is_active:
                raise ValueError("This account has been deactivated. Please contact support.")
            if avatar and not user.avatar_url:
                user.avatar_url = avatar
            return user, False

        # 2. Check if email already exists (existing user linking to GitHub)
        user = await self.get_user_by_email(email)

        if user:
            if getattr(user, 'is_deleted', False):
                if self._is_within_grace_period(user):
                    await self._reactivate_user(user)
                    user.grace_period_reactivated = True
                else:
                    raise ValueError("This account has been deleted. Please contact support.")

            if not user.is_active:
                raise ValueError("This account has been deactivated. Please contact support.")

            # Link GitHub to the existing account. Claim first: it may drop
            # the password, which decides the provider below.
            await self._claim_unverified_account(user)
            user.github_id = github_id
            if user.password_hash or user.google_id:
                user.auth_provider = f"{user.auth_provider}+github"
            else:
                user.auth_provider = "github"

            if avatar and not user.avatar_url:
                user.avatar_url = avatar
            if name and not user.name:
                user.name = name

            await self.db.flush()
            await self.db.refresh(user)
            return user, False

        # 3. New user — create account
        user = User(
            email=email,
            password_hash=None,  # No password for GitHub-only users
            name=name,
            avatar_url=avatar,
            auth_provider="github",
            github_id=github_id,
            email_verified=True,  # GitHub already verified the email
        )

        try:
            self.db.add(user)
            await self.db.flush()

            await self._assign_user_number(user)
            self._assign_milestone(user)

            terms_consent = PolicyConsent(
                user_id=user.id,
                policy_type="terms",
                policy_version=terms_version,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            self.db.add(terms_consent)

            privacy_consent = PolicyConsent(
                user_id=user.id,
                policy_type="privacy",
                policy_version=privacy_version,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            self.db.add(privacy_consent)

            await self.db.flush()
            await self.db.refresh(user)
        except IntegrityError:
            await self.db.rollback()
            # Race condition: account was created between check and insert.
            # Retry lookup and link GitHub to the existing account.
            user = await self.get_user_by_email(email)
            if user:
                await self._claim_unverified_account(user)
                user.github_id = github_id
                if user.password_hash or user.google_id:
                    user.auth_provider = f"{user.auth_provider}+github"
                else:
                    user.auth_provider = "github"
                if avatar and not user.avatar_url:
                    user.avatar_url = avatar
                if name and not user.name:
                    user.name = name
                await self.db.flush()
                await self.db.refresh(user)
                return user, False
            raise ValueError("An account with this email already exists")

        return user, True

    async def login_user(
        self,
        user: User,
        remember_me: bool = False,
        device_info: Optional[str] = None,
        ip_address: Optional[str] = None
    ) -> TokenResponse:
        """
        Generate tokens and create session for user login.
        """
        refresh_token, refresh_expires = create_refresh_token(
            user_id=user.id,
            remember_me=remember_me
        )

        session = UserSession(
            user_id=user.id,
            token_hash=hash_token(refresh_token),
            device_info=device_info,
            ip_address=ip_address,
            expires_at=refresh_expires,
        )

        self.db.add(session)

        user.last_login_at = datetime.now(timezone.utc)

        # Flush first so the session has an id to bind the access token to.
        await self.db.flush()

        access_token, access_expires = create_access_token(
            user_id=user.id,
            email=user.email,
            reactivated=getattr(user, 'grace_period_reactivated', False),
            session_id=session.id,
        )
        
        expires_in = int((access_expires - datetime.now(timezone.utc)).total_seconds())
        from .outreach_service import verification_state
        deadline, restricted = await verification_state(self.db, user)
        
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer",
            expires_in=expires_in,
            user=UserResponse(
                id=user.id,
                email=user.email,
                name=user.name,
                avatar_url=user.avatar_url,
                email_verified=user.email_verified,
                is_active=user.is_active,
                created_at=user.created_at,
                last_login_at=user.last_login_at,
                verification_deadline=deadline,
                verification_required=restricted,
            )
        )
    
    async def logout_user(self, token: str) -> bool:
        """Revoke a specific session by refresh token, or all sessions for access tokens."""
        payload = decode_token(token)
        if not payload:
            return False

        token_type = payload.get("type")
        if token_type == "refresh":
            token_hash = hash_token(token)
            result = await self.db.execute(
                update(UserSession)
                .where(UserSession.token_hash == token_hash)
                .values(is_revoked=True)
            )
            await self.db.flush()
            return result.rowcount > 0

        if token_type == "access":
            user_id = payload.get("sub")
            if not user_id:
                return False
            revoked_count = await self.logout_all_sessions(user_id)
            return revoked_count > 0

        return False
    
    async def _claim_unverified_account(self, user: User) -> None:
        """Hand an unverified account to the person an OAuth provider vouched for.

        Google or GitHub has just proved this caller owns the email address.
        If the account was never verified, nobody had proved that before, so
        its password may have been set by someone else entirely: register a
        victim's address, wait for them to "Continue with Google", and the old
        password would still open their account. Drop that password, any
        reset in flight, and every session it created. A genuine owner who
        had simply not verified yet can set a new password through reset.
        Verified accounts are untouched: their password was set by the owner.
        """
        if user.email_verified:
            return
        user.password_hash = None
        user.password_reset_token = None
        user.password_reset_expires = None
        user.email_verified = True
        user.email_verification_token = None
        await self.logout_all_sessions(user.id)

    async def logout_all_sessions(self, user_id: str) -> int:
        """Revoke all sessions for a user"""
        result = await self.db.execute(
            update(UserSession)
            .where(
                UserSession.user_id == user_id,
                UserSession.is_revoked == False
            )
            .values(is_revoked=True)
        )
        
        await self.db.flush()
        return result.rowcount
    
    async def verify_email(self, token: str) -> Optional[User]:
        """Verify user email with token"""
        token_hash = hash_token(token)
        result = await self.db.execute(
            select(User).where(
                User.email_verification_token == token_hash,
                User.email_verified == False
            )
        )
        user = result.scalar_one_or_none()
        
        if not user:
            return None
        
        user.email_verified = True
        user.email_verification_token = None
        
        await self.db.flush()
        await self.db.refresh(user)
        
        return user
    
    async def regenerate_verification_token(self, user_id: str) -> Optional[str]:
        """Generate a fresh verification token for resend requests"""
        user = await self.get_user_by_id(user_id)
        
        if not user or user.email_verified:
            return None
        
        new_token = generate_verification_token()
        user.email_verification_token = hash_token(new_token)
        
        await self.db.flush()
        await self.db.refresh(user)
        
        return new_token
    
    async def request_password_reset(self, email: str) -> Optional[str]:
        """
        Generate password reset token.
        
        Returns:
            Reset token if user exists, None otherwise
        """
        user = await self.get_user_by_email(email)
        
        if not user:
            return None
        
        token = generate_password_reset_token()
        user.password_reset_token = hash_token(token)
        user.password_reset_expires = datetime.now(timezone.utc) + timedelta(hours=24)
        
        await self.db.flush()
        
        return token
    
    async def reset_password(self, token: str, new_password: str) -> bool:
        """Reset password using token"""
        token_hash = hash_token(token)
        result = await self.db.execute(
            select(User).where(
                User.password_reset_token == token_hash,
                User.password_reset_expires > datetime.now(timezone.utc)
            )
        )
        user = result.scalar_one_or_none()
        
        if not user:
            return False
        
        user.password_hash = await hash_password_async(new_password)
        user.password_reset_token = None
        user.password_reset_expires = None
        
        # If a Google-only user sets a password, update auth_provider
        if getattr(user, 'auth_provider', 'email') == 'google':
            user.auth_provider = 'google+email'
        
        await self.logout_all_sessions(user.id)
        
        await self.db.flush()
        return True
    
    async def change_password(
        self,
        user_id: str,
        current_password: str,
        new_password: str
    ) -> bool:
        """Change password for logged-in user"""
        user = await self.get_user_by_id(user_id)
        
        if not user:
            return False
        
        # Google-only users have no password to verify
        if not user.password_hash:
            return False
        
        if not await verify_password_async(current_password, user.password_hash):
            return False

        user.password_hash = await hash_password_async(new_password)

        await self.db.flush()
        return True
    
    async def update_profile(
        self,
        user_id: str,
        data: ProfileUpdate
    ) -> Optional[User]:
        """Update user profile"""
        user = await self.get_user_by_id(user_id)
        
        if not user:
            return None
        
        if data.name is not None:
            user.name = data.name
        if data.avatar_url is not None:
            user.avatar_url = data.avatar_url
        
        await self.db.flush()
        await self.db.refresh(user)
        
        return user
    
    async def get_active_sessions(self, user_id: str) -> list[UserSession]:
        """Get all active sessions for a user"""
        result = await self.db.execute(
            select(UserSession)
            .where(
                UserSession.user_id == user_id,
                UserSession.is_revoked == False,
                UserSession.expires_at > datetime.now(timezone.utc)
            )
            .order_by(UserSession.last_used_at.desc())
        )
        
        return result.scalars().all()
    
    async def revoke_session(self, user_id: str, session_id: str) -> bool:
        """Revoke a specific session"""
        result = await self.db.execute(
            update(UserSession)
            .where(
                UserSession.id == session_id,
                UserSession.user_id == user_id
            )
            .values(is_revoked=True)
        )
        
        await self.db.flush()
        return result.rowcount > 0
    
    async def refresh_session(
        self,
        refresh_token: str,
        device_info: Optional[str] = None,
        ip_address: Optional[str] = None
    ) -> Optional[TokenResponse]:
        """
        Refresh access token using refresh token.
        """
        payload = decode_token(refresh_token)
        
        if not payload or payload.get("type") != "refresh":
            return None
        
        user_id = payload.get("sub")
        token_hash = hash_token(refresh_token)
        
        result = await self.db.execute(
            select(UserSession)
            .where(
                UserSession.token_hash == token_hash,
                UserSession.is_revoked == False,
                UserSession.expires_at > datetime.now(timezone.utc)
            )
        )
        session = result.scalar_one_or_none()
        
        if not session:
            return None
        
        user = await self.get_user_by_id(user_id)
        
        if not user or not user.is_active:
            return None
        
        session.last_used_at = datetime.now(timezone.utc)
        if device_info:
            session.device_info = device_info
        if ip_address:
            session.ip_address = ip_address
        
        access_token, access_expires = create_access_token(
            user_id=user.id,
            email=user.email,
            session_id=session.id,
        )

        await self.db.flush()
        
        expires_in = int((access_expires - datetime.now(timezone.utc)).total_seconds())
        
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type="bearer",
            expires_in=expires_in,
            user=UserResponse(
                id=user.id,
                email=user.email,
                name=user.name,
                avatar_url=user.avatar_url,
                email_verified=user.email_verified,
                is_active=user.is_active,
                created_at=user.created_at,
                last_login_at=user.last_login_at,
            )
        )


async def get_current_user(
    db: AsyncSession,
    token: str
) -> Optional[User]:
    """
    Get current user from JWT token.
    Used as a dependency in protected routes.
    """
    payload = decode_token(token)

    if not payload or payload.get("type") != "access":
        return None

    user_id = payload.get("sub")

    if not user_id:
        return None

    # A token bound to a session dies with it. Tokens without a sid claim
    # (issued before binding existed) are accepted until they expire.
    session_id = payload.get("sid")
    if session_id:
        revoked = (await db.execute(
            select(UserSession.is_revoked).where(UserSession.id == session_id)
        )).scalar_one_or_none()
        if revoked is None or revoked:
            return None

    result = await db.execute(
        select(User).where(User.id == user_id, User.is_active == True)
    )

    return result.scalar_one_or_none()
