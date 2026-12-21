"""Config surface: B-01 defaults (plan/08, plan/09 §4-8) and the `.env.example` ↔ `Settings` lockstep.

The `.env.example` checks enforce plan/08's "`.env.example` lists every setting with its default",
so a new `Settings` field cannot land without its env-var line (and vice versa).
"""
import dataclasses
import os

import pytest

from service import config
from service.config import Settings

# --- B-01: new settings load the plan defaults, and real env vars take precedence -----------

NEW_DEFAULTS = {
    "runner": "ansible",
    "slot_min": 30,
    "cleanup_min": 10,
    "default_hours": 1,
    "ip_pool": "10.68.1.0-10.68.2.200",
    "early_access": False,
    "health_stale_sec": 120,
    "otel_endpoint": "",
    "max_live_reservations": 1,
    "max_future_reservations": 2,
    "prometheus_url": "http://localhost:9090",
    "reconcile_attempts": 2,
    "authz_secret": "",
    "allow_destructive": False,
    "deploy_vms": True,
    "become_password_file": "",
}

ENV_NAMES = {
    "runner": "DAOLAB_RUNNER",
    "slot_min": "DAOLAB_SLOT_MIN",
    "cleanup_min": "DAOLAB_CLEANUP_MIN",
    "default_hours": "DAOLAB_DEFAULT_HOURS",
    "ip_pool": "DAOLAB_IP_POOL",
    "early_access": "DAOLAB_EARLY_ACCESS",
    "health_stale_sec": "DAOLAB_HEALTH_STALE_SEC",
    "otel_endpoint": "DAOLAB_OTEL_ENDPOINT",
    "max_live_reservations": "DAOLAB_MAX_LIVE_RESERVATIONS",
    "max_future_reservations": "DAOLAB_MAX_FUTURE_RESERVATIONS",
    "prometheus_url": "DAOLAB_PROMETHEUS_URL",
    "reconcile_attempts": "DAOLAB_RECONCILE_ATTEMPTS",
    "authz_secret": "DAOLAB_AUTHZ_SECRET",
    "allow_destructive": "DAOLAB_ALLOW_DESTRUCTIVE",
    "deploy_vms": "DAOLAB_DEPLOY_VMS",
    "become_password_file": "DAOLAB_BECOME_PASSWORD_FILE",
}


def test_new_settings_load_defaults(monkeypatch):
    for env_name in ENV_NAMES.values():
        monkeypatch.delenv(env_name, raising=False)
    s = Settings.from_env()
    for field, expected in NEW_DEFAULTS.items():
        assert getattr(s, field) == expected, field


def test_overridden_values_take_precedence(monkeypatch):
    monkeypatch.setenv("DAOLAB_RUNNER", "mock")
    monkeypatch.setenv("DAOLAB_SLOT_MIN", "45")
    monkeypatch.setenv("DAOLAB_EARLY_ACCESS", "true")
    monkeypatch.setenv("DAOLAB_MAX_FUTURE_RESERVATIONS", "5")
    s = Settings.from_env()
    assert s.runner == "mock"
    assert s.slot_min == 45
    assert s.early_access is True
    assert s.max_future_reservations == 5


# ---------------------------------------------------------------------------
# plan/08: `.env.example` lists every setting with its default (and no strays)
# ---------------------------------------------------------------------------

ENV_EXAMPLE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(config.__file__))), ".env.example")


def _env_example_keys() -> dict:
    keys = {}
    with open(ENV_EXAMPLE) as fh:
        for line in fh:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _value = line.split("=", 1)
                keys[key] = True
    return keys


def test_env_example_lists_every_setting():
    keys = _env_example_keys()
    missing = sorted("DAOLAB_" + f.name.upper() for f in dataclasses.fields(config.Settings)
                     if "DAOLAB_" + f.name.upper() not in keys)
    assert not missing, f".env.example is missing settings: {missing}"


