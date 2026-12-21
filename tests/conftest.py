"""Shared fixtures: in-memory RawSteps, a small inventory, and generated xlsx files."""
from __future__ import annotations

from pathlib import Path

import openpyxl
import pytest

from auto_patchinator.actions.sequences import NodeRole
from auto_patchinator.actions.types import Identity
from auto_patchinator.config.inventory import Host, Inventory
from auto_patchinator.plan.excel_parser import RawStep
from auto_patchinator.actions import sequences

# The real pause between the revert's members and its captain (90 s), kept before the
# fixture below shortens it for every test.
REAL_REVERT_SETTLE_SECONDS = sequences.CAPTAIN_REVERT_SETTLE_SECONDS


@pytest.fixture(autouse=True)
def _no_real_revert_settle(monkeypatch):
    """A plan built in a test ends with the captain revert, whose settle is a plain WAIT:
    run for real it would sleep 90 s in every whole-plan test."""
    monkeypatch.setattr(sequences, "CAPTAIN_REVERT_SETTLE_SECONDS", 0)

PLAN_HEADER = ["Step", "Dependancy", "Applicativo", "Nome", "Gruppo_referente",
               "Stato", "Tipo", "StartDate_Prevista", "EndDate_Prevista", "Note"]

TEAM = "AOM Sky CSO"


def make_raw(step: int, nome: str, referente: str = TEAM, deps: tuple[int, ...] = ()) -> RawStep:
    return RawStep(
        step=step, dependencies=deps, applicativo="Splunk Broadband", nome=nome,
        gruppo_referente=referente, stato=None, tipo=None,
        start_date=None, end_date=None, note=None,
    )


@pytest.fixture
def inventory() -> Inventory:
    """Two-site inventory covering every role, mirroring the real hosts.yaml shape."""
    hosts = {
        "dp01": Host(hostname="dp01", role=NodeRole.DEPLOYER, site="milano"),
        "fw01": Host(hostname="fw01", role=NodeRole.FORWARDER, site="milano"),
        "ix01": Host(hostname="ix01", role=NodeRole.INDEXER, site="milano"),
        "ix02": Host(hostname="ix02", role=NodeRole.INDEXER, site="milano"),
        "shs01": Host(hostname="shs01", role=NodeRole.SEARCH_HEAD_SIMPLE, site="milano"),
        "shx01": Host(hostname="shx01", role=NodeRole.SEARCH_HEAD_STRETCHED, site="milano"),
        "shx02": Host(hostname="shx02", role=NodeRole.SEARCH_HEAD_STRETCHED, site="roma",
                      manual_identities=(Identity.SPLUNK,)),
    }
    return Inventory(hosts=hosts, stretched_sh_sites=("milano", "roma"))


def write_workbook(path: Path, sheets: dict[str, list[list]]) -> Path:
    """Write {sheet_name: rows} to an xlsx file and return its path."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for row in rows:
            ws.append(row)
    wb.save(path)
    return path


@pytest.fixture
def plan_xlsx(tmp_path: Path) -> Path:
    """A minimal rolling-wave plan: stop 1 -> patch (other team) -> start 1."""
    rows = [
        PLAN_HEADER,
        [1, None, "IT-SA", "Comunication: start patching", "IT-SA",
         None, None, None, None, None],
        [2, 1, "Splunk Broadband", "Stop application: Splunk Group 1", TEAM,
         None, None, None, None, None],
        [3, 2, "SO", "OS Patching Group 1", "Sys Unix",
         None, None, None, None, None],
        [4, 3, "Splunk Broadband", "Start application: Splunk Group 1", TEAM,
         None, None, None, None, None],
    ]
    host_rows = [
        ["=SUBTOTAL(3,A3:A6)"],
        ["Computer", "Hostname", "Groups", "Env"],
        ["dp01.sky.local", "dp01", 1, "NO PROD"],
        ["fw01.sky.local", "fw01", 1, "NO PROD"],
        ["foreign01.sky.local", "foreign01", 1, "NO PROD"],  # not in inventory
    ]
    return write_workbook(tmp_path / "plan.xlsx", {"Plan": rows, "List Host NO IT": host_rows})


class FakeOperator:
    """A scripted Operator for engine/session tests. Each question takes the next
    answer from its own queue, or a default when the queue is empty: manual -> DONE,
    KV store clean -> CLEAN, failure -> QUIT (a test that didn't script a failure must
    not loop on retries). Every event and question is recorded, thread-safely."""

    def __init__(self, *, manual=(), failure=(), kvstore=(), proceed=True, resume=False, save=True):
        import threading

        from auto_patchinator.runner.operator import FailureAnswer, KvstoreAnswer, ManualAnswer

        self._lock = threading.Lock()
        self._manual, self._failure, self._kvstore = list(manual), list(failure), list(kvstore)
        self._defaults = (ManualAnswer.DONE, FailureAnswer.QUIT, KvstoreAnswer.CLEAN)
        self.proceed, self.resume, self.save = proceed, resume, save
        self.events: list = []
        self.asked: list[tuple] = []

    def _next(self, queue, default):
        with self._lock:
            return queue.pop(0) if queue else default

    def event(self, event):
        with self._lock:
            self.events.append(event)

    def of(self, cls) -> list:
        with self._lock:
            return [e for e in self.events if isinstance(e, cls)]

    def confirm_manual(self, step, scope, action):
        self.asked.append(("manual", scope, action.name))
        return self._next(self._manual, self._defaults[0])

    def on_failure(self, step, scope, action, action_state):
        self.asked.append(("failure", scope, action.name))
        return self._next(self._failure, self._defaults[1])

    def confirm_kvstore_clean(self, hostname):
        self.asked.append(("kvstore", hostname))
        return self._next(self._kvstore, self._defaults[2])

    def confirm_proceed(self, pretest_ok):
        self.asked.append(("proceed", pretest_ok))
        return self.proceed

    def choose_resume(self, run_id, updated_at):
        self.asked.append(("resume", run_id))
        return self.resume

    def save_on_quit(self, run_id):
        self.asked.append(("save_on_quit", run_id))
        return self.save
