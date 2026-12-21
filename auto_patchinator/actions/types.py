"""Core action data model shared by sequence templates, the executor and the state store."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Identity(str, Enum):
    """Which SSH identity an action must run as."""

    SPLUNK = "splunk"
    ROOT = "root"


class ActionKind(str, Enum):
    """How the executor should run the action."""

    PLAIN = "plain"
    INTERACTIVE = "interactive"
    MANUAL = "manual"
    WAIT = "wait"
    SCHEDULER_WAIT = "scheduler_wait"  # poll until this search head is actually receiving delegated searches
    STREAMSETS_PIPELINE = "streamsets_pipeline"  # POST start/stop, then poll status until target or timeout
    CAPTAIN_TRANSFER = "captain_transfer"  # set a static captain cluster-wide, then poll to confirm
    CAPTAIN_REVERT = "captain_revert"  # re-enable dynamic election cluster-wide + bootstrap, then poll to confirm
    SHC_SYNC_CHECK = "shc_sync_check"  # read-only: is every stretched SH registered + in sync? else suggest the resync


# The parts of the end-of-wave captain revert, in order (a 90 s WAIT sits between the
# first two): election back on the other members, then on the temporary captain, the
# bootstrap from it, and the poll that confirms a dynamic captain.
REVERT_PHASES = ("members", "captain", "bootstrap", "confirm")


@dataclass(frozen=True)
class ExpectStep:
    """One send/expect pair in an interactive command sequence."""

    send: str
    expect: str | None = None


DEFAULT_COMMAND_TIMEOUT = 60  # seconds; override per action for slow commands (splunk stop/start use 900)


@dataclass(frozen=True)
class Action:
    """A single, idempotent unit of work targeting one node."""

    name: str
    kind: ActionKind
    identity: Identity | None = None
    command: str | None = None
    script: tuple[ExpectStep, ...] = field(default_factory=tuple)
    wait_seconds: int | None = None
    poll_interval_seconds: int | None = None
    note: str | None = None
    timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT
    pipeline_id: str | None = None
    pipeline_label: str | None = None
    target_status: str | None = None
    captain_host: str | None = None
    cluster_hostnames: tuple[str, ...] | None = None
    # CAPTAIN_REVERT only: which of its parts this action is (REVERT_PHASES). The revert
    # is a run of separate actions, so each part has its own state, retry and skip.
    revert_phase: str | None = None

    def __post_init__(self) -> None:
        if self.kind == ActionKind.PLAIN and not self.command:
            raise ValueError(f"action {self.name!r}: PLAIN action requires a command")
        if self.kind == ActionKind.INTERACTIVE and not self.script:
            raise ValueError(f"action {self.name!r}: INTERACTIVE action requires a script")
        if self.kind == ActionKind.WAIT and self.wait_seconds is None:
            raise ValueError(f"action {self.name!r}: WAIT action requires wait_seconds")
        if self.kind == ActionKind.SCHEDULER_WAIT and self.poll_interval_seconds is None:
            raise ValueError(f"action {self.name!r}: SCHEDULER_WAIT action requires poll_interval_seconds")
        if self.kind == ActionKind.STREAMSETS_PIPELINE and (
            not self.pipeline_id or not self.target_status or self.poll_interval_seconds is None
        ):
            raise ValueError(
                f"action {self.name!r}: STREAMSETS_PIPELINE action requires pipeline_id, "
                "target_status, and poll_interval_seconds"
            )
        # captain_host is the member asked first for `show shcluster-status` when the kind
        # is SHC_SYNC_CHECK (the temporary captain: a host on the untouched site).
        if self.kind in (
            ActionKind.CAPTAIN_TRANSFER, ActionKind.CAPTAIN_REVERT, ActionKind.SHC_SYNC_CHECK
        ) and (not self.captain_host or not self.cluster_hostnames or self.poll_interval_seconds is None):
            raise ValueError(
                f"action {self.name!r}: {self.kind.value} action requires captain_host, "
                "cluster_hostnames, and poll_interval_seconds"
            )
        if self.kind == ActionKind.CAPTAIN_REVERT and self.revert_phase not in REVERT_PHASES:
            raise ValueError(
                f"action {self.name!r}: CAPTAIN_REVERT action requires revert_phase, one of {REVERT_PHASES}"
            )
        if (
            self.kind
            in (
                ActionKind.PLAIN,
                ActionKind.INTERACTIVE,
                ActionKind.SCHEDULER_WAIT,
                ActionKind.STREAMSETS_PIPELINE,
                ActionKind.CAPTAIN_TRANSFER,
                ActionKind.CAPTAIN_REVERT,
                ActionKind.SHC_SYNC_CHECK,
            )
            and self.identity is None
        ):
            raise ValueError(f"action {self.name!r}: {self.kind.value} action requires an identity")