def test_env_example_has_no_unknown_keys():
    known = {"DAOLAB_" + f.name.upper() for f in dataclasses.fields(config.Settings)}
    unknown = sorted(k for k in _env_example_keys() if k not in known)
    assert not unknown, f".env.example lists keys with no Settings field: {unknown}"


# ---------------------------------------------------------------------------
# AUD-13: Settings.from_env() validates ranges at startup and names the variable
# ---------------------------------------------------------------------------

NUMERIC_ENV = (
    "DAOLAB_API_PORT", "DAOLAB_HW_CLASS_LEAD_MIN", "DAOLAB_PROVISION_LEAD_MIN",
    "DAOLAB_ENGINE_INTERVAL_SEC", "DAOLAB_MAX_RETRIES", "DAOLAB_SCHED_HORIZON_HOURS",
    "DAOLAB_SLOT_MIN", "DAOLAB_CLEANUP_MIN", "DAOLAB_DEFAULT_HOURS", "DAOLAB_HEALTH_STALE_SEC",
    "DAOLAB_MAX_LIVE_RESERVATIONS", "DAOLAB_MAX_FUTURE_RESERVATIONS", "DAOLAB_MOCK_STEP_SEC",
    "DAOLAB_JOB_TIMEOUT_SEC", "DAOLAB_TOKEN_TTL_DAYS", "DAOLAB_RECONCILE_ATTEMPTS",
    "DAOLAB_SNAPSHOT_CAP_BYTES", "DAOLAB_SNAPSHOT_QUOTA_PER_USER", "DAOLAB_RESTORE_TIMEOUT_SEC",
)


@pytest.fixture
def clean_env(monkeypatch):
    for name in NUMERIC_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.parametrize("name,bad,allowed", [
    ("DAOLAB_API_PORT", "0", "1..65535"),
    ("DAOLAB_API_PORT", "65536", "1..65535"),
    ("DAOLAB_ENGINE_INTERVAL_SEC", "0", "1..3600"),
    ("DAOLAB_HW_CLASS_LEAD_MIN", "-1", "0..1440"),
    ("DAOLAB_PROVISION_LEAD_MIN", "-1", "0..1440"),
    ("DAOLAB_MAX_RETRIES", "-1", "0..100"),
    ("DAOLAB_RECONCILE_ATTEMPTS", "-1", "0..100"),
    ("DAOLAB_SCHED_HORIZON_HOURS", "0", "1..8760"),
    ("DAOLAB_SLOT_MIN", "0", "1..1440"),
    ("DAOLAB_CLEANUP_MIN", "-1", "0..1440"),
    ("DAOLAB_DEFAULT_HOURS", "0", "1..168"),
    ("DAOLAB_HEALTH_STALE_SEC", "0", "1..86400"),
    ("DAOLAB_MAX_LIVE_RESERVATIONS", "-1", "0..1000"),
    ("DAOLAB_MAX_FUTURE_RESERVATIONS", "-1", "0..1000"),
    ("DAOLAB_MOCK_STEP_SEC", "-0.5", "0..3600"),
    ("DAOLAB_MOCK_STEP_SEC", "nan", "0..3600"),
    ("DAOLAB_JOB_TIMEOUT_SEC", "0", "1..86400"),
    ("DAOLAB_RESTORE_TIMEOUT_SEC", "0", "1..86400"),
    ("DAOLAB_TOKEN_TTL_DAYS", "0", "1..3650"),
    ("DAOLAB_SNAPSHOT_QUOTA_PER_USER", "0", "1..1000"),
    ("DAOLAB_SNAPSHOT_QUOTA_PER_USER", "-3", "1..1000"),
    ("DAOLAB_SNAPSHOT_CAP_BYTES", "0", "1..1099511627776"),
])
def test_an_out_of_range_value_fails_with_the_name_and_the_range(clean_env, name, bad, allowed):
    clean_env.setenv(name, bad)
    with pytest.raises(config.ConfigError) as exc:
        Settings.from_env()
    msg = str(exc.value)
    assert name in msg and allowed in msg, msg
    assert isinstance(exc.value, ValueError)


