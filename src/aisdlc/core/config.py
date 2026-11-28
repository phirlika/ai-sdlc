"""Settings, limits and the secret wrapper.

Each database role has its own settings file, `.env.<role>`, and a command loads only
its own. Passwords come from that file alone, never from the process environment.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROLES = ("admin", "owner", "host")
_ADMIN_ONLY_KEYS = ("POSTGRES_PASSWORD", "AISDLC_OWNER_DB_PASSWORD", "AISDLC_HOST_DB_PASSWORD")


class ConfigError(Exception):
    """Messages name keys and line numbers, never values."""


class Secret:
    """Holds a credential so that it cannot be printed or serialized by accident."""

    __slots__ = ("__value",)

    def __init__(self, value: str) -> None:
        self.__value = value

    def reveal(self) -> str:
        return self.__value

    def __repr__(self) -> str:
        return "Secret(<redacted>)"

    def __str__(self) -> str:
        return "<redacted>"

    def __format__(self, spec: str) -> str:
        return format("<redacted>", spec)

    def __reduce__(self):
        raise TypeError("a Secret cannot be serialized")

    def __copy__(self) -> Secret:
        return self

    def __deepcopy__(self, memo: dict) -> Secret:
        return self


@dataclass(frozen=True)
class Limits:
    """Defaults from plan.md "Constraints". Override with AISDLC_<NAME> in a settings file."""

    claim_renew_seconds: int = 15
    claim_expiry_seconds: int = 60
    delivery_attempts: int = 5
    delivery_timeout_seconds: int = 10
    review_limit: int = 3
    rate_limit_attempts: int = 5
    step_time_limit_seconds: int = 900
    step_failure_limit: int = 3
    step_unfinished_limit: int = 10
    approval_reminder_seconds: int = 4 * 3600
    approval_park_seconds: int = 72 * 3600
    watchdog_interval_seconds: int = 1
    idle_transaction_seconds: int = 5
    lock_timeout_seconds: int = 5
    statement_timeout_seconds: int = 15
    run_cap_usd: Decimal = Decimal("2")
    month_cap_usd: Decimal = Decimal("50")


@dataclass(frozen=True)
class Settings:
    role: str
    db_host: str
    db_port: int
    db_name: str
    db_password: Secret
    state_dir: Path
    limits: Limits = field(default_factory=Limits)
    owner_name: str | None = None
    repository: str | None = None
    tracker_url: str | None = None  # the dispatcher needs it
    owner_db_password: Secret | None = None
    host_db_password: Secret | None = None

    @property
    def db_user(self) -> str:
        return f"aisdlc_{self.role}"


def _parse(path: Path) -> dict[str, str]:
    try:
        text = path.read_text()
    except OSError as error:
        raise ConfigError(f"cannot read settings file {path.name}") from error
    values: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition("=")
        if not separator:
            raise ConfigError(f"{path.name} line {number}: expected KEY=VALUE")
        values[key.strip()] = value.strip()
    return values


def _number(values: dict[str, str], key: str, kind: type):
    try:
        number = kind(values[key])
    except (ValueError, InvalidOperation):
        # `from None`: the original error would repeat the value.
        raise ConfigError(f"{key} is not a valid number") from None
    if not number > 0:
        raise ConfigError(f"{key} must be greater than zero")
    return number


def _limits(values: dict[str, str]) -> Limits:
    chosen = {}
    for item in fields(Limits):
        key = f"AISDLC_{item.name.upper()}"
        if key in values:
            chosen[item.name] = _number(values, key, type(item.default))
    return Limits(**chosen)


def load_settings(role: str, env_dir: Path | str = ".") -> Settings:
    if role not in ROLES:
        raise ConfigError(f"unknown role {role!r}")
    env_dir = Path(env_dir)
    path = env_dir / f".env.{role}"
    values = _parse(path)

    def required(key: str) -> str:
        if not values.get(key):
            raise ConfigError(f"{path.name} is missing {key}")
        return values[key]

    extra: dict[str, object] = {}
    if role == "admin":
        password = required("POSTGRES_PASSWORD")
        extra["owner_db_password"] = Secret(required("AISDLC_OWNER_DB_PASSWORD"))
        extra["host_db_password"] = Secret(required("AISDLC_HOST_DB_PASSWORD"))
    else:
        foreign = [key for key in _ADMIN_ONLY_KEYS if key in values]
        if foreign:
            raise ConfigError(f"{path.name} must not contain {', '.join(foreign)}")
        password = required("AISDLC_DB_PASSWORD")
    if role == "owner":
        extra["owner_name"] = required("AISDLC_OWNER_NAME")
    if values.get("AISDLC_REPOSITORY"):
        extra["repository"] = values["AISDLC_REPOSITORY"]
    if values.get("AISDLC_TRACKER_URL"):
        extra["tracker_url"] = values["AISDLC_TRACKER_URL"]

    state_dir = Path(required("AISDLC_STATE_DIR"))
    if not state_dir.is_absolute():
        state_dir = env_dir.resolve() / state_dir
    required("AISDLC_DB_PORT")
    return Settings(
        role=role,
        db_host=required("AISDLC_DB_HOST"),
        db_port=_number(values, "AISDLC_DB_PORT", int),
        db_name=required("AISDLC_DB_NAME"),
        db_password=Secret(password),
        state_dir=state_dir,
        limits=_limits(values),
        **extra,
    )
