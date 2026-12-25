"""Release-readiness preflight tests.

Covers the active mesh coordinator invariants:
  - development never blocks, even on insecure defaults.
  - staging/production refuses to start when any blocking security invariant
    fails (coordinator token, member session auth, DERP PoP, DERP JWT key,
    DB credentials, DB TLS).
  - pruned contributor/circle checks are absent.
  - a cleanly configured staging/production coordinator starts without error.
"""
from __future__ import annotations

import pytest

from coordinator.app import resolve_cors_origins
from coordinator.config import Settings
from coordinator.services.preflight import enforce_preflight, run_preflight

_DEFAULT_DB = "postgresql+asyncpg://potluck:potluck@localhost:5432/potluck"
_PROD_DB = "postgresql+asyncpg://app:s3cret@db.internal:5432/potluck?ssl=require"
_PROD_DB_NO_TLS = "postgresql+asyncpg://app:s3cret@db.internal:5432/potluck"
_STRONG_TOKEN = "coordinator-secret-0123456789"
_STRONG_DERP_KEY = "derp-hmac-secret-0123456789abcdef"
_DEV_PLACEHOLDER_DERP_KEY = "dev-only-derp-jwt-key-change-me-000000000000000000000000000000000000"


def _settings(
    env: str,
    *,
    derp_pop_required: bool = True,
    db_url: str,
    cors_origins: str = "",
) -> Settings:
    return Settings(
        env=env,
        derp_pop_required=derp_pop_required,
        database_url=db_url,
        cors_origins=cors_origins,
    )


def _insecure(env: str) -> Settings:
    return _settings(env, derp_pop_required=False, db_url=_DEFAULT_DB)


def _remediated(env: str) -> Settings:
    return _settings(env, derp_pop_required=True, db_url=_PROD_DB)


def _set_remediated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POTLUCK_COORDINATOR_TOKEN", _STRONG_TOKEN)
    monkeypatch.setenv("POTLUCK_DERP_JWT_KEY", _STRONG_DERP_KEY)
    monkeypatch.setenv("POTLUCK_SESSION_AUTH_ENABLED", "1")
    monkeypatch.delenv("POTLUCK_DB_LINK_ENCRYPTED", raising=False)


def _clear_secret_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("POTLUCK_COORDINATOR_TOKEN", raising=False)
    monkeypatch.delenv("POTLUCK_DERP_JWT_KEY", raising=False)
    monkeypatch.delenv("POTLUCK_SESSION_AUTH_ENABLED", raising=False)
    monkeypatch.delenv("POTLUCK_DB_LINK_ENCRYPTED", raising=False)


def _by_name(checks):
    return {c.name: c for c in checks}


def test_pruned_contributor_and_circle_checks_are_removed(monkeypatch):
    _set_remediated_env(monkeypatch)
    names = _by_name(run_preflight(_remediated("production")))
    for removed in (
        "require_registered_keys",
        "require_registered_release",
        "verification_probe",
        "circle_link_bind_without_session",
    ):
        assert removed not in names


def test_development_never_blocks_even_when_insecure(monkeypatch):
    _clear_secret_env(monkeypatch)
    checks = enforce_preflight(_insecure("development"))
    names = _by_name(checks)
    assert names["coordinator_auth_token"].status == "fail"
    assert names["member_session_auth"].status == "fail"
    assert names["derp_pop_required"].status == "fail"
    assert names["derp_jwt_key"].status == "fail"
    assert names["database_credentials"].status == "fail"


@pytest.mark.parametrize("env", ["staging", "production"])
def test_production_refuses_to_start_on_insecure_defaults(monkeypatch, env):
    _clear_secret_env(monkeypatch)
    with pytest.raises(RuntimeError) as exc:
        enforce_preflight(_insecure(env))
    msg = str(exc.value)
    assert "coordinator_auth_token" in msg
    assert "member_session_auth" in msg
    assert "derp_pop_required" in msg
    assert "derp_jwt_key" in msg
    assert "database_credentials" in msg