@pytest.mark.parametrize("name", ["DAOLAB_API_PORT", "DAOLAB_SLOT_MIN", "DAOLAB_MOCK_STEP_SEC",
                                  "DAOLAB_SNAPSHOT_QUOTA_PER_USER"])
def test_a_non_numeric_value_is_named_and_not_echoed(clean_env, name):
    clean_env.setenv(name, "lots-CANARY")
    with pytest.raises(config.ConfigError) as exc:
        Settings.from_env()
    assert name in str(exc.value) and "CANARY" not in str(exc.value)


def test_an_out_of_range_value_is_not_echoed(clean_env):
    clean_env.setenv("DAOLAB_API_PORT", "99999")
    with pytest.raises(config.ConfigError) as exc:
        Settings.from_env()
    assert "99999" not in str(exc.value)


def test_restore_timeout_must_stay_below_the_job_timeout(clean_env):
    clean_env.setenv("DAOLAB_JOB_TIMEOUT_SEC", "600")
    clean_env.setenv("DAOLAB_RESTORE_TIMEOUT_SEC", "600")
    with pytest.raises(config.ConfigError) as exc:
        Settings.from_env()
    msg = str(exc.value)
    assert "DAOLAB_RESTORE_TIMEOUT_SEC" in msg and "DAOLAB_JOB_TIMEOUT_SEC" in msg
    clean_env.setenv("DAOLAB_RESTORE_TIMEOUT_SEC", "599")
    s = Settings.from_env()
    assert (s.restore_timeout_sec, s.job_timeout_sec) == (599, 600)


def test_the_defaults_pass_validation(clean_env):
    s = Settings.from_env()
    assert (s.api_port, s.engine_interval_sec, s.slot_min, s.job_timeout_sec,
            s.restore_timeout_sec, s.snapshot_quota_per_user) == (8080, 60, 30, 1800, 900, 3)


# every value set in tests/, scripts/ and the Makefile (Stage 0 list in FINDINGS.md)
FOUND_VALUES = [
    {"DAOLAB_SLOT_MIN": "45", "DAOLAB_MAX_FUTURE_RESERVATIONS": "5"},       # this file
    {"DAOLAB_MOCK_STEP_SEC": "0.25"},                                       # test_runner
    {"DAOLAB_MOCK_STEP_SEC": "0.2", "DAOLAB_ENGINE_INTERVAL_SEC": "1",
     "DAOLAB_SLOT_MIN": "1"},                                               # test_dashboard_e2e
    {"DAOLAB_SLOT_MIN": "1", "DAOLAB_PROVISION_LEAD_MIN": "1",
     "DAOLAB_HW_CLASS_LEAD_MIN": "1", "DAOLAB_CLEANUP_MIN": "1",
     "DAOLAB_ENGINE_INTERVAL_SEC": "5", "DAOLAB_DEFAULT_HOURS": "1"},       # the showcase script
    {"DAOLAB_API_PORT": "8080"},                                            # the dev script, Makefile
    {"DAOLAB_MOCK_STEP_SEC": "0", "DAOLAB_CLEANUP_MIN": "0", "DAOLAB_MAX_RETRIES": "0",
     "DAOLAB_RECONCILE_ATTEMPTS": "0", "DAOLAB_HW_CLASS_LEAD_MIN": "0",
     "DAOLAB_PROVISION_LEAD_MIN": "0"},                                     # the zero floors
    {"DAOLAB_API_PORT": "65535", "DAOLAB_SNAPSHOT_QUOTA_PER_USER": "1",
     "DAOLAB_TOKEN_TTL_DAYS": "1", "DAOLAB_HEALTH_STALE_SEC": "1"},          # the edges
]


@pytest.mark.parametrize("values", FOUND_VALUES)
def test_every_value_in_use_is_accepted(clean_env, values):
    for name, value in values.items():
        clean_env.setenv(name, value)
    Settings.from_env()
