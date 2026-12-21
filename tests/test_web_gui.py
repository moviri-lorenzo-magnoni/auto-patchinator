"""The browser GUI's server (ui/web/server.py), driven through FastAPI's TestClient.

Every run here is a dry run (no SSH). The checks against the nodes (health check,
connectivity) are only exercised up to their refusals - they would need the PAS gateway.
The tests run in a scratch directory holding a copy of the real inventory and the CI
fixture plan, and never read the project's .env.
"""
from __future__ import annotations

import json
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from auto_patchinator.executor import credentials
from auto_patchinator.ui.web.server import GuiConfig, create_app
from scripts.gen_ci_fixture import build as build_ci_plan

REPO = Path(__file__).resolve().parent.parent
TOKEN = "test-token-123"
HOST = "testserver"


@pytest.fixture(autouse=True)
def _scratch_dir(tmp_path, monkeypatch):
    (tmp_path / "inventory").mkdir()
    shutil.copy(REPO / "inventory" / "hosts.yaml", tmp_path / "inventory" / "hosts.yaml")
    shutil.copy(REPO / "inventory" / "streamsets_pipelines.yaml", tmp_path / "inventory" / "streamsets_pipelines.yaml")
    (tmp_path / "plans").mkdir()
    build_ci_plan(str(tmp_path / "plans" / "ci_fixture.xlsx"))
    monkeypatch.chdir(tmp_path)
    # Never the real .env: no loading, and every credential variable starts unset
    # (set first so that monkeypatch puts back whatever was there before).
    monkeypatch.setattr(credentials, "load_env", lambda override=False: None)
    for name in (*credentials.ENV_CREDENTIAL_FIELDS, "SPLUNK_API_TOKEN"):
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)


@pytest.fixture
def client(tmp_path):
    config = GuiConfig(
        token=TOKEN, allowed_hosts=frozenset({HOST}),
        state_dir=str(tmp_path / "state"), reports_dir=str(tmp_path / "reports"),
        logs_dir=str(tmp_path / "logs"), env_path=str(tmp_path / ".env"),
    )
    with TestClient(create_app(config), headers={"X-AP-Token": TOKEN}) as c:
        yield c


def _bare(client: TestClient) -> TestClient:
    """The same app without the token header."""
    return TestClient(client.app)


# ---------------------------------------------------------------------------
# access control
# ---------------------------------------------------------------------------

def test_requests_without_the_right_token_are_refused(client):
    bare = _bare(client)
    assert bare.get("/api/status").status_code == 403
    assert bare.get("/api/status", headers={"X-AP-Token": "wrong"}).status_code == 403
    assert bare.get("/").status_code == 403
    assert client.get("/api/status").status_code == 200


def test_a_foreign_host_header_is_refused(client):
    # DNS rebinding: a page on another name resolving to 127.0.0.1
    assert client.get("/api/status", headers={"Host": "evil.example:8765"}).status_code == 403


def test_the_page_sets_a_cookie_but_changes_need_the_header(client):
    bare = _bare(client)
    page = bare.get(f"/?t={TOKEN}")
    assert page.status_code == 200
    assert f'content="{TOKEN}"' in page.text
    assert "HttpOnly" in page.headers["set-cookie"] and "SameSite=Strict" in page.headers["set-cookie"]
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "no-referrer"
    # the cookie now opens the reads...
    assert bare.get("/api/status").status_code == 200
    assert bare.get("/static/app.js").status_code == 200
    # ...but never a change: another page in the browser would send the cookie too
    assert bare.post("/api/run/stop").status_code == 403
    assert bare.post("/api/run/stop", headers={"X-AP-Token": TOKEN}).status_code == 409  # allowed, no run


def test_a_cross_origin_change_is_refused(client):
    response = client.post("/api/run/stop", headers={"Origin": "http://evil.example"})
    assert response.status_code == 403


def test_only_the_known_static_files_are_served(client):
    assert client.get("/static/app.css").status_code == 200
    theme = client.get("/static/theme.js")
    assert theme.status_code == 200 and theme.headers["content-type"].startswith("text/javascript")
    # theme.js runs blocking in <head>, before the stylesheet, so the page never flashes the wrong theme
    page = client.get("/").text
    assert page.index('src="/static/theme.js"') < page.index('href="/static/app.css"')
    assert client.get("/static/index.html").status_code == 404
    assert client.get("/static/..%2F..%2Fserver.py").status_code == 404


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

