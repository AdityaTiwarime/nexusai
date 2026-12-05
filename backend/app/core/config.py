"""Application settings, loaded from environment variables (and an optional .env file).

Every setting is validated at startup, so a missing or malformed value fails fast
instead of surfacing later as a confusing runtime error.
"""

import json
from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, PostgresDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Only for local development and tests. Startup refuses them in staging/production.
DEV_JWT_SECRET = "dev-only-insecure-jwt-secret-change-me-0123456789"
DEV_ENCRYPTION_KEY = (
    "ZGV2LW9ubHktbmV4dXNhaS1lbmNyeXB0aW9uLWtleSE="  # Fernet key (base64 of 32 bytes)
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="NEXUS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "NexusAI"
    environment: Literal["local", "test", "staging", "production"] = "local"
    debug: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_json: bool = True

    # postgresql+asyncpg://user:password@host:port/database
    database_url: PostgresDsn = Field(
        default="postgresql+asyncpg://nexus:nexus@localhost:5432/nexusai"
    )
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=10, ge=0, le=100)
    db_health_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # Comma-separated in the environment, e.g. "http://localhost:5173,http://localhost:3000".
    # NoDecode stops pydantic-settings from requiring JSON here, so `split_origins` gets
    # the raw string (a JSON list like '["http://a"]' is still accepted).
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:5173"]
    )

    api_prefix: str = "/api/v1"

    # --- Authentication ---
    jwt_secret: SecretStr = SecretStr(DEV_JWT_SECRET)
    jwt_algorithm: Literal["HS256"] = "HS256"
    jwt_issuer: str = "nexusai"
    access_token_minutes: int = Field(default=15, ge=1, le=120)
    refresh_token_days: int = Field(default=7, ge=1, le=90)
    # The refresh token lives in an httpOnly cookie. `secure` must be on wherever HTTPS is used.
    refresh_cookie_name: str = "nexus_refresh"
    cookie_secure: bool = False
    # Lets anyone create a new organization (fine for a demo; turn off for private deployments).
    allow_public_signup: bool = True

    # --- Account security (Phase 10) ---
    # Where people open the app; links in emails point here.
    public_app_url: str = "http://localhost:5173"
    # "log" writes emails to the log (local development), "smtp" sends them, "memory"
    # keeps them in a list (tests).
    mail_backend: Literal["log", "smtp", "memory"] = "log"
    mail_from: str = "NexusAI <no-reply@nexusai.local>"
    smtp_host: str = "localhost"
    smtp_port: int = Field(default=1025, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_starttls: bool = False
    smtp_timeout_seconds: float = Field(default=10, gt=0, le=60)
    # Unverified users can sign in but are asked to verify; set True to block them instead.
    require_email_verification: bool = False
    verify_email_token_hours: int = Field(default=48, ge=1, le=720)
    password_reset_token_minutes: int = Field(default=30, ge=5, le=1440)
    password_reset_rate_limit: int = Field(default=5, ge=1)  # requests per hour per IP/email
    mfa_issuer: str = "NexusAI"
    mfa_challenge_minutes: int = Field(default=5, ge=1, le=30)
    mfa_failures_per_user: int = Field(default=5, ge=1)  # failed codes per 15 min
    sso_state_minutes: int = Field(default=10, ge=1, le=60)
    sso_timeout_seconds: float = Field(default=10, gt=0, le=60)
    # OIDC issuers must be on this list (protects against SSRF through the issuer URL).
    sso_allowed_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1", "mock-services"]
    )
    # Malware scanning of uploads: "none" or "clamav" (clamd over TCP, INSTREAM).
    malware_scanner: Literal["none", "clamav"] = "none"
    clamav_host: str = "localhost"
    clamav_port: int = Field(default=3310, ge=1, le=65535)
    clamav_timeout_seconds: float = Field(default=30, gt=0, le=300)

    # --- Redis (rate limiting) ---
    redis_url: str = "redis://localhost:6379/0"
    # If Redis is down, requests are allowed (fail open) and a warning is logged.
    rate_limit_enabled: bool = True
    login_rate_limit_per_ip: int = Field(default=20, ge=1)  # attempts per minute per IP
    login_failures_per_account: int = Field(default=5, ge=1)  # failures per 15 min per email
    register_rate_limit_per_ip: int = Field(default=10, ge=1)  # sign-ups per hour per IP

    # --- Documents ---
    storage_dir: str = "./data/uploads"
    max_upload_mb: int = Field(default=20, ge=1, le=200)
    chunk_size: int = Field(default=1200, ge=200, le=8000)  # characters
    chunk_overlap: int = Field(default=200, ge=0, le=2000)  # characters

    # --- Embeddings ---
    # "hashing" = deterministic, offline, NOT semantic (dev/tests). "openai" = real embeddings.
    embedding_provider: Literal["hashing", "openai"] = "hashing"
    embedding_model: str = "text-embedding-3-small"
    openai_api_key: SecretStr | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    embedding_batch_size: int = Field(default=64, ge=1, le=512)
    embedding_timeout_seconds: float = Field(default=30, gt=0, le=300)

    # --- Retrieval and answers (RAG) ---
    # "extractive" = offline, no LLM: quotes the best-matching sentences from the sources.
    # "openai" = an OpenAI-compatible chat model writes the answer from the sources.
    answer_provider: Literal["extractive", "openai"] = "extractive"
    chat_model: str = "gpt-4o-mini"
    chat_timeout_seconds: float = Field(default=60, gt=0, le=300)
    chat_max_output_tokens: int = Field(default=700, ge=50, le=4000)
    retrieval_candidates: int = Field(default=30, ge=5, le=200)  # per search mode, before fusion
    retrieval_top_k: int = Field(default=6, ge=1, le=20)  # passages given to the answer step
    # Passages below this cosine similarity count as evidence only if they also match keywords.
    retrieval_min_similarity: float = Field(default=0.3, ge=0, le=1)
    chat_rate_limit_per_user: int = Field(default=30, ge=1)  # questions per minute

    # --- Agents and approvals ---
    # "rules" = offline keyword planner (limited, predictable). "openai" = an LLM writes the
    # plan as JSON; either way the plan is validated against the tool registry.
    agent_planner: Literal["rules", "openai"] = "rules"
    agent_max_steps: int = Field(default=5, ge=1, le=10)
    approval_ttl_hours: int = Field(default=24, ge=1, le=720)
    agent_rate_limit_per_user: int = Field(default=10, ge=1)  # new runs per minute

    # --- Incident investigation (Phase 9) ---
    # Who writes hypotheses: "rules" = offline correlation rules, "openai" = an LLM reads the
    # evidence summaries. Either way every hypothesis must cite evidence that exists.
    incident_analyzer: Literal["rules", "openai"] = "rules"
    incident_max_window_hours: int = Field(default=168, ge=1, le=720)
    incident_rate_limit_per_user: int = Field(default=10, ge=1)  # investigations per minute

    # --- Integrations (Phase 6) ---
    # Encrypts connector credentials at rest. Generate one with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    encryption_key: SecretStr = SecretStr(DEV_ENCRYPTION_KEY)
    # Connectors may only call these hosts (protects against SSRF through a configured URL).
    integration_allowed_hosts: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["localhost", "127.0.0.1", "mock-services"]
    )
    integration_timeout_seconds: float = Field(default=10, gt=0, le=120)
    integration_max_attempts: int = Field(default=3, ge=1, le=10)
    integration_retry_base_seconds: float = Field(default=0.5, ge=0, le=30)
    integration_max_retry_after_seconds: float = Field(default=10, ge=0, le=300)
    # Base URL other systems use to reach this API (for webhook URLs).
    public_api_url: str = "http://localhost:8000"

    # --- Events (Phase 7) ---
    # Domain events are written to a PostgreSQL outbox in the same transaction as the
    # change, relayed to a Redis stream, and handled by consumer groups.
    events_enabled: bool = True
    event_stream_key: str = "nexusai:events"
    event_stream_maxlen: int = Field(default=100_000, ge=1000)  # approximate trimming
    event_max_attempts: int = Field(default=5, ge=1, le=20)  # then dead-lettered
    event_retry_base_seconds: float = Field(default=10.0, ge=0)  # 10 s, 20 s, 40 s, ...
    event_claim_idle_seconds: int = Field(default=60, ge=0)  # reclaim from crashed consumers
    event_batch_size: int = Field(default=50, ge=1, le=500)
    webhook_delivery_timeout_seconds: float = Field(default=5, gt=0, le=30)

    # --- Observability (Phase 8) ---
    # Traces go to any OTLP/HTTP endpoint (Jaeger, Tempo, an OpenTelemetry Collector).
    # Empty = tracing off (no spans are recorded or exported).
    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "nexusai-api"
    otel_sample_ratio: float = Field(default=1.0, ge=0, le=1)
    # Prometheus metrics at /metrics. If a token is set, scrapers must send it as a Bearer token.
    metrics_enabled: bool = True
    metrics_token: SecretStr = SecretStr("")
    # The worker serves its own /metrics on this port (0 = off).
    worker_metrics_port: int = Field(default=9101, ge=0, le=65535)
    # Estimated LLM cost: USD per 1M tokens, as {"model": [input, output]}. Unknown models cost 0.
    llm_prices_usd_per_million: dict[str, tuple[float, float]] = Field(
        default_factory=lambda: {
            "gpt-4o-mini": (0.15, 0.60),
            "gpt-4o": (2.50, 10.00),
            "gpt-4.1-mini": (0.40, 1.60),
        }
    )

    # --- Background worker ---
    worker_poll_seconds: float = Field(default=1.0, gt=0, le=60)
    job_max_attempts: int = Field(default=3, ge=1, le=10)
    job_retry_base_seconds: float = Field(default=5.0, ge=0)
    job_lock_timeout_seconds: int = Field(default=300, ge=10)  # reclaim jobs from crashed workers
    # Touched by the worker on every loop; docker-compose's healthcheck reads its age.
    worker_heartbeat_file: str = "/tmp/nexus-worker-heartbeat"

    @model_validator(mode="after")
    def check_documents_and_embeddings(self) -> "Settings":
        if self.chunk_overlap >= self.chunk_size:
            raise ValueError("chunk_overlap must be smaller than chunk_size")
        uses_openai = "openai" in (
            self.embedding_provider,
            self.answer_provider,
            self.agent_planner,
            self.incident_analyzer,
        )
        if uses_openai and not self.openai_api_key:
            raise ValueError("NEXUS_OPENAI_API_KEY is required when an OpenAI provider is selected")
        return self

    @model_validator(mode="after")
    def check_production_security(self) -> "Settings":
        if self.environment in ("staging", "production"):
            secret = self.jwt_secret.get_secret_value()
            if secret == DEV_JWT_SECRET or len(secret) < 32:
                raise ValueError("Set NEXUS_JWT_SECRET to a random value of at least 32 characters")
            if not self.cookie_secure:
                raise ValueError("NEXUS_COOKIE_SECURE must be true in staging/production")
            if self.encryption_key.get_secret_value() == DEV_ENCRYPTION_KEY:
                raise ValueError("Set NEXUS_ENCRYPTION_KEY to a generated Fernet key")
            # docker compose's local default; a real deployment generates one (Terraform does).
            if self.database_url.hosts()[0].get("password") in (None, "", "nexus"):
                raise ValueError("Set a real database password in NEXUS_DATABASE_URL")
        return self

    @field_validator("database_url")
    @classmethod
    def require_async_driver(cls, value: PostgresDsn) -> PostgresDsn:
        if value.scheme != "postgresql+asyncpg":
            raise ValueError("database_url must use the 'postgresql+asyncpg' driver")
        return value

    @field_validator("integration_allowed_hosts", "sso_allowed_hosts", mode="before")
    @classmethod
    def split_hosts(cls, value: object) -> object:
        if isinstance(value, str):
            return [h.strip().lower() for h in value.split(",") if h.strip()]
        return value

    @field_validator("encryption_key")
    @classmethod
    def valid_fernet_key(cls, value: SecretStr) -> SecretStr:
        from cryptography.fernet import Fernet

        try:
            Fernet(value.get_secret_value().encode())
        except (ValueError, TypeError):
            raise ValueError(
                "NEXUS_ENCRYPTION_KEY must be a Fernet key (32 url-safe base64 bytes)"
            ) from None
        return value

    @field_validator("cors_origins", mode="before")
    @classmethod
    def split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            if value.strip().startswith("["):
                return json.loads(value)
            return [origin.strip() for origin in value.split(",") if origin.strip()]
        return value

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