@pytest.mark.parametrize("env", ["staging", "production"])
def test_production_starts_clean_when_remediated(monkeypatch, env):
    _set_remediated_env(monkeypatch)
    checks = enforce_preflight(_remediated(env))
    names = _by_name(checks)
    assert names["coordinator_auth_token"].status == "ok"
    assert names["member_session_auth"].status == "ok"
    assert names["derp_pop_required"].status == "ok"
    assert names["derp_jwt_key"].status == "ok"
    assert names["database_credentials"].status == "ok"
    assert names["database_tls"].status == "ok"


# --- Individual fail-closed security gates in staging/production -------------


@pytest.mark.parametrize("env", ["staging", "production"])
def test_production_refuses_start_when_derp_pop_disabled(monkeypatch, env):
    _set_remediated_env(monkeypatch)
    s = _settings(env, derp_pop_required=False, db_url=_PROD_DB)
    check = _by_name(run_preflight(s))["derp_pop_required"]
    assert check.status == "fail"
    assert check.blocking is True
    with pytest.raises(RuntimeError) as exc:
        enforce_preflight(s)
    assert "derp_pop_required" in str(exc.value)


@pytest.mark.parametrize("env", ["staging", "production"])
def test_production_refuses_start_when_derp_jwt_key_missing(monkeypatch, env):
    _set_remediated_env(monkeypatch)
    monkeypatch.delenv("POTLUCK_DERP_JWT_KEY", raising=False)
    s = _remediated(env)
    check = _by_name(run_preflight(s))["derp_jwt_key"]
    assert check.status == "fail"
    assert check.blocking is True
    with pytest.raises(RuntimeError) as exc:
        enforce_preflight(s)
    assert "derp_jwt_key" in str(exc.value)


def test_production_refuses_start_when_derp_jwt_key_is_dev_placeholder(monkeypatch):
    _set_remediated_env(monkeypatch)
    monkeypatch.setenv("POTLUCK_DERP_JWT_KEY", _DEV_PLACEHOLDER_DERP_KEY)
    s = _remediated("production")
    check = _by_name(run_preflight(s))["derp_jwt_key"]
    assert check.status == "fail"
    assert check.blocking is True
    with pytest.raises(RuntimeError) as exc:
        enforce_preflight(s)
    assert "derp_jwt_key" in str(exc.value)


def test_production_refuses_start_when_coordinator_token_is_dev_placeholder(monkeypatch):
    _set_remediated_env(monkeypatch)
    monkeypatch.setenv("POTLUCK_COORDINATOR_TOKEN", "dev-only-coordinator-token-000000")
    s = _remediated("production")
    check = _by_name(run_preflight(s))["coordinator_auth_token"]
    assert check.status == "fail"
    assert check.blocking is True
    with pytest.raises(RuntimeError) as exc:
        enforce_preflight(s)
    assert "coordinator_auth_token" in str(exc.value)


@pytest.mark.parametrize("env", ["staging", "production"])
def test_production_refuses_start_when_session_auth_disabled(monkeypatch, env):
    _set_remediated_env(monkeypatch)
    monkeypatch.delenv("POTLUCK_SESSION_AUTH_ENABLED", raising=False)
    s = _remediated(env)
    check = _by_name(run_preflight(s))["member_session_auth"]
    assert check.status == "fail"
    assert check.blocking is True
    with pytest.raises(RuntimeError) as exc:
        enforce_preflight(s)
    assert "member_session_auth" in str(exc.value)


def test_weak_secrets_warn_but_do_not_block(monkeypatch):
    _set_remediated_env(monkeypatch)
    monkeypatch.setenv("POTLUCK_COORDINATOR_TOKEN", "short")
    monkeypatch.setenv("POTLUCK_DERP_JWT_KEY", "short")
    checks = enforce_preflight(_remediated("production"))
    names = _by_name(checks)
    assert names["coordinator_auth_token"].status == "warn"
    assert names["derp_jwt_key"].status == "warn"


