from __future__ import annotations

import functools

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _lenient_bool(value: object, default: bool = False) -> bool:
    """Read a switch the way an operator writes it. Anything that is not a
    clear yes or no gives the default, so a stray value cannot weaken a
    fail-closed default or stop boot."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    # Database
    database_url: str = "postgresql+asyncpg://potluck:potluck@localhost:5432/potluck"

    # Server
    port: int = 8400
    env: str = "development"

    # Extra CORS origins (comma-separated) the coordinator should accept beyond
    # the always-on packaged-app origins. The Vite dev origins are added
    # automatically in development; set this for any production web client.
    cors_origins: str = ""

    # Sentry - empty string disables SDK init
    sentry_dsn: str = ""

    # DERP-token proof-of-possession (POST /mesh/derp-token).
    # Secure by default (True): every caller must prove possession of its
    # registered Ed25519 signing_public_key via `nonce` + `signature`, so a
    # party holding only the non-secret `wg_public_key` cannot mint DERP JWTs
    # or hijack another node's relay slot. Operators may explicitly opt out
    # (`POTLUCK_DERP_POP_REQUIRED=false` or legacy `DERP_POP_REQUIRED=false`)
    # only for local/legacy testing; staging/production preflight fails closed
    # whenever this is disabled.
    derp_pop_required: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "POTLUCK_DERP_POP_REQUIRED",
            "DERP_POP_REQUIRED",
            "derp_pop_required",
        ),
    )

    @field_validator("derp_pop_required", mode="before")
    @classmethod
    def _derp_pop_is_fail_closed_bool(cls, v: object) -> bool:
        return _lenient_bool(v, default=True)

    @field_validator("env")
    @classmethod
    def validate_env(cls, v: str) -> str:
        allowed = {"development", "staging", "production"}
        if v not in allowed:
            raise ValueError(f"env must be one of {allowed}, got {v!r}")
        return v


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings instance. Call once per process."""
    return Settings()