def test_settings_save_to_env_and_never_return_secrets(client, tmp_path):
    before = {f["name"]: f for f in client.get("/api/settings").json()["fields"]}
    assert before["AP_USERNAME"]["set"] is False

    response = client.put("/api/settings", json={"values": {
        "AP_USERNAME": "lmm", "AP_PASSWORD": "s3cret!", "SPLUNK_API_USER": "  ",
    }})
    assert response.status_code == 200
    body = response.json()
    assert body["saved"] == ["AP_PASSWORD", "AP_USERNAME"]  # the blank one is kept as it was
    fields = {f["name"]: f for f in body["fields"]}
    assert fields["AP_USERNAME"] == {**fields["AP_USERNAME"], "set": True, "value": "lmm"}
    assert fields["AP_PASSWORD"]["set"] is True and fields["AP_PASSWORD"]["value"] is None
    assert "s3cret!" not in response.text
    assert "s3cret!" not in client.get("/api/settings").text
    assert "AP_PASSWORD=s3cret!" in (tmp_path / ".env").read_text()
    assert client.get("/api/status").json()["credentials"]["pas"] is True


@pytest.mark.parametrize("values", [
    {"AP_PASSWORD": "a\nEVIL=1"},
    {"NOT_A_FIELD": "x"},
])
def test_settings_refuse_line_breaks_and_unknown_fields(client, tmp_path, values):
    assert client.put("/api/settings", json={"values": values}).status_code == 400
    assert not (tmp_path / ".env").exists()


# ---------------------------------------------------------------------------
# plans
# ---------------------------------------------------------------------------

def test_plans_are_listed_and_uploads_are_checked(client, tmp_path):
    names = [p["name"] for p in client.get("/api/plans").json()]
    assert names == ["ci_fixture.xlsx"]

    workbook = (tmp_path / "plans" / "ci_fixture.xlsx").read_bytes()
    assert client.put("/api/plans/notes.txt", content=workbook).status_code == 400
    assert client.put("/api/plans/.hidden.xlsx", content=workbook).status_code == 400
    assert client.put("/api/plans/..%5Cevil.xlsx", content=workbook).status_code == 400
    assert client.put("/api/plans/fake.xlsx", content=b"not a zip").status_code == 400

    assert client.put("/api/plans/Wave 12 (v1).xlsx", content=workbook).status_code == 200
    assert (tmp_path / "plans" / "Wave 12 (v1).xlsx").read_bytes() == workbook
    assert client.put("/api/plans/Wave 12 (v1).xlsx", content=workbook).status_code == 409
    assert client.put("/api/plans/Wave 12 (v1).xlsx?overwrite=true", content=workbook).status_code == 200


def test_prepare_resolves_the_plan_and_refuses_unknown_paths(client):
    response = client.post("/api/run/prepare", json={"plan": "plans/ci_fixture.xlsx"})
    assert response.status_code == 200
    prep = response.json()
    assert [s["step"] for s in prep["steps"]] == [2, 4, 5, 7]
    assert prep["steps"][0]["hosts"] == ["prdmilbbspkfw01"]
    assert prep["steps"][0]["host_categories"] == ["MI FW"]
    assert prep["resumable"] is None and prep["resumable_dry"] is None
    assert prep["credentials"]["pas"] is False

    assert client.post("/api/run/prepare", json={"plan": "/etc/passwd"}).status_code == 404
    assert client.post("/api/run/prepare", json={"plan": "inventory/hosts.yaml"}).status_code == 404


# ---------------------------------------------------------------------------
# runs
# ---------------------------------------------------------------------------