def test_advisories_warn_in_prod_not_block(monkeypatch):
    _set_remediated_env(monkeypatch)
    names = _by_name(run_preflight(_remediated("production")))
    assert names["cors_dev_origins"].status == "ok"
    assert names["error_reporting"].status == "warn"
    for n in ("cors_dev_origins", "error_reporting", "api_docs_exposed"):
        assert names[n].blocking is False
    assert names["database_tls"].status == "ok"
    assert names["database_tls"].blocking is True


def test_cors_warns_when_localhost_configured_in_prod(monkeypatch):
    _set_remediated_env(monkeypatch)
    s = _settings("production", db_url=_PROD_DB, cors_origins="http://localhost:9999")
    names = _by_name(run_preflight(s))
    assert names["cors_dev_origins"].status == "warn"
    assert names["cors_dev_origins"].blocking is False


def test_advisories_are_ok_in_development(monkeypatch):
    _clear_secret_env(monkeypatch)
    names = _by_name(run_preflight(_insecure("development")))
    for n in ("cors_dev_origins", "database_tls", "error_reporting"):
        assert names[n].status == "ok"


def test_resolve_cors_origins_env_gating():
    base = {"app://.", "file://"}
    vite = {"http://localhost:5173", "http://127.0.0.1:5173"}

    dev = resolve_cors_origins(_settings("development", db_url=_DEFAULT_DB))
    assert base <= set(dev) and vite <= set(dev)

    prod = resolve_cors_origins(_settings("production", db_url=_PROD_DB))
    assert base <= set(prod) and not (vite & set(prod))

    extra = resolve_cors_origins(
        _settings("production", db_url=_PROD_DB, cors_origins="https://a.com, https://b.com")
    )
    assert {"https://a.com", "https://b.com"} <= set(extra)
    assert len(extra) == len(set(extra))


def test_docs_exposure_is_warn_in_dev_ok_in_prod(monkeypatch):
    _set_remediated_env(monkeypatch)
    dev = _by_name(run_preflight(_remediated("development")))["api_docs_exposed"]
    prod = _by_name(run_preflight(_remediated("production")))["api_docs_exposed"]
    assert dev.status == "warn" and dev.blocking is False
    assert prod.status == "ok"


# --- database_tls fail-closed in staging/production --------------------------


def test_db_tls_blocks_prod_without_tls_or_ack(monkeypatch):
    _set_remediated_env(monkeypatch)
    s = _settings("production", db_url=_PROD_DB_NO_TLS)
    check = _by_name(run_preflight(s))["database_tls"]
    assert check.status == "fail"
    assert check.blocking is True
    with pytest.raises(RuntimeError) as exc:
        enforce_preflight(s)
    assert "database_tls" in str(exc.value)


def test_db_tls_ok_when_ssl_require_in_url(monkeypatch):
    _set_remediated_env(monkeypatch)
    s = _settings("production", db_url=_PROD_DB_NO_TLS + "?ssl=require")
    assert _by_name(run_preflight(s))["database_tls"].status == "ok"
    enforce_preflight(s)


def test_db_tls_ok_with_network_encryption_ack(monkeypatch):
    _set_remediated_env(monkeypatch)
    monkeypatch.setenv("POTLUCK_DB_LINK_ENCRYPTED", "1")
    s = _settings("production", db_url=_PROD_DB_NO_TLS)
    assert _by_name(run_preflight(s))["database_tls"].status == "ok"
    enforce_preflight(s)


def test_db_tls_sslmode_is_a_trap_not_tls(monkeypatch):
    _set_remediated_env(monkeypatch)
    s = _settings("production", db_url=_PROD_DB_NO_TLS + "?sslmode=require")
    check = _by_name(run_preflight(s))["database_tls"]
    assert check.status == "fail"
    assert "sslmode" in check.detail.lower()


def test_db_tls_advisory_ok_in_development(monkeypatch):
    _clear_secret_env(monkeypatch)
    s = _settings("development", db_url=_PROD_DB_NO_TLS)
    assert _by_name(run_preflight(s))["database_tls"].status == "ok"
