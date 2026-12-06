"""Env-driven settings. Every field maps 1:1 to a DAOLAB_* variable; .env is
loaded once at import, real environment variables take precedence (dotenv default)."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

@dataclass(frozen=True)
class Settings:
    db_path: str
    api_host: str
    api_port: int
    api_url: str
    token: str
    internal_secret: str
    usecases_dir: str
    setups_dir: str
    inventory: str
    playbooks_dir: str
    dashboard_dir: str
    hw_class_lead_min: int
    provision_lead_min: int
    engine_interval_sec: int
    max_retries: int
    sched_horizon_hours: int
    webhook_url: str
    log_level: str
    runner: str
    slot_min: int
    cleanup_min: int
    default_hours: int
    ip_pool: str
    early_access: bool
    health_stale_sec: int
    otel_endpoint: str
    max_live_reservations: int
    max_future_reservations: int
    mock_step_sec: float
    mock_fail: str
    job_timeout_sec: int
    token_ttl_days: int
    prometheus_url: str
    reconcile_attempts: int
    authz_secret: str
    artifacts_dir: str
    otel_agent_endpoint: str
    allow_destructive: bool
    deploy_vms: bool
    become_password_file: str
    deployable: tuple[str, ...]
    xo_url: str
    xo_token_file: str
    age_bin: str
    age_keygen_bin: str
    identity_file: str
    ticket_dir: str
    snapshot_root: str
    snapshot_cap_bytes: int
    snapshot_quota_per_user: int
    ssh_known_hosts: str
    restore_timeout_sec: int
    tripwire_dir: str

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get

        def flag(name: str, default: str = "false") -> bool:
            return env(name, default).strip().lower() in ("1", "true", "yes", "on")

        return cls(
            db_path=env("DAOLAB_DB_PATH", "./daolab.db"),
            api_host=env("DAOLAB_API_HOST", "0.0.0.0"),
            api_port=int(env("DAOLAB_API_PORT", "8080")),
            api_url=env("DAOLAB_API_URL", "http://localhost:8080"),
            token=env("DAOLAB_TOKEN", ""),
            internal_secret=env("DAOLAB_INTERNAL_SECRET", ""),
            usecases_dir=env("DAOLAB_USECASES_DIR", "./usecases"),
            setups_dir=env("DAOLAB_SETUPS_DIR", "./setups"),
            inventory=env("DAOLAB_INVENTORY", "./inventory/hosts.yml"),
            playbooks_dir=env("DAOLAB_PLAYBOOKS_DIR", "./playbooks"),
            dashboard_dir=env("DAOLAB_DASHBOARD_DIR", "./dashboard"),
            hw_class_lead_min=int(env("DAOLAB_HW_CLASS_LEAD_MIN", "15")),
            provision_lead_min=int(env("DAOLAB_PROVISION_LEAD_MIN", "5")),
            engine_interval_sec=int(env("DAOLAB_ENGINE_INTERVAL_SEC", "60")),
            max_retries=int(env("DAOLAB_MAX_RETRIES", "3")),
            sched_horizon_hours=int(env("DAOLAB_SCHED_HORIZON_HOURS", "168")),
            webhook_url=env("DAOLAB_WEBHOOK_URL", ""),
            log_level=env("DAOLAB_LOG_LEVEL", "INFO"),
            runner=env("DAOLAB_RUNNER", "ansible"),
            slot_min=int(env("DAOLAB_SLOT_MIN", "30")),
            cleanup_min=int(env("DAOLAB_CLEANUP_MIN", "10")),
            default_hours=int(env("DAOLAB_DEFAULT_HOURS", "1")),
            ip_pool=env("DAOLAB_IP_POOL", "10.68.1.0-10.68.2.200"),
            early_access=flag("DAOLAB_EARLY_ACCESS"),
            health_stale_sec=int(env("DAOLAB_HEALTH_STALE_SEC", "120")),
            otel_endpoint=env("DAOLAB_OTEL_ENDPOINT", ""),
            max_live_reservations=int(env("DAOLAB_MAX_LIVE_RESERVATIONS", "1")),
            max_future_reservations=int(env("DAOLAB_MAX_FUTURE_RESERVATIONS", "2")),
            mock_step_sec=float(env("DAOLAB_MOCK_STEP_SEC", "5")),
            mock_fail=env("DAOLAB_MOCK_FAIL", ""),
            job_timeout_sec=int(env("DAOLAB_JOB_TIMEOUT_SEC", "1800")),
            token_ttl_days=int(env("DAOLAB_TOKEN_TTL_DAYS", "90")),
            prometheus_url=env("DAOLAB_PROMETHEUS_URL", "http://localhost:9090"),
            reconcile_attempts=int(env("DAOLAB_RECONCILE_ATTEMPTS", "2")),
            authz_secret=env("DAOLAB_AUTHZ_SECRET", ""),
            artifacts_dir=env("DAOLAB_ARTIFACTS_DIR", "./var/jobs"),
            otel_agent_endpoint=env("DAOLAB_OTEL_AGENT_ENDPOINT", ""),
            allow_destructive=flag("DAOLAB_ALLOW_DESTRUCTIVE"),
            deploy_vms=flag("DAOLAB_DEPLOY_VMS", "true"),
            become_password_file=env("DAOLAB_BECOME_PASSWORD_FILE", ""),
            deployable=tuple(n.strip() for n in env("DAOLAB_DEPLOYABLE", "").split(",") if n.strip()),
            # B-93: the use cases' VMs are made through Xen Orchestra (scripts/run/xo.sh)
            xo_url=env("DAOLAB_XO_URL", "https://127.0.0.1:8443/rest/v0"),
            xo_token_file=env("DAOLAB_XO_TOKEN_FILE", ""),
            # X-AGE: the pinned age v1.1.1 CLI (deploy/age/install-age.sh). Paths, not secrets.
            age_bin=env("DAOLAB_AGE_BIN", "age"),
            age_keygen_bin=env("DAOLAB_AGE_KEYGEN_BIN", "age-keygen"),
            identity_file=env("DAOLAB_IDENTITY_FILE", "~/.config/daolab/age-identity.txt"),
            ticket_dir=env("DAOLAB_TICKET_DIR", "/run/daolab/tickets"),
            # B-109c: where the sealed snapshots live (u<uid>/<public_id>.{age,key.age,hdr.json},
            # dirs 0700, files 0600) and the cap on the raw tar stream of one capture (E-8).
            # A path and a number, not secrets.
            snapshot_root=env("DAOLAB_SNAPSHOT_ROOT", "./var/snapshots"),
            snapshot_cap_bytes=_cap_bytes(env("DAOLAB_SNAPSHOT_CAP_BYTES", "536870912")),
            snapshot_quota_per_user=int(env("DAOLAB_SNAPSHOT_QUOTA_PER_USER", "3")),
            # B-110: the restore runs its DPU script over plain ssh (S on stdin, errata E-5) with
            # strict host key checking against this known_hosts file (Ansible's default today),
            # and stops it after restore_timeout_sec (must stay below job_timeout_sec). A path
            # and a number, not secrets.
            ssh_known_hosts=env("DAOLAB_SSH_KNOWN_HOSTS", "~/.ssh/known_hosts"),
            restore_timeout_sec=int(env("DAOLAB_RESTORE_TIMEOUT_SEC", "900")),
            # B-112b-2: the controller's tripwire baselines, one file per hw_class
            # (deploy/tripwire/README.md). A path, not a secret.
            tripwire_dir=env("DAOLAB_TRIPWIRE_DIR", "./deploy/tripwire"),
        )

def _cap_bytes(text: str) -> int:
    value = int(text)
    if not 1 <= value <= 2 ** 40:
        raise ValueError(f"DAOLAB_SNAPSHOT_CAP_BYTES must be 1 .. 2**40, got {value}")
    return value

# F-5-1b: load_dotenv() copied .env into os.environ, and ansible-runner writes the whole process
# environment to artifacts/<ident>/command at the start of every run (no switch for it). The
# secret values live in `settings` from here on; nothing reads them from the environment again
# (child processes get files instead: F-5-1's secret file, DAOLAB_XO_TOKEN_FILE, the
# become-password file), so they leave the environment.
SECRET_ENV = ("DAOLAB_INTERNAL_SECRET", "DAOLAB_AUTHZ_SECRET", "DAOLAB_TOKEN")

def scrub_secret_env() -> None:
    for name in SECRET_ENV:
        os.environ.pop(name, None)

settings = Settings.from_env()
scrub_secret_env()
