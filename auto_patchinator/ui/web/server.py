"""The browser GUI: `auto-patchinator gui`.

Local only. The server binds 127.0.0.1 and every request must carry the access token
printed at start: the first page load has it in the URL (`?t=...`), which sets a
cookie; the page then sends it as the X-AP-Token header. Changes (POST/PUT) need the
header itself, a cookie alone is not enough, so another web page open in the same
browser cannot trigger them (CSRF). The Host header must be this server's (DNS
rebinding). Passwords never leave the server: the settings API says which fields are
set, never their values.

One activity at a time - a wave run, a health check or a connectivity check - runs in
a background thread; starting a second one gets 409. The page follows it through the
event stream (GET /api/events, server-sent events, replayable from any event number)
and answers the run's questions with POST /api/questions/{id}. The run itself is the
terminal's: the same RunSession and RunEngine (app/session.py), with a WebOperator.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import secrets
import socket
import threading
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.datastructures import MutableHeaders

from auto_patchinator import __version__
from auto_patchinator.app.checks import HEALTHCHECK_CHOICES, IDENTITY_CHOICES, run_connectivity_check, run_health_check
from auto_patchinator.app.session import (
    DEFAULT_DRY_RUN_SECONDS, MAX_DRY_RUN_SECONDS, RunOptions, RunSession, run_state_dir,
)
from auto_patchinator.app.wave import DEFAULT_TEAM_FILTERS, describe_plan, prepare_wave
from auto_patchinator.config.inventory import Inventory, load_inventory
from auto_patchinator.config.paths import PLANS_DIR, discover_plans, resolve_inventory_path
from auto_patchinator.errors import UserFacingError
from auto_patchinator.executor.credentials import (
    Credentials,
    env_field_status,
    load_splunk_api_credentials,
    load_streamsets_api_credentials,
    missing_env_fields,
    pas_credentials_from_env,
    save_env_values,
)
from auto_patchinator.logging_setup import setup_run_logging
from auto_patchinator.runner.operator import Event, Message
from auto_patchinator.state import store
from auto_patchinator.ui.web.web_operator import EventLog, WebOperator

_log = logging.getLogger(__name__)

DEFAULT_PORT = 8765
MAX_PARALLEL_HOSTS = 25
MAX_PLAN_UPLOAD_BYTES = 25 * 1024 * 1024
_PLAN_NAME = re.compile(r"\w[\w .()+-]{0,150}\.xlsx", re.ASCII | re.IGNORECASE)
_STATIC = {
    "app.js": "text/javascript; charset=utf-8",
    "theme.js": "text/javascript; charset=utf-8",
    "app.css": "text/css; charset=utf-8",
}
_SECURITY_HEADERS = (
    ("content-security-policy",
     "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
     "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
    ("x-content-type-options", "nosniff"),
    ("x-frame-options", "DENY"),
    ("referrer-policy", "no-referrer"),
    ("cache-control", "no-store"),
)
_PAS_MISSING = "The PAS login (AP_USERNAME / AP_PASSWORD) is not set: fill it in under Settings."


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass(frozen=True)
class GuiConfig:
    token: str
    allowed_hosts: frozenset[str]
    inventory_path: str | None = None
    state_dir: str = "state"
    reports_dir: str = "reports"
    logs_dir: str = "logs"
    env_path: str = ".env"
    cookie_name: str = "ap_token"

    @property
    def allowed_origins(self) -> frozenset[str]:
        return frozenset(f"http://{host}" for host in self.allowed_hosts)


@dataclass
class Activity:
    id: int
    kind: str  # run | health-check | connectivity
    params: dict
    first_event_id: int
    started_at: str
    status: str = "running"  # running | done | error
    result: dict = field(default_factory=dict)
    error: str | None = None
    finished_at: str | None = None
    stopping: bool = False
    operator: WebOperator | None = None
    session: RunSession | None = None
    stop_event: threading.Event | None = None  # a health or connectivity check: set by Stop
    thread: threading.Thread | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "params": self.params, "status": self.status,
            "first_event_id": self.first_event_id, "started_at": self.started_at,
            "finished_at": self.finished_at, "result": self.result, "error": self.error,
            "stopping": self.stopping,
        }


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------

class PlanRequest(BaseModel):
    plan: str
    team_filter: list[str] | None = None


class RunRequest(PlanRequest):
    dry_run: bool = True
    max_parallel_hosts: int = Field(3, ge=1, le=MAX_PARALLEL_HOSTS)
    dry_run_seconds: float = Field(DEFAULT_DRY_RUN_SECONDS, ge=0, le=MAX_DRY_RUN_SECONDS)
    confirm: str | None = None


class AnswerRequest(BaseModel):
    answer: str


class HealthCheckRequest(BaseModel):
    group: str = "full"
    max_parallel_hosts: int = Field(3, ge=1, le=MAX_PARALLEL_HOSTS)


class ConnectivityRequest(BaseModel):
    identity: str = "splunk"
    hosts: list[str] | None = None
    max_parallel_hosts: int = Field(1, ge=1, le=MAX_PARALLEL_HOSTS)


class SettingsRequest(BaseModel):
    values: dict[str, str]


# ---------------------------------------------------------------------------
# Access control (pure ASGI, so the event stream is never buffered)
# ---------------------------------------------------------------------------

class _Guard:
    def __init__(self, app, config: GuiConfig) -> None:
        self.app = app
        self.config = config

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        problem = self._problem(request)
        if problem:
            await PlainTextResponse(problem, status_code=403)(scope, receive, send)
            return
        set_cookie = request.url.path == "/" and _same(request.query_params.get("t"), self.config.token)

        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in _SECURITY_HEADERS:
                    headers.append(name, value)
                if set_cookie:
                    headers.append(
                        "set-cookie", f"{self.config.cookie_name}={self.config.token}; HttpOnly; SameSite=Strict; Path=/"
                    )
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _problem(self, request: Request) -> str | None:
        if request.headers.get("host", "").lower() not in self.config.allowed_hosts:
            return "Unexpected Host header: open the URL printed in the terminal."
        if request.method in ("GET", "HEAD"):
            supplied = (request.headers.get("x-ap-token") or request.query_params.get("t")
                        or request.cookies.get(self.config.cookie_name))
        else:
            origin = request.headers.get("origin")
            if origin is not None and origin.lower() not in self.config.allowed_origins:
                return "Cross-origin request refused."
            supplied = request.headers.get("x-ap-token")
        if not _same(supplied, self.config.token):
            return "Missing or wrong access token: open the URL printed in the terminal (it carries the token)."
        return None


def _same(supplied: str | None, token: str) -> bool:
    return bool(supplied) and secrets.compare_digest(supplied.encode(), token.encode())


# ---------------------------------------------------------------------------
# State shared by the routes
# ---------------------------------------------------------------------------

class _Gui:
    def __init__(self, config: GuiConfig) -> None:
        self.config = config
        self.log = EventLog()
        self.activity: Activity | None = None
        self.server = None  # the uvicorn.Server, when served for real (see serve())
        self._lock = threading.Lock()
        self._ids = itertools.count(1)

    def inventory(self) -> Inventory:
        return load_inventory(resolve_inventory_path(self.config.inventory_path))

    def busy(self) -> bool:
        return self.activity is not None and self.activity.status == "running"

    @property
    def closing(self) -> bool:
        """Ctrl+C was pressed: open event streams end so that uvicorn can stop."""
        return self.server is not None and bool(getattr(self.server, "should_exit", False))

    def refuse_if_busy(self) -> None:
        if self.busy():
            raise HTTPException(409, f"A {self.activity.kind} is already running - wait for it to finish.")

    def emit(self, event: Event) -> None:
        self.log.append({**event.to_dict(), "ts": _now()})

    def start(
        self,
        kind: str,
        params: dict,
        work: Callable[[], dict],
        *,
        operator: WebOperator | None = None,
        session: RunSession | None = None,
        stop_event: threading.Event | None = None,
        intro: tuple[dict, ...] = (),
    ) -> Activity:
        with self._lock:
            self.refuse_if_busy()
            first = self.log.clear()
            activity = Activity(next(self._ids), kind, params, first, _now(), operator=operator, session=session,
                                stop_event=stop_event)
            self.activity = activity
            self.log.append({"type": "activity", "state": "started", "kind": kind, "activity": activity.id,
                             "params": params, "ts": activity.started_at})
            for payload in intro:
                self.log.append({**payload, "ts": activity.started_at})
            activity.thread = threading.Thread(target=self._work, args=(activity, work), name=f"gui-{kind}", daemon=True)
            activity.thread.start()
        return activity

    def _work(self, activity: Activity, work: Callable[[], dict]) -> None:
        try:
            activity.result = work() or {}
            activity.status = "done"
            payload = {"state": "finished", "result": activity.result}
        except UserFacingError as exc:
            activity.status, activity.error = "error", str(exc)
            payload = {"state": "error", "error": activity.error}
        except Exception as exc:  # noqa: BLE001 - reported to the page, logged in full
            _log.exception("%s failed", activity.kind)
            activity.status, activity.error = "error", f"{type(exc).__name__}: {exc}"
            payload = {"state": "error", "error": activity.error}
        activity.finished_at = _now()
        self.log.append({"type": "activity", "kind": activity.kind, "activity": activity.id, **payload,
                         "ts": activity.finished_at})

    def shutdown(self) -> None:
        """Server stopping: a running wave stops after the actions in flight (its open
        questions answered safely, the progress saved for a resume); wait for it."""
        activity = self.activity
        if activity is None or activity.status != "running" or activity.thread is None:
            return
        print("Waiting for the running activity to finish (actions in flight complete first; "
              "Ctrl+C again to force)...", flush=True)
        if activity.operator is not None:
            activity.operator.close()
        if activity.session is not None:
            activity.session.request_stop()
        if activity.stop_event is not None:
            activity.stop_event.set()
        while activity.thread.is_alive():
            activity.thread.join(0.5)
            if self.server is not None and getattr(self.server, "force_exit", False):
                print("Forced exit: the activity was interrupted.", flush=True)
                return

    def plan_path(self, plan: str) -> Path:
        """Only a plan the page was offered (GET /api/plans): never an arbitrary path."""
        for path in discover_plans():
            if plan in (str(path), path.name):
                return path
        raise HTTPException(404, f"Plan not found: {plan}")

    def credential_status(self) -> dict:
        return {
            "pas": pas_credentials_from_env() is not None,
            "splunk_api": load_splunk_api_credentials() is not None,
            "streamsets_api": load_streamsets_api_credentials() is not None,
            "missing": missing_env_fields(),
        }

    def need_pas(self) -> Credentials:
        credentials = pas_credentials_from_env()
        if credentials is None:
            raise HTTPException(400, _PAS_MISSING)
        return credentials


def _static(name: str) -> bytes:
    return resources.files("auto_patchinator.ui.web").joinpath("static", name).read_bytes()


# ---------------------------------------------------------------------------
# The app
# ---------------------------------------------------------------------------

def create_app(config: GuiConfig) -> FastAPI:
    gui = _Gui(config)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        await asyncio.to_thread(gui.shutdown)

    app = FastAPI(title="auto-patchinator", version=__version__, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.gui = gui
    app.add_middleware(_Guard, config=config)

    @app.exception_handler(UserFacingError)
    async def _user_facing(_request: Request, exc: UserFacingError):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    # -- page ----------------------------------------------------------------

    @app.get("/", response_class=HTMLResponse)
    def index():
        html = _static("index.html").decode("utf-8")
        # The page reads the token from here for its X-AP-Token header. Only a request
        # that already carries the token gets this page (see _Guard).
        return HTMLResponse(html.replace("{{TOKEN}}", config.token).replace("{{VERSION}}", __version__))

    @app.get("/static/{name}")
    def static(name: str):
        if name not in _STATIC:
            raise HTTPException(404)
        return Response(_static(name), media_type=_STATIC[name])

    # -- overview --------------------------------------------------------------

    @app.get("/api/status")
    def status():
        inventory = gui.inventory()
        gateway_host, gateway_port = inventory.pas_gateway_address()
        return {
            "version": __version__,
            "inventory": {
                "path": resolve_inventory_path(config.inventory_path),
                "hosts": len(inventory.hosts),
                "gateway": f"{gateway_host}:{gateway_port}" if gateway_host else None,
            },
            "credentials": gui.credential_status(),
            "choices": {
                "team_filter": DEFAULT_TEAM_FILTERS,
                "healthcheck_groups": list(HEALTHCHECK_CHOICES),
                "identities": list(IDENTITY_CHOICES),
                "max_parallel_hosts": MAX_PARALLEL_HOSTS,
            },
            "activity": gui.activity.to_dict() if gui.activity else None,
            "last_event_id": gui.log.last_id,
        }

    @app.get("/api/hosts")
    def hosts():
        return [
            {"hostname": h.hostname, "role": h.role.value, "site": h.site}
            for h in gui.inventory().hosts.values()
        ]

    # -- settings --------------------------------------------------------------

    @app.get("/api/settings")
    def get_settings():
        env_path = Path(config.env_path)
        return {"fields": env_field_status(), "env_file": str(env_path.resolve()), "exists": env_path.exists()}

    @app.put("/api/settings")
    def put_settings(body: SettingsRequest):
        # Blank means "keep what is there": a secret is never sent back to the page, so
        # its input starts empty.
        values = {name: value.strip() for name, value in body.values.items() if value.strip()}
        try:
            save_env_values(values, config.env_path)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {**get_settings(), "saved": sorted(values)}

    # -- plans -----------------------------------------------------------------

    @app.get("/api/plans")
    def plans():
        rows = []
        for path in discover_plans():
            stat = path.stat()
            rows.append({
                "path": str(path), "name": path.name, "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
            })
        return rows

    @app.put("/api/plans/{name}")
    async def upload_plan(name: str, request: Request, overwrite: bool = False):
        if not _PLAN_NAME.fullmatch(name):
            raise HTTPException(400, "Plan file name: letters, digits, spaces and . _ - ( ) + only, ending in .xlsx.")
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > MAX_PLAN_UPLOAD_BYTES:
            raise HTTPException(413, "Plan file too large.")
        body = await request.body()
        if len(body) > MAX_PLAN_UPLOAD_BYTES:
            raise HTTPException(413, "Plan file too large.")
        if not body.startswith(b"PK\x03\x04"):
            raise HTTPException(400, "Not an .xlsx workbook.")
        target = Path(PLANS_DIR) / name
        if target.exists() and not overwrite:
            raise HTTPException(409, f"{name} already exists in {PLANS_DIR}/.")
        target.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target.write_bytes, body)
        return {"path": str(target), "name": name}

    # -- run ---------------------------------------------------------------------

    @app.post("/api/run/prepare")
    def prepare(body: PlanRequest):
        path = gui.plan_path(body.plan)
        inventory = gui.inventory()
        prep = prepare_wave(str(path), inventory, body.team_filter)
        splunk_api, streamsets_api = load_splunk_api_credentials(), load_streamsets_api_credentials()

        def resumable(dry_run: bool):
            """The stopped run a start in this mode would offer to resume, if any."""
            found = store.find_incomplete_run(run_state_dir(config.state_dir, dry_run))
            if found is None:
                return None
            try:
                existing = store.load(found)
            except (OSError, ValueError, KeyError, TypeError):
                _log.warning("unreadable state file %s", found, exc_info=True)
                return None
            matches = (store.state_matches_plan(existing, prep.run_plan)
                       and existing.dry_run in (None, dry_run))
            return {"run_id": existing.run_id, "updated_at": existing.updated_at, "matches": matches}

        gateway_host, gateway_port = inventory.pas_gateway_address()
        return {
            "plan": str(path),
            "name": path.name,
            "team_filter": prep.team_filter,
            "warnings": prep.warnings,
            "steps": describe_plan(prep.run_plan, inventory, splunk_api, streamsets_api),
            "credentials": gui.credential_status(),
            "resumable": resumable(False),       # what a LIVE start would find
            "resumable_dry": resumable(True),    # what a dry run would find (kept apart, state/dry-run)
            "gateway": f"{gateway_host}:{gateway_port}" if gateway_host else None,
        }

    @app.post("/api/run/start")
    def run_start(body: RunRequest):
        if not body.dry_run and body.confirm != "LIVE":
            raise HTTPException(400, "A LIVE run changes production nodes: type LIVE to confirm it.")
        credentials = None if body.dry_run else gui.need_pas()
        gui.refuse_if_busy()
        path = gui.plan_path(body.plan)
        inventory = gui.inventory()
        prep = prepare_wave(str(path), inventory, body.team_filter)
        splunk_api, streamsets_api = load_splunk_api_credentials(), load_streamsets_api_credentials()
        operator = WebOperator(gui.log)
        options = RunOptions(
            dry_run=body.dry_run, max_parallel_hosts=body.max_parallel_hosts,
            dry_run_seconds=body.dry_run_seconds if body.dry_run else 0,
            state_dir=config.state_dir, reports_dir=config.reports_dir, logs_dir=config.logs_dir,
        )
        session = RunSession(prep, options, operator, credentials, splunk_api, streamsets_api)
        params = {"plan": path.name, "dry_run": body.dry_run, "max_parallel_hosts": body.max_parallel_hosts,
                  "dry_run_seconds": body.dry_run_seconds if body.dry_run else 0,
                  "team_filter": prep.team_filter}
        run_plan = {"type": "run_plan", **params, "warnings": prep.warnings,
                    "steps": describe_plan(prep.run_plan, inventory, splunk_api, streamsets_api)}

        def work() -> dict:
            result = session.run()
            return {"outcome": result.outcome, "run_id": result.run_id, "report_path": result.report_path}

        activity = gui.start("run", params, work, operator=operator, session=session, intro=(run_plan,))
        return {"activity": activity.to_dict()}

    @app.post("/api/run/stop")
    def run_stop():
        activity = gui.activity
        if activity is None or activity.kind != "run" or activity.status != "running":
            raise HTTPException(409, "No run is in progress.")
        if not activity.stopping:
            activity.stopping = True
            gui.emit(Message("Stop requested: no new action starts; the ones in flight finish first.", "warning"))
        activity.session.request_stop()
        activity.operator.stop()
        return {"activity": activity.to_dict()}

    @app.post("/api/check/stop")
    def check_stop():
        """A health or connectivity check: no new host or check starts, the ones in
        flight finish (an SSH command is never cut off), the rest are reported as not
        checked."""
        activity = gui.activity
        if activity is None or activity.stop_event is None or activity.status != "running":
            raise HTTPException(409, "No health or connectivity check is in progress.")
        if not activity.stopping:
            activity.stopping = True
            gui.emit(Message("Stop requested: no new host is checked; the checks in flight finish first.", "warning"))
        activity.stop_event.set()
        return {"activity": activity.to_dict()}

    @app.post("/api/questions/{question_id}")
    def answer(question_id: int, body: AnswerRequest):
        activity = gui.activity
        if activity is None or activity.operator is None:
            raise HTTPException(404, "No question is open.")
        try:
            activity.operator.answer(question_id, body.answer)
        except KeyError:
            raise HTTPException(404, "This question is no longer open.") from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True}

    # -- the read-only checks ---------------------------------------------------

    @app.post("/api/health-check")
    def health_check(body: HealthCheckRequest):
        if body.group not in HEALTHCHECK_CHOICES:
            raise HTTPException(400, f"group must be one of {', '.join(HEALTHCHECK_CHOICES)}")
        credentials = gui.need_pas()
        gui.refuse_if_busy()
        inventory = gui.inventory()
        splunk_api = load_splunk_api_credentials()
        stop = threading.Event()

        def work() -> dict:
            log_path = setup_run_logging(config.logs_dir, f"health-check-{datetime.now():%Y%m%dT%H%M%S}")
            gui.emit(Message(f"Logging to {log_path}"))
            results, report = run_health_check(
                inventory, credentials, splunk_api, gui.emit, group=body.group,
                reports_dir=config.reports_dir, max_parallel_hosts=body.max_parallel_hosts, stop=stop,
            )
            return {
                "stopped": stop.is_set(),
                "report_path": str(report),
                "ok": sum(1 for r in results if r.passed is True),
                "fail": sum(1 for r in results if r.passed is False),
                "skip": sum(1 for r in results if r.passed is None),
            }

        params = {"group": body.group, "max_parallel_hosts": body.max_parallel_hosts}
        return {"activity": gui.start("health-check", params, work, stop_event=stop).to_dict()}

    @app.post("/api/connectivity")
    def connectivity(body: ConnectivityRequest):
        if body.identity not in IDENTITY_CHOICES:
            raise HTTPException(400, f"identity must be one of {', '.join(IDENTITY_CHOICES)}")
        credentials = gui.need_pas()
        gui.refuse_if_busy()
        inventory = gui.inventory()
        stop = threading.Event()

        def work() -> dict:
            log_path = setup_run_logging(config.logs_dir, f"check-connectivity-{datetime.now():%Y%m%dT%H%M%S}")
            gui.emit(Message(f"Logging to {log_path}"))
            results = run_connectivity_check(
                inventory, credentials, gui.emit, identity=body.identity,
                hosts=body.hosts or None, max_parallel_hosts=body.max_parallel_hosts, stop=stop,
            )
            return {
                "stopped": stop.is_set(),
                "ok": sum(1 for r in results if r.status == "OK"),
                "fail": sum(1 for r in results if r.status == "FAIL"),
                "skip": sum(1 for r in results if r.status == "SKIP"),
            }

        params = {"identity": body.identity, "hosts": body.hosts or None, "max_parallel_hosts": body.max_parallel_hosts}
        return {"activity": gui.start("connectivity", params, work, stop_event=stop).to_dict()}

    # -- following an activity ---------------------------------------------------

    @app.get("/api/state")
    def state():
        activity = gui.activity
        questions = activity.operator.pending() if activity is not None and activity.operator is not None else []
        return {"activity": activity.to_dict() if activity else None, "questions": questions,
                "last_event_id": gui.log.last_id}

    @app.get("/api/activity/report")
    def activity_report():
        """The report the current activity wrote (this run's or this health check's) -
        not a browser of past reports."""
        activity = gui.activity
        report = activity.result.get("report_path") if activity is not None else None
        if not report or not Path(report).is_file():
            raise HTTPException(404, "No report for the current activity.")
        return PlainTextResponse(Path(report).read_text(encoding="utf-8"), media_type="text/markdown; charset=utf-8")

    @app.get("/api/log")
    def event_log(after: int = 0):
        """The event stream as plain JSON (a question's own "id" is its question number;
        the event's number is "event_id")."""
        return {"events": [{**e, "event_id": i} for i, e in gui.log.since(after)], "last_id": gui.log.last_id}

    @app.get("/api/events")
    async def events(request: Request, after: int | None = None, follow: bool = True):
        last_seen = request.headers.get("last-event-id", "")
        if last_seen.isdigit():
            after = int(last_seen)  # a reconnect: carry on from the last event received
        elif after is None:
            after = gui.activity.first_event_id - 1 if gui.activity else gui.log.last_id

        async def stream():
            nonlocal after
            yield "retry: 2000\n\n"
            idle = 0.0
            while True:
                batch = gui.log.since(after)
                for event_id, payload in batch:
                    yield f"id: {event_id}\ndata: {json.dumps(payload, default=str)}\n\n"
                    after = event_id
                if not follow or gui.closing:
                    return
                if batch:
                    idle = 0.0
                    continue
                if await request.is_disconnected():
                    return
                await asyncio.sleep(0.25)
                idle += 0.25
                if idle >= 15:
                    yield ": keep-alive\n\n"
                    idle = 0.0

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"x-accel-buffering": "no"})

    return app