def _wait_for(client, predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = client.get("/api/state").json()
        if predicate(state):
            return state
        time.sleep(0.02)
    raise AssertionError(f"timed out; last state: {state}")


def _start_dry_run(client, **extra):
    # 0 s per action: the page's default (10) would make every test wait
    response = client.post("/api/run/start", json={"plan": "ci_fixture.xlsx", "dry_run": True, "dry_run_seconds": 0, **extra})
    assert response.status_code == 200, response.text
    return response.json()["activity"]


def _events(client, after=0):
    return client.get("/api/log", params={"after": after}).json()["events"]


def test_a_live_run_needs_the_typed_confirmation_and_the_pas_login(client, monkeypatch):
    plan = {"plan": "ci_fixture.xlsx", "dry_run": False}
    response = client.post("/api/run/start", json=plan)
    assert response.status_code == 400 and "type LIVE" in response.json()["detail"]
    response = client.post("/api/run/start", json={**plan, "confirm": "live"})
    assert response.status_code == 400 and "type LIVE" in response.json()["detail"]
    response = client.post("/api/run/start", json={**plan, "confirm": "LIVE"})
    assert response.status_code == 400 and "PAS login" in response.json()["detail"]
    assert client.get("/api/state").json()["activity"] is None


def test_a_dry_run_runs_to_the_end_answering_its_questions_through_the_api(client):
    activity = _start_dry_run(client)
    assert activity["kind"] == "run" and activity["params"]["dry_run"] is True

    answered = []
    while True:
        state = _wait_for(client, lambda s: s["questions"] or s["activity"]["status"] != "running")
        if state["activity"]["status"] != "running":
            break
        question = state["questions"][0]
        assert question["kind"] == "manual"
        assert client.post(f"/api/questions/{question['id']}", json={"answer": "bogus"}).status_code == 400
        assert client.post(f"/api/questions/{question['id']}", json={"answer": "done"}).status_code == 200
        assert client.post(f"/api/questions/{question['id']}", json={"answer": "done"}).status_code == 404
        answered.append(question["action"])

    assert state["activity"]["status"] == "done", state["activity"]
    result = state["activity"]["result"]
    assert result["outcome"] == "complete"
    assert answered and set(answered) <= {"confirm_external_dependencies", "send_mail"}

    events = _events(client)
    types = [e["type"] for e in events]
    assert types[0] == "activity" and types[1] == "run_plan"
    assert "run_started" in types and types[-2:] == ["run_finished", "activity"]
    # every command a dry run "sends" reaches the page: started, then done with its output
    commands = [e for e in events if e["type"] == "command"]
    done = [c for c in commands if c["state"] == "done"]
    assert done and len(commands) == 2 * len(done)
    assert all(c["exit_code"] == 0 and c["output"].startswith("[dry-run]") and c["attempt"] == 1 for c in done)
    assert all(c["started_at"] and c["finished_at"] for c in done)
    finished = [e for e in events if e["type"] == "action_finished"]
    assert finished and all(e["status"] == "success" for e in finished)
    assert all(e["dry_run"] for e in finished if e["via"] == "executed")

    report = client.get("/api/activity/report")
    assert report.status_code == 200 and report.text.startswith("# Run report: ci_fixture-")


def test_only_one_activity_at_a_time(client, monkeypatch):
    _start_dry_run(client)
    _wait_for(client, lambda s: s["questions"])  # parked on its first manual step
    assert client.post("/api/run/start", json={"plan": "ci_fixture.xlsx", "dry_run": True}).status_code == 409
    monkeypatch.setenv("AP_USERNAME", "lmm")
    monkeypatch.setenv("AP_PASSWORD", "pw")
    assert client.post("/api/health-check", json={"group": "forwarders"}).status_code == 409
    assert client.post("/api/connectivity", json={}).status_code == 409


def test_the_checks_need_the_pas_login_and_valid_choices(client, monkeypatch):
    assert client.post("/api/health-check", json={"group": "forwarders"}).status_code == 400
    assert client.post("/api/connectivity", json={"identity": "splunk"}).status_code == 400
    monkeypatch.setenv("AP_USERNAME", "lmm")
    monkeypatch.setenv("AP_PASSWORD", "pw")
    assert client.post("/api/health-check", json={"group": "everything"}).status_code == 400
    assert client.post("/api/connectivity", json={"identity": "admin"}).status_code == 400


def test_a_check_can_be_stopped_and_says_so(client, monkeypatch):
    """The Stop of the health and connectivity tabs: the check is told to start nothing
    new (it finishes what is in flight) and its result says it was stopped. The check
    itself is faked here: the real one needs the PAS gateway."""
    from auto_patchinator.ui.web import server

    seen = {}

    def fake_check(inventory, credentials, emit, *, stop, **kwargs):
        seen["stop"] = stop
        assert stop.wait(5), "the check was never told to stop"
        return []

    monkeypatch.setattr(server, "run_connectivity_check", fake_check)
    monkeypatch.setenv("AP_USERNAME", "lmm")
    monkeypatch.setenv("AP_PASSWORD", "pw")
    assert client.post("/api/check/stop").status_code == 409  # nothing running
    assert client.post("/api/connectivity", json={"identity": "splunk"}).status_code == 200
    response = client.post("/api/check/stop")
    assert response.status_code == 200 and response.json()["activity"]["stopping"] is True
    state = _wait_for(client, lambda s: s["activity"]["status"] != "running")
    assert state["activity"]["status"] == "done"
    assert state["activity"]["result"] == {"stopped": True, "ok": 0, "fail": 0, "skip": 0}
    texts = [e.get("text", "") for e in _events(client)]
    assert sum("Stop requested" in t for t in texts) == 1


def test_the_check_stop_does_not_stop_a_run(client):
    _start_dry_run(client)
    _wait_for(client, lambda s: s["questions"])
    assert client.post("/api/check/stop").status_code == 409
    assert client.get("/api/state").json()["activity"]["status"] == "running"


def test_stop_answers_the_open_question_and_keeps_the_progress(client, tmp_path):
    _start_dry_run(client)
    _wait_for(client, lambda s: s["questions"])
    assert client.post("/api/run/stop").json()["activity"]["stopping"] is True

    # the manual step got "quit" by itself; the operator is still asked about the progress
    state = _wait_for(client, lambda s: s["questions"] and s["questions"][0]["kind"] == "save_on_quit")
    events = _events(client)
    assert any(e["type"] == "question_answered" and e["auto"] and e["answer"] == "quit" for e in events)
    client.post(f"/api/questions/{state['questions'][0]['id']}", json={"answer": "save"})

    state = _wait_for(client, lambda s: s["activity"]["status"] != "running")
    assert state["activity"]["result"]["outcome"] == "stopped"
    assert list((tmp_path / "state" / "dry-run").glob("*.json")), "the progress should be kept for a resume"
    assert not list((tmp_path / "state").glob("*.json")), "a dry run keeps its progress apart from the LIVE runs'"

    # starting the same plan again offers the resume, and a resumed run says what is already done
    prep = client.post("/api/run/prepare", json={"plan": "ci_fixture.xlsx"}).json()
    assert prep["resumable_dry"]["matches"] is True
    assert prep["resumable"] is None, "a LIVE start must never be offered a dry run's progress"
    _start_dry_run(client)
    state = _wait_for(client, lambda s: s["questions"] and s["questions"][0]["kind"] == "resume")
    client.post(f"/api/questions/{state['questions'][0]['id']}", json={"answer": "resume"})
    started = None
    deadline = time.monotonic() + 5
    while started is None and time.monotonic() < deadline:
        started = next((e for e in _events(client) if e["type"] == "run_started"), None)
    assert started["resumed"] is True


def test_the_event_stream_replays_from_the_last_event_id(client):
    _start_dry_run(client)
    _wait_for(client, lambda s: s["questions"])
    everything = _events(client)
    assert len(everything) > 3
    middle = everything[2]["event_id"]

    with client.stream("GET", "/api/events", params={"follow": "false"}, headers={"Last-Event-ID": str(middle)}) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        text = "".join(r.iter_text())
    ids = [int(line[4:]) for line in text.splitlines() if line.startswith("id: ")]
    payloads = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
    assert ids and ids[0] == middle + 1
    assert ids == [e["event_id"] for e in everything if e["event_id"] > middle]
    assert payloads[0]["type"] == everything[3]["type"]

    # no Last-Event-ID: the current activity from its first event
    with client.stream("GET", "/api/events", params={"follow": "false"}) as r:
        text = "".join(r.iter_text())
    first = next(int(line[4:]) for line in text.splitlines() if line.startswith("id: "))
    assert first == everything[0]["event_id"]


def test_closing_the_server_stops_a_waiting_run_and_saves_it(tmp_path):
    config = GuiConfig(
        token=TOKEN, allowed_hosts=frozenset({HOST}),
        state_dir=str(tmp_path / "state"), reports_dir=str(tmp_path / "reports"),
        logs_dir=str(tmp_path / "logs"), env_path=str(tmp_path / ".env"),
    )
    app = create_app(config)
    with TestClient(app, headers={"X-AP-Token": TOKEN}) as c:
        _start_dry_run(c)
        _wait_for(c, lambda s: s["questions"])
    # leaving the block ran the shutdown: it answered the questions and waited for the run
    activity = app.state.gui.activity
    assert activity.status == "done" and activity.result["outcome"] == "stopped"
    assert list((tmp_path / "state" / "dry-run").glob("*.json"))
