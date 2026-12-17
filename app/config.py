"""
AgentCost Backend Configuration

Loads settings from environment variables.
"""

import secrets
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache


def get_version() -> str:
    # Look for VERSION file in project root
    possible_paths = [
        Path(__file__).parent.parent.parent.parent / "VERSION",  # From app/
        Path(__file__).parent.parent.parent / "VERSION",
        Path("VERSION"),
        Path("../VERSION"),
    ]
    
    for path in possible_paths:
        if path.exists():
            return path.read_text().strip()
    
    return "0.1.0"  # Default fallback


def generate_dev_secret() -> str:
    """Generate a random secret for development only"""
    return secrets.token_urlsafe(32)


class Settings(BaseSettings):
    """Application configuration settings"""   
    app_name: str = "AgentCost API"
    app_version: str = get_version()  
    debug: bool = False
    environment: str = "development"  # development, staging, production
    log_level: str = "INFO"
    
    # Database
    # Default: SQLite for development
    database_url: str = "sqlite+aiosqlite:///./agentcost.db"
    
    # Authentication - set via environment in production!
    secret_key: str = ""
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 60
    refresh_token_expire_days: int = 7
    
    # API Keys
    api_key_prefix: str = "sk_"
    
    # CORS - Set via CORS_ORIGINS env var in production (comma-separated).
    # Empty by default so production deployments must explicitly configure origins.
    # For local development, set: CORS_ORIGINS=http://localhost:3000,http://localhost:3001
    cors_origins: list[str] = []
    
    # Rate limiting
    rate_limit_requests: int = 100  # requests per minute
    rate_limit_period: int = 60  # seconds
    
    # Batch processing
    max_batch_size: int = 100  # max events per batch request
    
    # Pricing sync settings
    # (auto_sync_pricing_on_startup was removed: cron's first tick already
    # syncs at boot, so the flag only produced a second overlapping sync.)
    # Minimum hours between background syncs, measured from the last successful
    # run recorded in pricing_sync_log. 0 disables background syncing entirely;
    # POST /v1/pricing/sync/litellm always works regardless.
    pricing_sync_interval_hours: int = 24
    
    # Google OAuth
    google_client_id: str = ""  # Google OAuth Client ID - required for Google Sign-In

    # GitHub OAuth
    github_client_id: str = ""  # GitHub OAuth App Client ID - required for GitHub Sign-In
    github_client_secret: str = ""  # GitHub OAuth App Client Secret

    # Email - for verification and password reset emails
    resend_api_key: str = ""
    resend_sender_email: str = "noreply@agentcost.tech"
    resend_sender_name: str = "AgentCost"
    frontend_url: str = "http://localhost:3000"
    feedback_admin_email: str = ""
    # Public base URL of this API (e.g. https://api.agentcost.tech). Used for
    # the one-click unsubscribe header Gmail and Yahoo expect on product
    # email; without it, emails link to the unsubscribe page instead.
    public_api_url: str = ""
    
    # Attachment storage
    # Directory for uploaded files. Use an absolute path outside the project
    # root in production (e.g. /var/app_data/uploads).
    upload_dir: str = "uploads"
    # Max file size in bytes (default 10 MB)
    max_upload_size: int = 10 * 1024 * 1024
    # Max number of files per single feedback submission
    max_attachments_per_feedback: int = 3
    # Storage backend: "local" today, swap to "s3" later without schema changes
    storage_backend: str = "local"
    
    # Legal Policy Versions
    # IMPORTANT: Increment these when policies are updated
    # Users must re-accept updated policies before using the app
    terms_of_service_version: str = "1.0"
    privacy_policy_version: str = "1.0"
    
    # Server configuration (for uvicorn when run directly)
    host: str = "0.0.0.0"
    port: int = 8000
    
    # Extended session duration (for "remember me" feature)
    extended_session_days: int = 30
    
    # Account deletion grace period (days)
    deletion_grace_days: int = 7
    
    # External pricing sources (with fallback defaults)
    litellm_pricing_url: str = (
        "https://raw.githubusercontent.com/BerriAI/litellm/main/"
        "model_prices_and_context_window.json"
    )
    openrouter_models_url: str = "https://openrouter.ai/api/v1/models"
    
    # Rate limiting backend: "memory" (default) or "redis" (for multi-instance)
    rate_limit_backend: str = "memory"
    redis_url: str = ""

    # Allow webhook deliveries to private/loopback addresses. Keep False in
    # any multi-tenant deployment (SSRF guard); enable for local development
    # or self-hosted installs that post to internal listeners.
    webhook_allow_private_urls: bool = False
    
    # Request size limit (MB) - protects against oversized payloads
    max_request_size_mb: int = 10

    # How many proxies/load balancers sit in front of this app. The rate
    # limiter counts this many hops back from the RIGHT of X-Forwarded-For,
    # because only the entries appended by our own infrastructure are
    # trustworthy - anything further left was supplied by the caller. Set to 0
    # when the app is exposed directly, so X-Forwarded-For is ignored entirely.
    trusted_proxy_hops: int = 1
    
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )
    
    def model_post_init(self, __context) -> None:
        """Validate settings after initialization"""
        # Generate dev secret if not provided
        if not self.secret_key:
            if self.environment == "production":
                raise ValueError(
                    "SECRET_KEY environment variable is required in production! "
                    "Generate one with: python -c 'import secrets; print(secrets.token_urlsafe(32))'"
                )
            # Use random secret for development (regenerates on restart)
            object.__setattr__(self, 'secret_key', generate_dev_secret())
        
        # Warn about SQLite in production
        if self.environment == "production" and "sqlite" in self.database_url:
            import warnings
            warnings.warn(
                "Using SQLite in production is not recommended! "
                "Set DATABASE_URL to a PostgreSQL connection string."
            )


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance"""
    return Settings()
