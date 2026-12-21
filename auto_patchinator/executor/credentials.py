"""Credentials, read from the environment or the project's .env (gitignored):

  AP_USERNAME / AP_PASSWORD               the PAS login, also used for the 'su' step
  SPLUNK_API_USER / SPLUNK_API_PASSWORD   Splunk admin, for `splunk ... -auth` (pretest,
                                          scheduler wait, captain transfer/revert, sync check)
  STREAMSETS_API_USER / _PASSWORD         prdmilbbspkfw02's pipeline stop/start

Never hardcode these values and never log them (every credentials class redacts its
repr). This module only reads and writes .env; asking the operator is the front end's
job: ui/terminal.py prompts in the console, the GUI's Settings tab is a form. Both save
through save_env_values()."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Credentials:
    username: str
    password: str

    def __repr__(self) -> str:  # avoid accidental leakage via logging/repr
        return f"Credentials(username={self.username!r}, password='***')"


@dataclass(frozen=True)
class SplunkApiCredentials:
    """Splunk admin credentials. Everything that consumes them runs `splunk ... -auth
    user:password` over SSH, so username + password are what count; a bare token is
    loaded but no command path uses it."""

    token: str | None = None
    username: str | None = None
    password: str | None = None

    def __repr__(self) -> str:  # avoid accidental leakage via logging/repr
        return (
            f"SplunkApiCredentials(username={self.username!r}, "
            f"token={'***' if self.token else None!r}, "
            f"password={'***' if self.password else None!r})"
        )

    @property
    def configured(self) -> bool:
        return bool(self.token) or bool(self.username and self.password)


@dataclass(frozen=True)
class StreamSetsApiCredentials:
    """StreamSets Data Collector REST API auth for prdmilbbspkfw02's pipeline
    stop/start automation (HOST_OVERRIDES in actions/sequences.py). HTTP Basic auth
    only (username/password) - matches the working curl commands verified live against
    a real pipeline on that host, 2026-09-22; no token support observed/used there.
    """

    username: str | None = None
    password: str | None = None

    def __repr__(self) -> str:  # avoid accidental leakage via logging/repr
        return (
            f"StreamSetsApiCredentials(username={self.username!r}, "
            f"password={'***' if self.password else None!r})"
        )

    @property
    def configured(self) -> bool:
        return bool(self.username and self.password)


def load_env(override: bool = False) -> None:
    """Load .env (current directory) into os.environ. override=True lets the file win
    over values already in the environment - used after the GUI saved new ones."""
    try:
        from dotenv import load_dotenv  # type: ignore[import]
        load_dotenv(override=override)
    except ImportError:
        pass


def pas_credentials_from_env() -> Credentials | None:
    """The PAS login from AP_USERNAME/AP_PASSWORD, or None when either is missing."""
    load_env()
    username = os.environ.get("AP_USERNAME", "").strip()
    password = os.environ.get("AP_PASSWORD", "")
    if username and password:
        return Credentials(username=username, password=password)
    return None


def load_splunk_api_credentials() -> SplunkApiCredentials | None:
    """Load Splunk REST API credentials from the environment/.env, if configured.

    Returns None (never prompts) if neither a token nor a username+password pair is
    set - callers should treat that as "the feature needing these isn't available yet".
    """
    load_env()
    token = os.environ.get("SPLUNK_API_TOKEN", "").strip() or None
    username = os.environ.get("SPLUNK_API_USER", "").strip() or None
    password = os.environ.get("SPLUNK_API_PASSWORD", "") or None
    creds = SplunkApiCredentials(token=token, username=username, password=password)
    return creds if creds.configured else None


def load_streamsets_api_credentials() -> StreamSetsApiCredentials | None:
    """Load StreamSets Data Collector REST API credentials from the environment/.env,
    if configured. Returns None (never prompts) if username+password aren't both set -
    callers should treat that as "the feature needing these isn't available yet",
    same convention as load_splunk_api_credentials."""
    load_env()
    username = os.environ.get("STREAMSETS_API_USER", "").strip() or None
    password = os.environ.get("STREAMSETS_API_PASSWORD", "") or None
    creds = StreamSetsApiCredentials(username=username, password=password)
    return creds if creds.configured else None


# Every credential field this tool actually consumes for something - deliberately
# excludes SPLUNK_API_TOKEN: every feature that uses Splunk API credentials needs the
# `-auth user:password` CLI form (preflight's checks, SCHEDULER_WAIT, CAPTAIN_TRANSFER/
# REVERT, all run `splunk show .../splunk bootstrap ... -auth`), never a bare token -
# prompting for a field nothing reads would just be noise.
ENV_CREDENTIAL_FIELDS: tuple[str, ...] = (
    "AP_USERNAME",
    "AP_PASSWORD",
    "SPLUNK_API_USER",
    "SPLUNK_API_PASSWORD",
    "STREAMSETS_API_USER",
    "STREAMSETS_API_PASSWORD",
)

# Per-field guidance for whoever asks the operator (terminal prompt, GUI form) -
# AP_USERNAME has no sensible default (it's the operator's own PAS/Splunk login), so it
# just gets a hint; SPLUNK_API_USER is virtually always the Splunk admin account here,
# so it gets both a hint and a default that blank input accepts.
FIELD_HINTS: dict[str, str] = {
    "AP_USERNAME": "use your own Splunk login - the same credentials you use day to day",
    "SPLUNK_API_USER": "use the Splunk admin account",
}
FIELD_DEFAULTS: dict[str, str] = {
    "SPLUNK_API_USER": "admin",
}


def is_secret_field(name: str) -> bool:
    return "PASSWORD" in name or "TOKEN" in name


def missing_env_fields() -> list[str]:
    """The ENV_CREDENTIAL_FIELDS that are unset or blank, in their canonical order."""
    load_env()
    return [name for name in ENV_CREDENTIAL_FIELDS if not os.environ.get(name, "").strip()]


def env_field_status() -> list[dict]:
    """For a settings form: every field with whether it is set, its hint and default,
    and its current value for non-secret fields only - secrets are never returned."""
    load_env()
    rows = []
    for name in ENV_CREDENTIAL_FIELDS:
        value = os.environ.get(name, "").strip()
        secret = is_secret_field(name)
        rows.append({
            "name": name,
            "set": bool(value),
            "secret": secret,
            "value": None if secret else value,
            "hint": FIELD_HINTS.get(name),
            "default": FIELD_DEFAULTS.get(name),
        })
    return rows


def save_env_values(values: dict[str, str], env_path: str | Path = ".env") -> None:
    """Write `values` into .env (see write_env_values) and into this process's
    environment, so the running tool uses them straight away. Only known fields."""
    unknown = set(values) - set(ENV_CREDENTIAL_FIELDS)
    if unknown:
        raise ValueError(f"not a credential field: {', '.join(sorted(unknown))}")
    broken = sorted(k for k, v in values.items() if any(c in v for c in "\r\n\0"))
    if broken:
        # A line break would end the KEY=value line and smuggle another one into .env.
        raise ValueError(f"a value cannot contain a line break: {', '.join(broken)}")
    if not values:
        return
    write_env_values(Path(env_path), values)
    os.environ.update(values)


def write_env_values(env_path: Path, values: dict[str, str]) -> None:
    """Updates env_path in place: replaces the value on any existing `KEY=...` line
    for a key in `values`, appends a line for any key not already present, and
    leaves every other line (comments, blank lines, unrelated keys) untouched. If
    env_path doesn't exist yet, starts from .env.example's structure (so comments
    survive) if that's found, or from nothing otherwise. chmod 600 afterwards."""
    if env_path.exists():
        lines = env_path.read_text().splitlines()
    else:
        example = Path(".env.example")
        lines = example.read_text().splitlines() if example.exists() else []

    remaining = dict(values)
    updated = []
    for line in lines:
        stripped = line.strip()
        key = stripped.split("=", 1)[0].strip() if "=" in stripped and not stripped.startswith("#") else None
        if key in remaining:
            updated.append(f"{key}={remaining.pop(key)}")
        else:
            updated.append(line)
    for key, value in remaining.items():
        updated.append(f"{key}={value}")

    env_path.write_text("\n".join(updated) + "\n")
    try:
        env_path.chmod(0o600)
    except OSError:
        pass  # best-effort (e.g. unsupported on this filesystem) - not fatal