# ---------------------------------------------------------------------------
# Serving
# ---------------------------------------------------------------------------

def _bind(port: int) -> socket.socket:
    """A socket on 127.0.0.1:port; the default port falls back to a free one when taken."""
    for candidate in ((port, 0) if port == DEFAULT_PORT else (port,)):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # A quick restart must not wait for the last session's TIME_WAIT connections. On
        # Windows SO_REUSEADDR would let another program take over the port, so there the
        # exclusive-use option is the safe one (and TIME_WAIT does not block a bind).
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("127.0.0.1", candidate))
            # Listening before the link is printed: a request that arrives while uvicorn is
            # still starting waits in the backlog instead of being refused.
            sock.listen(128)
            return sock
        except OSError:
            sock.close()
    raise UserFacingError(f"Port {port} is already in use: pick another one with --port.")


def serve(
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
    inventory_path: str | None = None,
    state_dir: str = "state",
    reports_dir: str = "reports",
    logs_dir: str = "logs",
) -> None:
    import uvicorn

    resolve_inventory_path(inventory_path)  # fail here, not on the first page load
    sock = _bind(port)
    port = sock.getsockname()[1]
    token = secrets.token_urlsafe(24)
    config = GuiConfig(
        token=token,
        allowed_hosts=frozenset({f"127.0.0.1:{port}", f"localhost:{port}"}),
        inventory_path=inventory_path, state_dir=state_dir, reports_dir=reports_dir, logs_dir=logs_dir,
        cookie_name=f"ap_token_{port}",
    )
    app = create_app(config)
    server = uvicorn.Server(uvicorn.Config(
        app, log_level="warning", access_log=False, timeout_graceful_shutdown=2,
    ))
    app.state.gui.server = server
    url = f"http://127.0.0.1:{port}/?t={token}"
    print(f"auto-patchinator {__version__} GUI: {url}")
    print("Served on 127.0.0.1 only; the link carries this session's access token. Keep this window open - "
          "Ctrl+C stops the GUI (a running wave first finishes the actions in flight).", flush=True)
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    try:
        server.run(sockets=[sock])
    except KeyboardInterrupt:
        pass  # uvicorn re-raises Ctrl+C after its own orderly shutdown (see _Gui.shutdown)
    print("GUI stopped.", flush=True)
