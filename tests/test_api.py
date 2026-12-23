import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError

import pytest
from fastapi.testclient import TestClient

from odoo_sheller import journal
from odoo_sheller.agent_commit import AgentCommitStore
from odoo_sheller.api import PSQL_STATUS, create_app
from odoo_sheller.psql import PsqlError, PsqlTargetGone, PsqlTimedOut, PsqlUnavailable
from odoo_sheller.registry import Registry
from odoo_sheller.session import (
    CommitNotAllowed,
    RunParamsUnsupported,
    SessionBusy,
    SessionDead,
    SessionNotReady,
    SessionState,
)
from odoo_sheller.targets import TargetStore
from odoo_sheller.transport import DOCKER, ODOOSH, Target
from odoo_sheller.transport import SSH as SSH_KIND

OWNER_KEY = "write-key-s1"
ADMIN_KEY = "admin-key"
LOCAL = "http://127.0.0.1:8765"
# The test client names `testserver` for a socket whatever base_url says.
WS = "ws://127.0.0.1:8765"


class FakeSession:
    def __init__(self):
        self.id = "s1"
        self.state = SessionState.READY
        self.pending_commands = 0
        self.hello = {"odoo": "19.0", "python": "3.12.3", "pid": 4242}
        self.calls = []
        self.raises = None
        self.write_key = OWNER_KEY
        self.former_keys = set()
        self.owner = {"kind": "human", "label": "browser"}
        self.allow_commit = True
        self.key_kinds = {OWNER_KEY: "human"}

    def describe(self):

        return {
            "id": self.id,
            "state": self.state.value,
            "container": "c",
            "database": "db",
            "odoo": "19.0",
            "python": "3.12.3",
            "pending_commands": self.pending_commands,
            "owner": dict(self.owner),
            "allow_commit": self.allow_commit,
            "activity": None,
        }

    def held_by(self, key):

        return bool(key) and (key == self.write_key or key in self.former_keys)

    def held_by_human(self, key):

        return self.held_by(key) and self.key_kinds.get(key) == "human"

    def key_status(self, key):
        if key and key == self.write_key:

            return "owner"

        return "former_owner" if key in self.former_keys else "invalid"

    def transfer_owner(self, owner, given=True):
        self.calls.append(("transfer_owner", owner))
        self.given = given
        self.former_keys.add(self.write_key)
        self.owner = dict(owner)
        self.write_key = "rotated-key" if len(self.former_keys) == 1 else f"rotated-key-{len(self.former_keys)}"
        self.key_kinds[self.write_key] = self.owner.get("kind")
        self.allow_commit = self.owner.get("kind") == "human"

        return self.write_key

    def set_allow_commit(self, allowed, confirm=None):
        self.calls.append(("set_allow_commit", allowed))
        self.confirmed = confirm
        self.allow_commit = allowed

    def stderr_tail(self, limit=200):

        return ["WARNING something"]

    async def execute(self, code, timeout=300.0, read_only=False):
        self.calls.append(("execute", code, read_only) if read_only else ("execute", code))
        if self.raises:
            raise self.raises

        return {
            "id": 1,
            "stdout": "out\n",
            "stdout_truncated": False,
            "result": "42",
            "result_truncated": False,
            "error": None,
            "duration": 0.01,
        }

    async def commit(self):
        self.calls.append(("commit",))
        if self.raises:
            raise self.raises

        return {"error": None}

    async def rollback(self):
        self.calls.append(("rollback",))

        return {"error": None}

    async def interrupt(self):
        self.calls.append(("interrupt",))

    async def run_test(self, module, test_class, test_method=None, timeout=300.0, **kwargs):
        self.calls.append(("run_test", module, test_class, test_method, *kwargs.values()))
        if self.raises:
            raise self.raises

        return {
            "stdout": "", "error": None, "duration": 0.01,
            "test": {
                "module": module, "test_class": test_class, "test_method": test_method,
                "tests_run": 1, "failures": 0, "errors": 0, "skipped": 0, "success": True,
            },
            "stderr": [], "discarded_pending": False,
        }

    async def click_module(self, module, login=None, debug=True, timeout=900.0):
        self.calls.append(("click_module", module, login, debug, timeout))
        if self.raises:
            raise self.raises

        return {"error": None, "test": {"success": True}, "clickbot": {"module": module}}

    async def close(self, timeout=10.0):
        self.calls.append(("close", timeout))
        self.state = SessionState.CLOSED

    async def kill(self):
        self.calls.append(("kill",))
        self.state = SessionState.CLOSED


def _on_the_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:

        return False

    return True


class FakeRegistry:
    def __init__(self):
        self.session = FakeSession()
        self.sessions = {"s1": self.session}
        self.subscribers = {}
        self.admin_key = ADMIN_KEY
        self.past_target = None
        # One entry per read of a past session's journal: whether it ran on the
        # event loop, where a read of a file stalls every session's frames.
        self.past_reads = []
        self.watchers = []
        # Whether the container switch is on for whatever an open names.
        self.allows = False

    def watch(self, queue):
        self.watchers.append(queue)

    def unwatch(self, queue):
        if queue in self.watchers:
            self.watchers.remove(queue)

    def target_of_past_session(self, session_id):
        self.past_reads.append(_on_the_loop())

        return self.past_target

    def journal_file_for(self, session_id):

        return None

    async def agent_commit_allows(self, container):
        # A set names the containers that are on; True is every one.

        return container in self.allows if isinstance(self.allows, set) else self.allows

    def set_agent_commit(self, container, on):
        if on:
            self.agent_commit.turn_on(container)
        else:
            self.agent_commit.turn_off(container)

        return ["s1"] if on else []

    async def open(self, **kwargs):
        # Mirrors the real signature loosely on purpose: the point is to record
        # what the endpoint forwarded, not to re-type it here.
        self.open_kwargs = kwargs

        return self.session

    def get(self, session_id):
        if session_id not in self.sessions:
            raise KeyError(session_id)

        return self.sessions[session_id]

    async def close(self, session_id, force=False, timeout=10.0):
        session = self.get(session_id)
        await (session.kill() if force else session.close(timeout))
        del self.sessions[session_id]

    def subscribe(self, session_id, queue):
        if session_id not in self.sessions:
            raise KeyError(session_id)
        self.subscribers.setdefault(session_id, []).append(queue)

    def unsubscribe(self, session_id, queue):
        self.subscribers.get(session_id, []).remove(queue)


@pytest.fixture
def client(tmp_path):
    registry = FakeRegistry()
    registry.targets = TargetStore(tmp_path / "targets.json", is_file=lambda path: True)
    registry.agent_commit = AgentCommitStore(tmp_path / "agent-commit.json")
    app = create_app(registry=registry)
    with TestClient(app, headers={"X-OS-Session-Key": OWNER_KEY}, base_url=LOCAL) as test_client:
        test_client.registry = registry
        yield test_client


def test_health_answers_before_any_session():
    """The desktop app probes liveness; /api/sessions would couple that to the registry."""
    from importlib.metadata import version

    app = create_app(registry=Registry(admin_key=ADMIN_KEY))
    with TestClient(app, base_url=LOCAL) as client:
        response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["version"] == version("odoo-sheller")
    assert "sessions" not in body


def test_health_survives_a_build_without_metadata(monkeypatch):
    """A frozen build ships no dist-info by default; liveness must not 500 on that."""

    def missing(_name):
        raise PackageNotFoundError("odoo-sheller")

    monkeypatch.setattr("odoo_sheller.api.version", missing)
    app = create_app(registry=Registry(admin_key=ADMIN_KEY))
    with TestClient(app, base_url=LOCAL) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["version"] == "unknown"


def test_health_reports_the_version_it_started_as(monkeypatch):
    """An editable install reads its version from metadata on every call, so a
    daemon left running across a bump claimed the new number on code it never
    loaded. It said 1.8.3 while refusing a request 1.8.2 accepts."""
    monkeypatch.setattr("odoo_sheller.api.version", lambda _name: "1.0.0")
    app = create_app(registry=Registry(admin_key=ADMIN_KEY))
    monkeypatch.setattr("odoo_sheller.api.version", lambda _name: "9.9.9")
    with TestClient(app, base_url=LOCAL) as client:
        response = client.get("/health")
    assert response.json()["version"] == "1.0.0"


def test_shutdown_closes_live_sessions(client):
    """The app stops the daemon on quit: a journal must not just stop mid-transcript."""
    session = client.registry.sessions["s1"]
    client.__exit__(None, None, None)
    assert ("close", 1.5) in session.calls
    assert client.registry.sessions == {}


def test_shutdown_closes_the_sessions_side_by_side(client):
    """One after another, a few busy sessions took longer than uvicorn's
    graceful-shutdown budget, and the last ones ended without session_close.
    Each close only waits; none of them needs the one before it done."""
    import asyncio
    import time

    class Slow(FakeSession):
        async def close(self, timeout=10.0):
            await asyncio.sleep(0.4)
            await super().close(timeout)

    for name in ("s1", "s2", "s3", "s4"):
        slow = Slow()
        slow.id = name
        client.registry.sessions[name] = slow
    started = time.monotonic()
    client.__exit__(None, None, None)
    assert time.monotonic() - started < 1.2
    assert client.registry.sessions == {}


def test_exec_returns_the_result(client):
    response = client.post("/api/sessions/s1/exec", json={"code": "1 + 1"})
    assert response.status_code == 200
    assert response.json()["result"] == "42"
    assert client.registry.session.calls == [("execute", "1 + 1")]


def test_exec_on_busy_session_is_409(client):
    client.registry.session.raises = SessionBusy("busy")
    response = client.post("/api/sessions/s1/exec", json={"code": "1 + 1"})
    assert response.status_code == 409
    assert "busy" in response.json()["detail"]


def test_exec_on_starting_session_is_409(client):
    client.registry.session.raises = SessionNotReady("still starting")
    response = client.post("/api/sessions/s1/exec", json={"code": "1 + 1"})
    assert response.status_code == 409


def test_exec_on_dead_session_is_410(client):
    client.registry.session.raises = SessionDead("process ended")
    response = client.post("/api/sessions/s1/exec", json={"code": "1 + 1"})
    assert response.status_code == 410
    detail = response.json()["detail"]
    assert detail["error"] == "session_gone"
    assert "process ended" in detail["reason"]
    assert detail["recovery"]


def test_exec_timeout_is_504(client):
    client.registry.session.raises = TimeoutError("command exceeded 300s, interrupt sent")
    response = client.post("/api/sessions/s1/exec", json={"code": "SLEEP"})
    assert response.status_code == 504


def test_unknown_session_is_404(client):
    assert client.post("/api/sessions/nope/exec", json={"code": "1"}).status_code == 404


def test_run_test_parses_class_only_spec(client):
    response = client.post("/api/sessions/s1/run_test", json={"test": "sale.TestSaleOrder"})
    assert response.status_code == 200
    assert response.json()["test"]["success"] is True
    assert client.registry.session.calls[-1] == ("run_test", "sale", "TestSaleOrder", None)


def test_run_test_parses_class_and_method_spec(client):
    response = client.post(
        "/api/sessions/s1/run_test", json={"test": "sale.TestSaleOrder.test_x"}
    )
    assert response.status_code == 200
    assert client.registry.session.calls[-1] == ("run_test", "sale", "TestSaleOrder", "test_x")


def test_run_test_passes_params_through(client):
    response = client.post(
        "/api/sessions/s1/run_test",
        json={"test": "web.WebSuite.test_unit_desktop", "params": "@web/core,-@web/core/l10n"},
    )
    assert response.status_code == 200
    assert client.registry.session.calls[-1] == (
        "run_test", "web", "WebSuite", "test_unit_desktop", "@web/core,-@web/core/l10n",
    )


@pytest.mark.parametrize(
    "bad", ["", "  ", "@web]x", "[@web", "@web/a] [b", "@web\\x", "@web\nx"],
)
def test_run_test_refuses_params_that_would_break_the_tag(client, bad):
    """A bracket with no partner closes or opens the tag's parameter list, a
    backslash escapes, and a line break has no business in a tag at all."""
    response = client.post(
        "/api/sessions/s1/run_test",
        json={"test": "web.WebSuite.test_unit_desktop", "params": bad},
    )
    assert response.status_code == 422
    assert client.registry.session.calls == []


def test_run_test_takes_params_with_balanced_brackets(client):
    """133 of 19's own Hoot test names have a bracket — `click a menu link
    [2]` — and Odoo's selector reads the tag's parameters to the matching
    bracket, so a balanced pair inside them is part of a name."""
    params = "@web/webclient/click a menu link [2]"
    response = client.post(
        "/api/sessions/s1/run_test",
        json={"test": "web.WebSuite.test_unit_desktop", "params": params},
    )
    assert response.status_code == 200
    assert client.registry.session.calls[-1][-1] == params


def test_run_test_with_params_an_odoo_cannot_take_is_a_422(client):
    client.registry.session.raises = RunParamsUnsupported("Odoo 15.0 has none")
    response = client.post(
        "/api/sessions/s1/run_test", json={"test": "web.WebSuite", "params": "@web"},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["error"] == "params_unsupported"


def test_run_test_rejects_a_malformed_spec(client):
    response = client.post("/api/sessions/s1/run_test", json={"test": "not a valid spec!!"})
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_test_spec"
    assert client.registry.session.calls == []


def test_run_test_rejects_a_spec_with_a_trailing_newline(client):
    # `$` matches before a final newline; the spec must end where the text does.
    response = client.post("/api/sessions/s1/run_test", json={"test": "sale.TestSale\n"})
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_test_spec"
    assert client.registry.session.calls == []


def test_a_spec_with_its_params_in_it_is_told_where_they_go(client):
    """os_run_test and os_history show a run as `spec[params]`; copied back
    whole as the spec, it was refused with no word about `params`."""
    response = client.post(
        "/api/sessions/s1/run_test", json={"test": "web.WebSuite.test_unit_desktop[@web]"},
    )
    assert response.status_code == 400
    assert "params" in response.json()["detail"]["recovery"]


@pytest.mark.parametrize("bad", [0, -1, 100000])
def test_run_test_rejects_a_timeout_that_cannot_work(client, bad):
    """timeout=0 sends the frame and gives up on it at once: the run really
    starts, and the session stays busy for its whole length."""
    response = client.post(
        "/api/sessions/s1/run_test", json={"test": "sale.TestSaleOrder", "timeout": bad}
    )
    assert response.status_code == 422
    assert client.registry.session.calls == [], "nothing may reach the container"


def test_run_test_accepts_a_long_but_sane_timeout(client):
    response = client.post(
        "/api/sessions/s1/run_test", json={"test": "sale.TestSaleOrder", "timeout": 600}
    )
    assert response.status_code == 200
    assert client.registry.session.calls[-1] == ("run_test", "sale", "TestSaleOrder", None)


def test_run_test_on_busy_session_is_409(client):
    client.registry.session.raises = SessionBusy("busy")
    response = client.post("/api/sessions/s1/run_test", json={"test": "sale.TestSaleOrder"})
    assert response.status_code == 409


def test_run_test_without_the_write_key_is_403(client):
    response = client.post(
        "/api/sessions/s1/run_test",
        json={"test": "sale.TestSaleOrder"},
        headers={"X-OS-Session-Key": ""},
    )
    assert response.status_code == 403
    assert client.registry.session.calls == []


class FakeJournal:
    def __init__(self, records=None):
        self._records = list(records or [])

    def records(self):

        return list(self._records)


def test_session_history_rebuilds_feed_from_the_journal(client):
    records = [
        {"kind": "exec", "id": 1, "code": "1 + 1"},
        {"kind": "result", "id": 1, "stdout": "", "error": None, "duration": 0.01},
        {"kind": "commit", "id": 2, "error": None},
    ]
    client.registry.session.journal = FakeJournal(records)
    response = client.get("/api/sessions/s1/history")
    assert response.status_code == 200
    body = response.json()
    expected = journal.feed_from_records(records)
    assert body["history"] == expected["history"]
    assert body["entries"] == expected["entries"]


def test_session_history_carries_session_meta(client):
    records = [
        {"kind": "session_open", "ts": "t0", "container": "c", "database": "db",
         "odoo": "19.0", "python": "3.12.13", "pid": 42},
        {"kind": "exec", "id": 1, "code": "1 + 1"},
        {"kind": "result", "id": 1, "stdout": "", "error": None, "duration": 0.01},
    ]
    client.registry.session.journal = FakeJournal(records)
    meta = client.get("/api/sessions/s1/history").json()["session"]
    assert meta["session_id"] == "s1"
    assert meta["container"] == "c"
    assert meta["database"] == "db"
    assert meta["odoo"] == "19.0"
    assert meta["pid"] == 42
    assert meta["commands"] == 1
    assert meta["committed"] is False
    assert meta["unmasked"] is True
    # The live session overrides what the journal remembers.
    assert meta["state"] == "ready"


def test_open_passes_the_client_token_through(client):
    """The browser has to recognise its own session_starting among several."""
    response = client.post(
        "/api/sessions",
        json={
            "container": "c", "database": "db",
            "odoo_bin": "/odoo-bin", "client_token": "tab-7",
        },
    )
    assert response.status_code == 200
    assert client.registry.open_kwargs["client_token"] == "tab-7"


def test_open_passes_the_probed_config_through(client):
    response = client.post(
        "/api/sessions",
        json={"container": "c", "database": "db", "odoo_bin": "/w/odoo-bin",
              "config": "/w/odoo.conf"},
    )
    assert response.status_code == 200
    assert client.registry.open_kwargs["config"] == "/w/odoo.conf"


def test_session_history_unknown_session_is_404(client):
    assert client.get("/api/sessions/nope/history").status_code == 404


def test_session_history_reads_a_closed_journal(tmp_path):
    """The Journals tab and /history share an id; the session need not still be live."""
    _journal_with_records(tmp_path, session_id="d6227894a75c")
    with TestClient(create_app(registry=Registry(journal_root=tmp_path)), base_url=LOCAL) as client:
        response = client.get("/api/sessions/d6227894a75c/history")
    assert response.status_code == 200
    body = response.json()
    assert body["history"] == ["env['res.partner'].search_count([])"]
    assert body["session"]["session_id"] == "d6227894a75c"
    assert body["session"]["ended_as"] == "session_close"
    # The transcript comes back, but never without saying the session is over:
    # an agent that reads only `entries` would carry on as if it could type.
    assert body["session"]["state"] == "gone"
    assert body["session"]["gone"] == {
        "error": "session_gone",
        "session_id": "d6227894a75c",
        "reason": "not registered",
        "target": {
            "container": "integra19",
            "database": "integra_db_19",
            "odoo_bin": None,
            "config": None,
            "target_kind": "docker",
            "host": None,
        },
        "journal": "/api/journals/d6227894a75c",
        "recovery": "open a new session on the same target; variables are lost",
    }


def test_session_history_of_a_live_session_carries_no_gone_marker(client):
    client.registry.session.journal = FakeJournal([{"kind": "exec", "id": 1, "code": "1"}])
    body = client.get("/api/sessions/s1/history").json()
    assert "gone" not in body, "everything about the session lives under `session`"
    assert "gone" not in body["session"]
    assert body["session"]["state"] != "gone"


def test_session_history_includes_journalled_stderr_only_when_asked(client):
    records = [
        {"kind": "exec", "id": 1, "code": "1"},
        {"kind": "stderr", "ts": "t1", "line": "INFO x"},
        {"kind": "result", "id": 1, "error": None},
    ]
    client.registry.session.journal = FakeJournal(records)
    body = client.get("/api/sessions/s1/history").json()
    assert "logs" not in body
    with_logs = client.get("/api/sessions/s1/history", params={"logs": True}).json()
    assert with_logs["logs"] == [{"ts": "t1", "line": "INFO x"}]
    assert with_logs["entries"] == body["entries"]
    as_browser = client.get("/api/sessions/s1/history?logs=true").json()
    assert as_browser["logs"] == with_logs["logs"]


def test_transaction_and_control_routes(client):
    assert client.post("/api/sessions/s1/commit").status_code == 200
    assert client.post("/api/sessions/s1/rollback").status_code == 200
    assert client.post("/api/sessions/s1/interrupt").status_code == 200
    assert [call[0] for call in client.registry.session.calls] == [
        "commit",
        "rollback",
        "interrupt",
    ]


def test_delete_closes_and_force_kills(client):
    assert client.delete("/api/sessions/s1").status_code == 200
    assert ("close", 10.0) in client.registry.session.calls


def test_sessions_and_logs(client):
    listing = client.get("/api/sessions").json()
    assert listing[0]["id"] == "s1"
    assert client.get("/api/sessions/s1/logs").json()["lines"] == ["WARNING something"]


@pytest.mark.parametrize("tail", [-1, -500])
def test_a_negative_log_tail_is_refused(client, tail):
    """Sliced as `[-tail:]`, -5 meant "all but the first five"."""
    assert client.get(f"/api/sessions/s1/logs?tail={tail}").status_code == 422


def test_websocket_delivers_published_events(client):
    with client.websocket_connect(WS + "/ws/sessions/s1") as socket:
        queue = client.registry.subscribers["s1"][0]
        queue.put_nowait({"kind": "state", "state": "busy"})
        assert socket.receive_json() == {"kind": "state", "state": "busy"}


def test_websocket_unknown_session_fails_promptly(client):
    with client.websocket_connect(WS + "/ws/sessions/nope") as socket:
        assert socket.receive_json() == {"error": "no session nope"}


def test_journals_use_registry_journal_root(tmp_path):
    session_id = "abc123"
    path = journal.journal_path(
        tmp_path,
        session_id,
        "c",
        "db",
        datetime(2026, 8, 15, 14, 30, 5, tzinfo=UTC),
    )
    journal.Journal(path).write("session_open", container="c", database="db", odoo="19.0")

    app = create_app(registry=Registry(journal_root=tmp_path))
    with TestClient(app, base_url=LOCAL) as test_client:
        entries = test_client.get("/api/journals").json()
        assert len(entries) == 1
        assert entries[0]["session_id"] == session_id


def test_index_is_served(client):
    response = client.get("/web")
    assert response.status_code == 200
    assert "odoo-sheller" in response.text


def test_root_redirects_to_web(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"].endswith("/web")


def test_swagger_docs_are_served(client):
    response = client.get("/docs")
    assert response.status_code == 200
    assert "swagger" in response.text.lower()
    schema = client.get("/openapi.json").json()
    assert schema["info"]["title"] == "odoo-sheller"


def test_swagger_pulls_nothing_from_a_third_party_but_the_bundle(client):
    """This page is the one that needs network. Name exactly what it reaches for."""
    hosts = set(re.findall(r"https?://([^/\"')\s]+)", client.get("/docs").text))
    assert hosts == {"cdn.jsdelivr.net"}, (
        "only the swagger-ui bundle may be remote; the favicon is served locally"
    )
    assert "/static/logo.svg" in client.get("/docs").text


def test_session_history_caps_the_log_tail(client):
    records = [{"kind": "stderr", "ts": f"t{i}", "line": f"line {i}"} for i in range(30)]
    client.registry.session.journal = FakeJournal(records)
    body = client.get("/api/sessions/s1/history", params={"logs": True, "log_tail": 5}).json()
    assert len(body["logs"]) == 5
    assert body["logs"][-1]["line"] == "line 29"
    assert body["logs_truncated"] is True


def test_session_history_rejects_an_absurd_log_tail(client):
    response = client.get("/api/sessions/s1/history", params={"logs": True, "log_tail": 999999})
    assert response.status_code == 422


def _journal_with_records(root, session_id="abc123"):
    path = journal.journal_path(
        root, session_id, "integra19", "integra_db_19", datetime(2026, 8, 15, 14, 30, 5, tzinfo=UTC)
    )
    log = journal.Journal(path)
    log.write("session_open", container="integra19", database="integra_db_19",
              odoo="19.0", python="3.12.13", pid=42)
    log.write("exec", id=1, code="env['res.partner'].search_count([])")
    log.write("result", id=1, stdout="", result="7", error=None, duration=0.05)
    log.write("commit", id=2, error=None)
    log.write("session_close")

    return path


def test_jsonl_export_leads_with_export_meta(tmp_path):
    _journal_with_records(tmp_path)
    with TestClient(create_app(registry=Registry(journal_root=tmp_path)), base_url=LOCAL) as client:
        response = client.get("/api/journals/abc123", params={"fmt": "jsonl"})
        assert response.status_code == 200
        lines = [json.loads(line) for line in response.text.splitlines() if line.strip()]

    meta = lines[0]
    assert meta["kind"] == "export_meta"
    assert meta["session_id"] == "abc123"
    assert meta["container"] == "integra19"
    assert meta["database"] == "integra_db_19"
    assert meta["odoo"] == "19.0"
    assert meta["commands"] == 1
    assert meta["committed"] is True
    assert meta["unmasked"] is True
    # The journal's own records follow untouched.
    assert [record["kind"] for record in lines[1:]] == [
        "session_open", "exec", "result", "commit", "session_close",
    ]


def test_markdown_export_states_the_session_up_front(tmp_path):
    _journal_with_records(tmp_path)
    with TestClient(create_app(registry=Registry(journal_root=tmp_path)), base_url=LOCAL) as client:
        text = client.get("/api/journals/abc123", params={"fmt": "markdown"}).text

    head = text.split("## ")[0]
    assert "abc123" in head
    assert "integra19" in head
    assert "integra_db_19" in head
    assert "19.0" in head
    assert "unmasked" in head.lower()


def test_exports_are_named_after_the_journal(tmp_path):
    path = _journal_with_records(tmp_path)
    with TestClient(create_app(registry=Registry(journal_root=tmp_path)), base_url=LOCAL) as client:
        for fmt, suffix in (("jsonl", "jsonl"), ("markdown", "md")):
            response = client.get("/api/journals/abc123", params={"fmt": fmt})
            assert f'filename="{path.stem}.{suffix}"' in response.headers["content-disposition"]


def test_delete_journal_removes_the_file(tmp_path):
    path = _journal_with_records(tmp_path)
    registry = Registry(journal_root=tmp_path)
    with TestClient(create_app(registry=registry), base_url=LOCAL) as client:
        response = client.delete(
            "/api/journals/abc123", headers={"X-OS-Admin-Key": registry.admin_key}
        )
        assert response.status_code == 200
        assert response.json() == {"deleted": "abc123"}
        assert client.get("/api/journals").json() == []
    assert not path.exists()


def test_delete_journal_needs_the_admin_key(tmp_path):
    """The only irreversible file operation in the API keeps the same guard."""
    path = _journal_with_records(tmp_path)
    registry = Registry(journal_root=tmp_path)
    with TestClient(create_app(registry=registry), base_url=LOCAL) as client:
        assert client.delete("/api/journals/abc123").status_code == 403
        wrong = client.delete(
            "/api/journals/abc123", headers={"X-OS-Admin-Key": "not-the-key"}
        )
        assert wrong.status_code == 403
        assert wrong.json()["detail"]["error"] == "admin_only"
    assert path.exists()


def test_delete_journal_missing_is_404(tmp_path):
    registry = Registry(journal_root=tmp_path)
    with TestClient(create_app(registry=registry), base_url=LOCAL) as client:
        response = client.delete(
            "/api/journals/nope", headers={"X-OS-Admin-Key": registry.admin_key}
        )
    assert response.status_code == 404
    assert "nope" in str(response.json()["detail"])


def test_delete_journal_of_a_live_session_is_409(tmp_path):
    path = _journal_with_records(tmp_path, session_id="s1")
    registry = Registry(journal_root=tmp_path)
    registry.sessions["s1"] = object()
    with TestClient(create_app(registry=registry), base_url=LOCAL) as client:
        response = client.delete(
            "/api/journals/s1", headers={"X-OS-Admin-Key": registry.admin_key}
        )
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "session_live"
    assert path.exists()


def test_delete_journal_refuses_a_glob_instead_of_an_id(tmp_path):
    """`*` once matched every journal and unlinked whichever came first."""
    kept = _journal_with_records(tmp_path)
    registry = Registry(journal_root=tmp_path)
    with TestClient(create_app(registry=registry), base_url=LOCAL) as client:
        response = client.delete(
            "/api/journals/*", headers={"X-OS-Admin-Key": registry.admin_key}
        )
    assert response.status_code == 404
    assert kept.exists()


# --- ownership and authorization ---------------------------------------


def test_exec_without_the_write_key_is_403(client):
    response = client.post(
        "/api/sessions/s1/exec", json={"code": "1"}, headers={"X-OS-Session-Key": ""}
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "not_owner"
    assert client.registry.session.calls == [], "a refused call must not reach the session"


def test_exec_with_the_wrong_key_is_403(client):
    response = client.post(
        "/api/sessions/s1/exec", json={"code": "1"}, headers={"X-OS-Session-Key": "nope"}
    )
    assert response.status_code == 403


def test_admin_key_does_not_grant_the_right_to_type(client):
    response = client.post(
        "/api/sessions/s1/exec",
        json={"code": "1"},
        headers={"X-OS-Session-Key": "", "X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 403, "watching is not editing"


def test_commit_without_the_right_is_423(client):
    client.registry.session.raises = CommitNotAllowed("not granted")
    response = client.post("/api/sessions/s1/commit")
    assert response.status_code == 423
    assert response.json()["detail"]["error"] == "commit_not_allowed"


def test_admin_may_interrupt_and_close_a_session_it_does_not_own(client):
    headers = {"X-OS-Session-Key": "", "X-OS-Admin-Key": ADMIN_KEY}
    assert client.post("/api/sessions/s1/interrupt", headers=headers).status_code == 200
    assert client.delete("/api/sessions/s1", headers=headers).status_code == 200


def test_a_stranger_cannot_close_a_session(client):
    response = client.delete("/api/sessions/s1", headers={"X-OS-Session-Key": ""})
    assert response.status_code == 403


def test_transfer_rotates_the_key_and_reports_pending_work(client):
    client.registry.session.pending_commands = 3
    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "agent", "label": "claude"}},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["owner"] == {"kind": "agent", "label": "claude"}
    assert body["write_key"] == "rotated-key"
    assert body["pending_commands"] == 3
    assert body["allow_commit"] is False, "a granted right must not travel with the session"


def test_taking_a_session_back_restores_the_human_commit_right(client):
    session = client.registry.session
    session.owner = {"kind": "agent", "label": "claude"}
    session.allow_commit = False
    session.write_key = "agents-key"
    session.former_keys = {OWNER_KEY}

    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "human", "label": "browser"}},
        headers={"X-OS-Session-Key": OWNER_KEY},
    )
    assert response.status_code == 200
    assert response.json()["owner"]["kind"] == "human"
    assert response.json()["allow_commit"] is True


def test_handing_over_your_own_session_needs_only_its_key(client):
    """You hold the key; all you are doing is giving it up."""
    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "agent", "label": "claude"}},
        headers={"X-OS-Session-Key": OWNER_KEY},
    )
    assert response.status_code == 200
    assert response.json()["owner"]["label"] == "claude"


def test_a_former_owner_can_take_a_session_back(client):
    """Handing work over is not giving up the session — no admin key needed."""
    session = client.registry.session
    session.write_key = "agents-key"
    session.former_keys = {OWNER_KEY}

    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "human", "label": "browser"}},
        headers={"X-OS-Session-Key": OWNER_KEY},
    )
    assert response.status_code == 200
    assert response.json()["owner"]["kind"] == "human"


@pytest.mark.parametrize(("headers", "given"), [
    ({"X-OS-Session-Key": OWNER_KEY}, True),
    ({"X-OS-Session-Key": "old-key"}, False),
    ({"X-OS-Admin-Key": "admin-secret", "X-OS-Session-Key": "stranger"}, False),
])
def test_only_the_owner_gives_a_session_away(client, headers, given):
    client.registry.session.former_keys = {"old-key"}
    client.registry.session.key_kinds["old-key"] = "human"
    client.registry.admin_key = "admin-secret"

    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "human", "label": "browser"}},
        headers=headers,
    )

    assert response.status_code == 200
    assert client.registry.session.given is given


def test_taking_a_session_from_someone_else_needs_the_admin_key(client):
    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "human", "label": "browser"}},
        headers={"X-OS-Session-Key": "not-the-key"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "admin_only"

    granted = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "human", "label": "browser"}},
        headers={"X-OS-Session-Key": "", "X-OS-Admin-Key": ADMIN_KEY},
    )
    assert granted.status_code == 200


def test_the_owner_grants_commit_on_their_own_session(client):
    """Whether your session may write is your call, not an admin ceremony."""
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True},
        headers={"X-OS-Session-Key": OWNER_KEY},
    )
    assert response.status_code == 200
    assert response.json()["allow_commit"] is True


def test_a_former_owner_grants_commit_after_handing_over(client):
    """The commonest case: you gave the session to an agent, then allow it to write."""
    session = client.registry.session
    session.write_key = "agents-key"
    session.former_keys = {OWNER_KEY}

    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True},
        headers={"X-OS-Session-Key": OWNER_KEY},
    )
    assert response.status_code == 200


def test_revoking_commit_from_a_human_owner_is_refused(client):
    """The gate only applies to agents; recording a revocation would be a lie."""
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": False},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "policy_not_applicable"
    assert not client.registry.session.calls


def test_revoking_commit_from_an_agent_owner_still_works(client):
    client.registry.session.owner = {"kind": "agent", "label": "mcp-agent"}
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": False},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 200
    assert ("set_allow_commit", False) in client.registry.session.calls


def test_policy_grant_needs_the_admin_key(client):
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True},
        headers={"X-OS-Session-Key": "a-key-from-nowhere"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "admin_only"

    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 200
    assert response.json()["allow_commit"] is True
    assert ("set_allow_commit", True) in client.registry.session.calls


def test_unknown_session_answers_with_recovery_instructions(client):
    client.registry.past_target = {
        "container": "integra19", "database": "integra_db_19", "odoo_bin": "/opt/odoo/odoo-bin",
    }
    detail = client.post("/api/sessions/gone/exec", json={"code": "1"}).json()["detail"]
    assert detail["error"] == "session_gone"
    assert detail["target"]["container"] == "integra19"
    assert detail["journal"] == "/api/journals/gone"
    assert "variables are lost" in detail["recovery"]


def test_sessions_never_leak_write_keys(client):
    listing = client.get("/api/sessions").json()
    assert "write_key" not in listing[0]
    assert listing[0]["owner"]["kind"] == "human"
    assert client.get("/api/sessions/s1").json().get("write_key") is None


def test_registry_socket_announces_sessions_coming_and_going(client):
    """A session opened by an agent must reach a watching browser without a reload."""
    with client.websocket_connect(WS + "/ws/sessions") as socket:
        queue = client.registry.watchers[0]
        queue.put_nowait({"kind": "session_opened", "session": {"id": "s2"}})
        assert socket.receive_json()["kind"] == "session_opened"


def test_registry_watchers_are_dropped_when_the_socket_closes(client):
    with client.websocket_connect(WS + "/ws/sessions"):
        assert len(client.registry.watchers) == 1
    assert client.registry.watchers == []


def test_a_dead_session_can_be_closed_by_anyone(client):
    """A stranded tab is worse than a strict rule: the process is already gone."""
    client.registry.session.state = SessionState.DEAD
    response = client.delete("/api/sessions/s1", headers={"X-OS-Session-Key": ""})
    assert response.status_code == 200
    assert "s1" not in client.registry.sessions


def test_a_live_session_still_needs_rights_to_close(client):
    client.registry.session.state = SessionState.READY
    response = client.delete("/api/sessions/s1", headers={"X-OS-Session-Key": ""})
    assert response.status_code == 403
    assert "s1" in client.registry.sessions


def test_the_previous_owner_can_close_a_session_it_handed_over(client):
    """After a handover the browser has no write key — it must still be able to stop."""
    session = client.registry.session
    session.write_key = "rotated-key"
    session.former_keys = {OWNER_KEY}
    session.held_by = lambda key: bool(key) and (
        key == session.write_key or key in session.former_keys
    )

    response = client.delete("/api/sessions/s1", headers={"X-OS-Session-Key": OWNER_KEY})
    assert response.status_code == 200


def test_a_stranger_still_cannot_close_a_live_session(client):
    session = client.registry.session
    session.former_keys = set()
    session.held_by = lambda key: key == session.write_key
    response = client.delete("/api/sessions/s1", headers={"X-OS-Session-Key": "nope"})
    assert response.status_code == 403


JS_LISTING = {
    "runner": "hoot",
    "files": [{"path": "static/tests/a.test.js", "in_manifest": True, "tests": ["renders"]}],
    "run": {"test": "web.WebSuite.test_unit_desktop", "params": "@widget"},
}


def test_list_tests_returns_the_catalogue(client, monkeypatch):
    async def fake_list(container, module, runner=None):
        assert container == "qbo19"
        assert module == "widget"

        return {
            "ok": True,
            "module": "widget",
            "path": "/addons/widget",
            "classes": [{"name": "TestAlpha", "spec": "widget.TestAlpha", "methods": []}],
            "error": None,
            "error_code": None,
            "js": JS_LISTING,
        }

    monkeypatch.setattr("odoo_sheller.discovery.list_tests", fake_list)
    response = client.get("/api/containers/qbo19/tests", params={"module": "widget"})
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "module": "widget",
        "path": "/addons/widget",
        "classes": [{"name": "TestAlpha", "spec": "widget.TestAlpha", "methods": []}],
        "js": JS_LISTING,
    }
    assert "ok" not in body


def test_list_tests_rejects_a_dotted_spec(client):
    response = client.get("/api/containers/qbo19/tests", params={"module": "sale.TestSale"})
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_module_name"


def test_list_tests_missing_module_query_is_invalid(client):
    response = client.get("/api/containers/qbo19/tests")
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_module_name"


def test_list_tests_unknown_module_is_404(client, monkeypatch):
    async def fake_list(container, module, runner=None):

        return {
            "ok": False,
            "module": module,
            "path": None,
            "classes": [],
            "error": "module widget not on addons path",
            "error_code": "module_not_found",
        }

    monkeypatch.setattr("odoo_sheller.discovery.list_tests", fake_list)
    response = client.get("/api/containers/qbo19/tests", params={"module": "widget"})
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["error"] == "module_not_found"
    assert "disk" in detail["recovery"]


def test_list_tests_docker_failure_is_502(client, monkeypatch):
    async def fake_list(container, module, runner=None):

        return {
            "ok": False,
            "module": module,
            "path": None,
            "classes": [],
            "error": "OCI runtime exec failed",
            "error_code": None,
        }

    monkeypatch.setattr("odoo_sheller.discovery.list_tests", fake_list)
    response = client.get("/api/containers/qbo19/tests", params={"module": "widget"})
    assert response.status_code == 502


def test_open_forwards_autoclose(client):
    """Only a caller that says so gets a self-closing session."""
    response = client.post(
        "/api/sessions",
        json={"container": "c", "database": "db", "odoo_bin": "/odoo-bin", "autoclose": True},
    )
    assert response.status_code == 200
    assert client.registry.open_kwargs["autoclose"] is True


def test_open_does_not_autoclose_by_default(client):
    client.post(
        "/api/sessions", json={"container": "c", "database": "db", "odoo_bin": "/odoo-bin"}
    )
    assert client.registry.open_kwargs["autoclose"] is False


# --- cards: where a remote instance is, written down by a human ----------

ADMIN = {"X-OS-Admin-Key": ADMIN_KEY}
BUILD = {"kind": "odoosh", "build": "36887345", "host": "build.dev.odoo.com"}


def test_no_cards_to_begin_with(client):
    assert client.get("/api/targets").json() == []


def test_a_card_is_written_only_with_the_admin_key(client):
    refused = client.post("/api/targets", json=BUILD)
    assert refused.status_code == 403
    assert refused.json()["detail"]["error"] == "admin_only"
    wrong = client.post("/api/targets", json=BUILD, headers={"X-OS-Admin-Key": "nope"})
    assert wrong.status_code == 403
    assert client.get("/api/targets").json() == []

    written = client.post("/api/targets", json=BUILD, headers=ADMIN)
    assert written.status_code == 200
    assert written.json() == {
        "id": "odoosh-36887345", "kind": "odoosh", "name": "36887345",
        "build": "36887345", "host": "build.dev.odoo.com", "stage": "production",
    }
    assert client.get("/api/targets").json() == [written.json()]


def test_the_list_needs_no_key(client):
    """A key to merely see the cards would mean the Connect screen asks for the
    admin key on every load, for a feature most people never use. The cards hold
    names, not secrets; what they do — write, change, probe — is gated."""
    client.post("/api/targets", json=BUILD, headers=ADMIN)
    assert client.get("/api/targets").status_code == 200


def test_a_card_is_changed_and_deleted_only_with_the_admin_key(client):
    client.post("/api/targets", json=BUILD, headers=ADMIN)
    card = "/api/targets/odoosh-36887345"
    assert client.put(card, json={"host": "other.dev.odoo.com"}).status_code == 403
    assert client.delete(card).status_code == 403
    assert client.get("/api/targets").json()[0]["host"] == "build.dev.odoo.com"

    changed = client.put(card, json={"host": "other.dev.odoo.com"}, headers=ADMIN)
    assert changed.status_code == 200
    assert changed.json()["host"] == "other.dev.odoo.com"
    assert client.delete(card, headers=ADMIN).status_code == 200
    assert client.get("/api/targets").json() == []


def test_a_card_nobody_wrote_is_404(client):
    assert client.put("/api/targets/odoosh-9", json={"host": "h"}, headers=ADMIN).status_code == 404
    assert client.delete("/api/targets/odoosh-9", headers=ADMIN).status_code == 404


def test_a_build_is_written_down_with_a_name(client):
    written = client.post("/api/targets", json={**BUILD, "name": "acme staging"}, headers=ADMIN)
    assert written.status_code == 200
    assert written.json()["name"] == "acme staging"
    assert client.get("/api/targets").json()[0]["name"] == "acme staging"


def test_a_build_card_follows_a_new_build_under_its_name(client):
    client.post("/api/targets", json={**BUILD, "name": "acme"}, headers=ADMIN)
    response = client.put(
        "/api/targets/odoosh-36887345",
        json={"name": "acme staging", "build": "36887399", "host": "next.dev.odoo.com"},
        headers=ADMIN,
    )
    assert response.status_code == 200
    assert response.json() == {
        "id": "odoosh-36887399", "kind": "odoosh", "name": "acme staging",
        "build": "36887399", "host": "next.dev.odoo.com", "stage": "production",
    }
    assert [card["id"] for card in client.get("/api/targets").json()] == ["odoosh-36887399"]


def test_a_build_card_cannot_take_another_card_s_build(client):
    client.post("/api/targets", json=BUILD, headers=ADMIN)
    client.post("/api/targets", json={**BUILD, "build": "1"}, headers=ADMIN)
    response = client.put("/api/targets/odoosh-36887345", json={"build": "1"}, headers=ADMIN)
    assert response.status_code == 422
    assert "build" in str(response.json()["detail"])


def test_a_build_card_has_no_ssh_field_to_change(client):
    client.post("/api/targets", json=BUILD, headers=ADMIN)
    response = client.put("/api/targets/odoosh-36887345", json={"access": "ssh a@b"}, headers=ADMIN)
    assert response.status_code == 422
    assert "access" in str(response.json()["detail"])


def test_a_build_declares_production_unless_told_otherwise(client):
    """The default a server card has, and for the same reason: the guard it
    picks is the strictest."""
    assert client.post("/api/targets", json=BUILD, headers=ADMIN).json()["stage"] == "production"
    staging = client.post("/api/targets", json={**BUILD, "build": "1", "stage": "staging"}, headers=ADMIN)
    assert staging.json()["stage"] == "staging"


def test_a_build_stage_is_changed_and_checked(client):
    client.post("/api/targets", json=BUILD, headers=ADMIN)
    card = "/api/targets/odoosh-36887345"
    assert client.put(card, json={"stage": "staging"}, headers=ADMIN).json()["stage"] == "staging"
    refused = client.put(card, json={"stage": "dev"}, headers=ADMIN)
    assert refused.status_code == 422
    assert "stage" in str(refused.json()["detail"])
    assert client.post("/api/targets", json={**BUILD, "stage": "dev"}, headers=ADMIN).status_code == 422


@pytest.mark.parametrize(
    ("build", "host"),
    [
        ("-oProxyCommand=touch /tmp/x", "build.dev.odoo.com"),
        ("36887345", "-oProxyCommand=x"),
        ("a b", "h"),
        ("1", "h;id"),
        ("", "h"),
    ],
)
def test_a_build_or_host_that_is_not_a_name_is_422_before_anything_runs(
    client, monkeypatch, build, host
):
    probed = []

    async def fake_probe(build, host, runner=None):
        probed.append((build, host))

        return {}

    monkeypatch.setattr("odoo_sheller.api.discovery.probe_odoosh", fake_probe)
    body = {"kind": "odoosh", "build": build, "host": host}
    assert client.post("/api/targets", json=body, headers=ADMIN).status_code == 422
    assert client.post("/api/targets/probe", json=body, headers=ADMIN).status_code == 422
    assert client.get("/api/targets").json() == []
    assert probed == []


@pytest.mark.parametrize("host", ["-oProxyCommand=x", "a b", "h;id", ""])
def test_a_host_that_is_not_a_name_cannot_replace_a_good_one(client, host):
    client.post("/api/targets", json=BUILD, headers=ADMIN)
    response = client.put("/api/targets/odoosh-36887345", json={"host": host}, headers=ADMIN)
    assert response.status_code == 422
    assert client.get("/api/targets").json()[0]["host"] == "build.dev.odoo.com"


def test_probing_a_card_answers_what_the_instance_said(client, monkeypatch):
    async def fake_probe(build, host, runner=None):

        return {"ok": True, "supported": True, "stage": "staging",
                "db_name": "ventor-dev-36887345", "odoo_version": "19.0", "error": None}

    monkeypatch.setattr("odoo_sheller.api.discovery.probe_odoosh", fake_probe)
    body = client.post("/api/targets/probe", json=BUILD, headers=ADMIN).json()
    assert body["stage"] == "staging"
    assert body["db_name"] == "ventor-dev-36887345"
    assert client.get("/api/targets").json() == [], "a probe stores nothing"


def test_probing_is_the_admin_s_act(client, monkeypatch):
    """It makes this machine open an ssh connection to a host somebody named."""
    called = []

    async def fake_probe(build, host, runner=None):
        called.append(build)

        return {}

    monkeypatch.setattr("odoo_sheller.api.discovery.probe_odoosh", fake_probe)
    assert client.post("/api/targets/probe", json=BUILD).status_code == 403
    assert called == []


def test_the_probe_by_body_is_gone(client):
    """Probing runs on a card, behind the admin key. The open endpoint that took
    any build and host from anyone is not kept for compatibility."""
    assert client.post("/api/probe/odoosh", json=BUILD).status_code == 404


def test_a_file_that_cannot_be_read_is_a_500_that_says_which_and_why(client):
    client.registry.targets.path.write_text("{oops", encoding="utf-8")
    for response in (
        client.get("/api/targets"),
        client.post("/api/targets", json=BUILD, headers=ADMIN),
    ):
        assert response.status_code == 500
        detail = response.json()["detail"]
        assert detail["error"] == "targets_file_unusable"
        assert "targets.json" in detail["message"]
    assert client.registry.targets.path.read_text(encoding="utf-8") == "{oops"


# --- ssh cards: a server someone wrote down ----------------------------------

SSH = {
    "kind": "ssh",
    "name": "acme prod",
    "access": "ssh -i /k/key.pem ubuntu@srv.example.com sudo -n -u odoo -H",
    "launch": "/opt/odoo/env/bin/python /opt/odoo/odoo-bin shell -c /opt/odoo/odoo.conf",
}


def test_an_ssh_card_is_written_with_the_admin_key_and_defaults_to_production(client):
    assert client.post("/api/targets", json=SSH).status_code == 403
    written = client.post("/api/targets", json=SSH, headers=ADMIN)
    assert written.status_code == 200
    card = written.json()
    assert card["id"].startswith("ssh-")
    assert (card["kind"], card["name"], card["stage"]) == ("ssh", "acme prod", "production")
    assert "database" not in card
    assert card["access"] == SSH["access"] and card["launch"] == SSH["launch"]
    assert client.get("/api/targets").json() == [card]


def test_an_ssh_card_carries_a_summary_so_it_can_be_read_before_it_is_probed(client):
    launch = SSH["launch"] + " -d acme"
    card = client.post("/api/targets", json={**SSH, "launch": launch}, headers=ADMIN).json()
    assert card["summary"] == {
        "destination": "ubuntu@srv.example.com",
        "port": None,
        "runs_as": "odoo",
        "database": "acme",
        "error": None,
    }
    assert client.get("/api/targets").json() == [card]


def test_a_card_that_no_longer_parses_says_so_in_the_list_and_is_still_listed(client):
    """A key file that has gone since the card was written. The card has to stay
    visible — it is how its owner finds out, and edits it."""
    client.post("/api/targets", json=SSH, headers=ADMIN)
    client.registry.targets._is_file = lambda path: False
    listed = client.get("/api/targets").json()
    assert len(listed) == 1
    assert listed[0]["summary"]["error"]
    assert "key.pem" in listed[0]["summary"]["error"]
    assert listed[0]["summary"]["destination"] is None


def test_an_odoosh_card_has_no_summary(client):
    assert "summary" not in client.post("/api/targets", json=BUILD, headers=ADMIN).json()


def test_both_kinds_are_listed_together(client):
    client.post("/api/targets", json=BUILD, headers=ADMIN)
    client.post("/api/targets", json=SSH, headers=ADMIN)
    assert [card["kind"] for card in client.get("/api/targets").json()] == ["odoosh", "ssh"]


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"access": "ssh -o ProxyCommand=x u@h"}, "access"),
        ({"access": "ssh u@h sudo su"}, "access"),
        ({"access": "ssh u@h\nsudo su"}, "access"),
        ({"launch": "odoo-bin shell"}, "launch"),
        ({"launch": "/x/odoo-bin -c /y"}, "launch"),
    ],
)
def test_a_recipe_the_grammar_refuses_is_a_422_that_names_the_field(client, change, field):
    response = client.post("/api/targets", json={**SSH, **change}, headers=ADMIN)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["error"] == "invalid_recipe"
    assert detail["field"] == field
    assert detail["message"]
    assert client.get("/api/targets").json() == []


@pytest.mark.parametrize("change", [{"stage": "prod"}, {"name": ""}, {"name": "x" * 99}])
def test_a_stage_or_name_that_is_not_one_is_a_422(client, change):
    assert client.post("/api/targets", json={**SSH, **change}, headers=ADMIN).status_code == 422


def test_a_second_card_with_the_same_name_is_a_422(client):
    client.post("/api/targets", json=SSH, headers=ADMIN)
    response = client.post("/api/targets", json={**SSH, "name": "ACME PROD"}, headers=ADMIN)
    assert response.status_code == 422
    assert "already" in str(response.json()["detail"])


def test_a_card_of_a_kind_nobody_knows_is_a_422(client):
    assert client.post("/api/targets", json={**SSH, "kind": "telnet"}, headers=ADMIN).status_code == 422
    assert client.post("/api/targets", json={"name": "x"}, headers=ADMIN).status_code == 422


def test_an_ssh_card_is_changed_and_a_refused_change_changes_nothing(client):
    card = client.post("/api/targets", json=SSH, headers=ADMIN).json()
    url = f"/api/targets/{card['id']}"
    assert client.put(url, json={"stage": "staging"}).status_code == 403
    changed = client.put(url, json={"stage": "staging"}, headers=ADMIN)
    assert changed.status_code == 200
    assert changed.json()["stage"] == "staging"
    refused = client.put(url, json={"access": "ssh -o ProxyCommand=x u@h"}, headers=ADMIN)
    assert refused.status_code == 422
    assert refused.json()["detail"]["field"] == "access"
    assert client.get("/api/targets").json() == [changed.json()]


@pytest.mark.parametrize(
    ("method", "url"),
    [
        ("post", "/api/targets"),
        ("post", "/api/targets/parse"),
        ("post", "/api/targets/probe"),
    ],
)
def test_a_database_sent_to_a_card_is_refused_in_words_not_dropped(client, method, url):
    """The field is gone. A page or script that still sends one would otherwise
    have it ignored, and open the server's default database instead of the one
    it meant."""
    body = {**SSH, "kind": "ssh", "database": "acme"}
    response = getattr(client, method)(url, json=body, headers=ADMIN)
    assert response.status_code == 422
    assert "-d" in response.text and "Launch" in response.text
    empty = getattr(client, method)(url, json={**body, "database": None}, headers=ADMIN)
    assert empty.status_code != 422 or "-d" not in empty.text, "null is not a database"


def test_a_database_sent_in_a_change_is_refused_in_words_too(client):
    card = client.post("/api/targets", json=SSH, headers=ADMIN).json()
    response = client.put(f"/api/targets/{card['id']}", json={"database": "acme"}, headers=ADMIN)
    assert response.status_code == 422
    assert "-d" in response.text and "Launch" in response.text


def test_an_ssh_card_is_deleted(client):
    card = client.post("/api/targets", json=SSH, headers=ADMIN).json()
    assert client.delete(f"/api/targets/{card['id']}").status_code == 403
    assert client.delete(f"/api/targets/{card['id']}", headers=ADMIN).status_code == 200
    assert client.get("/api/targets").json() == []


def test_the_parse_decodes_what_the_person_wrote_without_touching_the_network(client, monkeypatch):
    async def never(*args, **kwargs):
        raise AssertionError("parsing must not reach the network")

    monkeypatch.setattr("odoo_sheller.api.discovery.probe_ssh", never)
    body = {k: SSH[k] for k in ("access", "launch")}
    assert client.post("/api/targets/parse", json=body).status_code == 403
    response = client.post("/api/targets/parse", json=body, headers=ADMIN)
    assert response.status_code == 200
    result = response.json()
    assert result["ok"] is True
    assert result["breakdown"]["login"]["host"] == "srv.example.com"
    assert result["breakdown"]["runs_as"] == "odoo"
    assert result["breakdown"]["assembled"].startswith("ssh -i /k/key.pem -- ubuntu@srv.example.com sudo -n -u odoo -H sh -c ")


def test_the_parse_reports_every_field_that_is_wrong_at_once(client):
    response = client.post(
        "/api/targets/parse",
        json={"access": "ssh -o ProxyCommand=x u@h", "launch": "odoo-bin shell"},
        headers=ADMIN,
    )
    assert response.status_code == 200, "a form being typed is not an error"
    result = response.json()
    assert result["ok"] is False
    assert set(result["errors"]) == {"access", "launch"}
    assert "ProxyCommand" in result["errors"]["access"]
    assert "breakdown" not in result or result["breakdown"] is None


def test_probing_an_ssh_card_shows_what_it_means_and_what_the_server_said(client, monkeypatch):
    seen = {}

    async def fake_probe(access, launch, runner=None):
        seen["destination"] = access.destination
        seen["launch"] = launch.argv

        return {"ok": True, "supported": True, "effective_user": "odoo", "odoo_version": "13.0"}

    monkeypatch.setattr("odoo_sheller.api.discovery.probe_ssh", fake_probe)
    body = {k: SSH[k] for k in ("kind", "access", "launch")}
    assert client.post("/api/targets/probe", json=body).status_code == 403
    result = client.post("/api/targets/probe", json=body, headers=ADMIN).json()
    assert result["effective_user"] == "odoo"
    assert result["breakdown"]["runs_as"] == "odoo"
    assert seen["destination"] == "ubuntu@srv.example.com"
    assert client.get("/api/targets").json() == [], "a probe stores nothing"


def test_probing_a_recipe_the_grammar_refuses_never_reaches_the_network(client, monkeypatch):
    async def never(*args, **kwargs):
        raise AssertionError("a refused recipe must not be probed")

    monkeypatch.setattr("odoo_sheller.api.discovery.probe_ssh", never)
    response = client.post(
        "/api/targets/probe",
        json={"kind": "ssh", "access": "ssh -o ProxyCommand=x u@h", "launch": SSH["launch"]},
        headers=ADMIN,
    )
    assert response.status_code == 422
    assert response.json()["detail"]["field"] == "access"


def test_opening_a_card_that_no_longer_parses_is_422_with_the_field(client):
    from odoo_sheller.recipe import RecipeError

    async def refuse(**kwargs):
        raise RecipeError("key file /k/key.pem does not exist, or is not a file", field="access")

    client.registry.open = refuse
    response = client.post("/api/sessions", json={"target_id": "ssh-1"}, headers=ADMIN)
    assert response.status_code == 422
    assert response.json()["detail"]["field"] == "access"


# --- opening a session on a card -------------------------------------------


def test_open_forwards_a_card_by_its_id(client):
    response = client.post(
        "/api/sessions", json={"target_id": "odoosh-36887345"}, headers=ADMIN
    )
    assert response.status_code == 200
    assert client.registry.open_kwargs["target_id"] == "odoosh-36887345"


# --- only a human opens a remote target, and the daemon is what says so ------------
#
# The daemon cannot tell a person's click from a script that imitates one, and a
# key the person has to type is a cost on every open, for the one person it is
# meant not to stop. What it can tell is whether a request came from the page it
# serves: a browser puts that page's Origin on every POST, and `curl`, `requests`
# and `httpx` put nothing. So a remote target opens for the page, or for the admin
# key, and not for a bare request.

PAGE = {"Origin": LOCAL}


def test_a_bare_request_cannot_open_a_remote_target(client):
    """It used to hold by omission: no MCP tool takes a card. That stops an agent
    that uses the tools and nothing that can reach the port — `curl` to
    127.0.0.1 with an id read from the open list would have opened a production
    server."""
    response = client.post("/api/sessions", json={"target_id": "ssh-1"})
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["error"] == "needs_a_human"
    assert "remote" in detail["act"]
    assert "Grant access" in detail["recovery"], "and it says what a human does, and what to do next"
    assert not hasattr(client.registry, "open_kwargs"), "nothing was asked of the registry"


def test_the_page_opens_a_remote_target_with_no_key(client):
    """The person at the UI is the admin already, and is not asked to prove it."""
    response = client.post("/api/sessions", json={"target_id": "ssh-1"}, headers=PAGE)
    assert response.status_code == 200
    assert client.registry.open_kwargs["target_id"] == "ssh-1"


def test_the_admin_key_opens_it_too(client):
    response = client.post("/api/sessions", json={"target_id": "ssh-1"}, headers=ADMIN)
    assert response.status_code == 200


def test_a_wrong_admin_key_is_no_better_than_none(client):
    response = client.post(
        "/api/sessions", json={"target_id": "ssh-1"}, headers={"X-OS-Admin-Key": "nope"}
    )
    assert response.status_code == 403
    assert not hasattr(client.registry, "open_kwargs")


def test_a_session_key_is_not_a_page(client):
    """The agent that was handed a session holds a write key. It is not this."""
    response = client.post(
        "/api/sessions",
        json={"target_id": "ssh-1"},
        headers={"X-OS-Session-Key": OWNER_KEY},
    )
    assert response.status_code == 403
    assert not hasattr(client.registry, "open_kwargs")


def test_a_local_container_still_opens_without_either(client):
    """The line is *remote*: a container on this machine is yours, and an agent
    opens its own through the tool."""
    response = client.post(
        "/api/sessions", json={"container": "c", "database": "db", "odoo_bin": "/b"}
    )
    assert response.status_code == 200
    assert client.registry.open_kwargs["target_id"] is None


def test_the_refusal_comes_before_anything_about_the_card_is_looked_up(client):
    """A refused caller learns nothing — not even that the card exists."""
    async def would_say(**kwargs):
        raise KeyError("no target 'ssh-1'")

    client.registry.open = would_say
    response = client.post("/api/sessions", json={"target_id": "ssh-1"})
    assert response.status_code == 403


def test_a_foreign_origin_is_not_the_page(client):
    """The guard answers for that first: an Origin that is not this daemon's own
    never reaches the route, so naming one does not open anything."""
    response = client.post(
        "/api/sessions", json={"target_id": "ssh-1"}, headers={"Origin": "http://evil.example"}
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "foreign_origin"
    assert not hasattr(client.registry, "open_kwargs")


def test_a_build_and_a_host_are_no_longer_an_open_body(client):
    """Removed on purpose, with no compatibility: a session opens a card a human
    wrote down, not whatever a caller names."""
    client.post(
        "/api/sessions",
        json={"container": "c", "database": "d", "kind": "odoosh", "build": "1", "host": "h"},
    )
    kwargs = client.registry.open_kwargs
    assert "build" not in kwargs
    assert "host" not in kwargs
    assert "kind" not in kwargs


def test_opening_a_card_nobody_wrote_is_404(client):
    async def missing(**kwargs):
        raise KeyError("no target 'odoosh-9'")

    client.registry.open = missing
    response = client.post("/api/sessions", json={"target_id": "odoosh-9"}, headers=ADMIN)
    assert response.status_code == 404
    assert "odoosh-9" in str(response.json()["detail"])


def test_opening_an_unusable_build_is_422_not_500(client):
    async def refuse(**kwargs):
        raise ValueError("Odoo 17.0 found; only 19 is supported")

    client.registry.open = refuse
    response = client.post("/api/sessions", json={"target_id": "odoosh-1"}, headers=ADMIN)
    assert response.status_code == 422
    assert "17.0" in str(response.json()["detail"])


def test_revoking_commit_on_an_ssh_session_is_a_real_act_like_on_any_remote(client):
    """The flag gates the human too on a remote target, so refusing the revocation
    would be the lie: it is not an agent latch there."""
    session = client.registry.session
    session.owner = {"kind": "human", "label": "browser"}
    session.describe = lambda: {"id": "s1", "kind": "ssh", "stage": "staging",
                                "owner": dict(session.owner)}
    response = client.post(
        "/api/sessions/s1/policy", json={"allow_commit": False}, headers=ADMIN
    )
    assert response.status_code == 200
    assert ("set_allow_commit", False) in session.calls


def test_a_production_commit_is_refused_as_terminal_not_as_pending(client):
    """`commit_not_allowed` means "ask the human". This one means "never", and
    an agent told to poll for a grant that will never come would poll forever."""
    from odoo_sheller.session import CommitForbidden

    client.registry.session.raises = CommitForbidden(
        "this session runs on production (99 at build-99.dev.odoo.com); "
        "commit is refused there, rollback is not"
    )
    response = client.post("/api/sessions/s1/commit")
    assert response.status_code == 423
    detail = response.json()["detail"]
    assert detail["error"] == "commit_forbidden"
    assert "production" in detail["message"]
    assert "build-99.dev.odoo.com" in detail["message"], "name the instance"
    assert "rollback" in detail["recovery"]


def test_granting_commit_to_an_agent_on_production_is_refused_as_terminal(client):
    """Only a human writes to production. The grant is refused for a session an
    agent holds, and the code says nothing will change that."""
    from odoo_sheller.session import CommitForbidden

    def refuse(allowed, confirm=None):
        raise CommitForbidden("this session runs on production (99 at h)")

    client.registry.session.set_allow_commit = refuse
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True, "confirm": "99"},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 423
    assert response.json()["detail"]["error"] == "commit_forbidden"


def test_the_name_typed_to_grant_production_reaches_the_session(client):
    session = client.registry.session
    session.describe = lambda: {"id": "s1", "kind": "ssh", "stage": "production",
                                "owner": dict(session.owner)}
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True, "confirm": "acme production"},
        headers=ADMIN,
    )
    assert response.status_code == 200
    assert session.confirmed == "acme production"


def test_a_grant_for_production_without_its_name_is_a_request_to_complete_not_a_refusal(client):
    """422, and a code of its own: the human can fix this one by typing."""
    from odoo_sheller.session import ProductionConfirmation

    def ask(allowed, confirm=None):
        raise ProductionConfirmation(
            "writing to production has to be confirmed by typing its name, 'acme production'"
        )

    client.registry.session.set_allow_commit = ask
    response = client.post(
        "/api/sessions/s1/policy", json={"allow_commit": True}, headers=ADMIN
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["error"] == "confirm_target"
    assert "acme production" in detail["message"]
    assert "type" in detail["recovery"]


def test_revoking_commit_from_a_human_on_a_remote_target_is_allowed(client):
    """The refusal exists because locally the flag does not gate a human, so
    storing a revocation would lie. On someone else's instance it does gate
    them, so revoking is a real act."""
    session = client.registry.session
    session.owner = {"kind": "human", "label": "browser"}
    session.describe = lambda: {"id": "s1", "kind": "odoosh", "stage": "staging",
                                "owner": dict(session.owner)}

    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": False},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 200
    assert ("set_allow_commit", False) in session.calls


def test_revoking_commit_from_a_local_human_is_still_refused(client):
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": False},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "policy_not_applicable"


def test_health_says_how_to_reach_an_mcp_server_for_this_daemon():
    """Over HTTP a caller does not care whether the daemon is native or in a
    container. The MCP server is the exception: it is spawned, not called, and
    a containerized daemon's has to be spawned inside that container."""
    import sys

    app = create_app(registry=Registry(admin_key=ADMIN_KEY))
    with TestClient(app, base_url=LOCAL) as client:
        body = client.get("/health").json()
    assert body["container"] is False
    assert body["mcp"] == {"command": sys.executable, "args": ["-m", "odoo_sheller.mcp"]}


def test_health_hands_out_a_docker_exec_when_containerized(monkeypatch):
    """The container's own id is its hostname, and that works as docker exec's
    target whatever name the container was started under."""
    from odoo_sheller.api import IN_CONTAINER_ENV

    monkeypatch.setenv(IN_CONTAINER_ENV, "1")
    monkeypatch.setattr("odoo_sheller.api.socket.gethostname", lambda: "deadbeef1234")
    app = create_app(registry=Registry(admin_key=ADMIN_KEY))
    with TestClient(app, base_url=LOCAL) as client:
        body = client.get("/health").json()
    assert body["container"] is True
    assert body["mcp"]["command"] == "docker"
    assert body["mcp"]["args"] == [
        "exec", "-i", "deadbeef1234", "python", "-m", "odoo_sheller.mcp",
    ]


def test_health_admits_it_cannot_say_rather_than_guessing(monkeypatch):
    """A frozen daemon whose sibling tree is missing has no honest answer, and
    a command that fails in the caller's hands is worse than none."""
    monkeypatch.setattr("odoo_sheller.api.sys.frozen", True, raising=False)
    monkeypatch.setattr("odoo_sheller.api.sys.executable", "/nowhere/odoo-sheller/odoo-sheller")
    app = create_app(registry=Registry(admin_key=ADMIN_KEY))
    with TestClient(app, base_url=LOCAL) as client:
        body = client.get("/health").json()
    assert body["mcp"] is None


# --- an owner is a kind and a name, and callers send only the kind ---------
#
# A program that drives this daemon — a migration tool, say — opens a session
# and hands it to its agent over plain HTTP, without the browser's help. It
# sent `{"kind": "agent"}`, the body model was a bare dict, and the daemon
# stored exactly that. The session then read `watching · undefined` in the UI,
# `by agent (None)` in its own transcript, and os_history raised KeyError on
# it. The kind is a usable name on its own; an absent label becomes it.


def test_a_handover_without_a_label_is_named_after_its_kind(client):
    response = client.post(
        "/api/sessions/s1/owner", json={"owner": {"kind": "agent"}}
    )
    assert response.status_code == 200, response.text
    assert response.json()["owner"] == {"kind": "agent", "label": "agent"}


def test_a_label_that_was_given_is_kept(client):
    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "agent", "label": "migrator"}},
    )
    assert response.status_code == 200, response.text
    assert response.json()["owner"]["label"] == "migrator"


def test_an_owner_of_an_unknown_kind_is_refused(client):
    """`kind` decides whether commit is gated, so a typo must not pass as one
    more kind the daemon has never heard of."""
    response = client.post(
        "/api/sessions/s1/owner", json={"owner": {"kind": "robot", "label": "x"}}
    )
    assert response.status_code == 422


def test_opening_a_session_without_a_label_is_named_the_same_way(client):
    response = client.post(
        "/api/sessions",
        json={
            "container": "c1",
            "database": "db",
            "odoo_bin": "/opt/odoo/odoo-bin",
            "owner": {"kind": "agent"},
        },
    )
    assert response.status_code == 200, response.text
    assert client.registry.open_kwargs["owner"] == {"kind": "agent", "label": "agent"}


def test_run_test_takes_a_bare_module_for_the_whole_module(client):
    response = client.post("/api/sessions/s1/run_test", json={"test": "integration_prestashop"})
    assert response.status_code == 200
    assert client.registry.session.calls[-1] == ("run_test", "integration_prestashop", None, None)


def test_a_malformed_spec_names_all_three_forms(client):
    response = client.post("/api/sessions/s1/run_test", json={"test": "sale."})
    assert response.status_code == 400
    recovery = response.json()["detail"]["recovery"]
    assert "'module'" in recovery
    assert "'module.TestClass'" in recovery
    assert "'module.TestClass.test_method'" in recovery


# --- a grant is a human's act ---------------------------------------------


def _handed_to_an_agent(client):
    """The fake session after a human handed it over: the agent holds the
    current key, the browser still holds its own as a former one."""
    session = client.registry.session
    agent_key = session.transfer_owner({"kind": "agent", "label": "claude"})
    session.allow_commit = False

    return session, agent_key


def test_an_agent_cannot_grant_itself_commit_with_its_own_key(client):
    """Its key opens the session, which `held_by` accepted as authority enough
    to decide whether the session may write — the very gate it is behind."""
    session, agent_key = _handed_to_an_agent(client)
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True},
        headers={"X-OS-Session-Key": agent_key},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "needs_a_human"
    assert ("set_allow_commit", True) not in session.calls


def test_an_agent_may_still_give_up_a_right_it_holds(client):
    session, agent_key = _handed_to_an_agent(client)
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": False},
        headers={"X-OS-Session-Key": agent_key},
    )
    assert response.status_code == 200
    assert ("set_allow_commit", False) in session.calls


def test_the_human_who_handed_it_over_still_grants(client):
    session, _agent_key = _handed_to_an_agent(client)
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True},
        headers={"X-OS-Session-Key": OWNER_KEY},
    )
    assert response.status_code == 200
    assert ("set_allow_commit", True) in session.calls


def test_the_admin_grants_whoever_holds_the_session(client):
    _session, agent_key = _handed_to_an_agent(client)
    response = client.post(
        "/api/sessions/s1/policy",
        json={"allow_commit": True},
        headers={"X-OS-Session-Key": agent_key, "X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 200


def test_an_agent_cannot_hand_its_session_to_a_human(client):
    """The key that comes back types as a human, and a local human commits
    without asking anyone: the round trip was a grant by another name."""
    session, agent_key = _handed_to_an_agent(client)
    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "human", "label": "browser"}},
        headers={"X-OS-Session-Key": agent_key},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "needs_a_human"
    assert session.owner["kind"] == "agent"


def test_an_agent_may_hand_its_session_to_another_agent(client):
    _session, agent_key = _handed_to_an_agent(client)
    response = client.post(
        "/api/sessions/s1/owner",
        json={"owner": {"kind": "agent", "label": "reviewer"}},
        headers={"X-OS-Session-Key": agent_key},
    )
    assert response.status_code == 200


def test_an_agent_session_cannot_open_with_commit_already_granted(client):
    response = client.post(
        "/api/sessions",
        json={"container": "c", "database": "db", "owner": {"kind": "agent"},
              "allow_commit": True},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "needs_a_human"
    assert "agents may commit" in response.json()["detail"]["recovery"], (
        "the refusal names the switch that would let it through"
    )
    assert not hasattr(client.registry, "open_kwargs"), "nothing may be opened"

    allowed = client.post(
        "/api/sessions",
        json={"container": "c", "database": "db", "owner": {"kind": "agent"},
              "allow_commit": True},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert allowed.status_code == 200


def test_a_presented_key_is_told_what_it_is_worth(client):
    """An agent handed a key checks it once, instead of learning from its
    first command that it was given the wrong one."""
    _session, agent_key = _handed_to_an_agent(client)
    for key, status in ((agent_key, "owner"), (OWNER_KEY, "former_owner"),
                        ("a-key-from-nowhere", "invalid")):
        response = client.get("/api/sessions/s1", headers={"X-OS-Session-Key": key})
        assert response.json()["key_status"] == status, key
    plain = client.get("/api/sessions/s1", headers={"X-OS-Session-Key": ""})
    assert "key_status" not in plain.json()


def test_a_read_only_exec_says_so_to_the_session(client):
    client.post("/api/sessions/s1/exec", json={"code": "1", "read_only": True})
    assert client.registry.session.calls[-1] == ("execute", "1", True)
    client.post("/api/sessions/s1/exec", json={"code": "2"})
    assert client.registry.session.calls[-1] == ("execute", "2")


def test_a_session_that_never_started_says_why(client):
    async def dies(**kwargs):
        raise SessionDead('process ended before the session started: database "nope" does not exist')

    client.registry.open = dies
    response = client.post("/api/sessions", json={"container": "c", "database": "nope"})
    assert response.status_code == 410
    detail = response.json()["detail"]
    assert detail["error"] == "session_did_not_start"
    assert 'database "nope" does not exist' in detail["message"]
    assert detail["recovery"]


# --- journals cost one file, and survive a broken one ------------------------


def _truncate_last_line(path):
    text = path.read_text(encoding="utf-8")
    path.write_text(text + '{"ts": "2026-08-18T09:05:00+00:00", "kind": "res', encoding="utf-8")


def test_a_cut_line_does_not_take_the_journals_down_with_it(tmp_path):
    """A daemon killed mid-write leaves half a line. That used to answer 500
    for the whole list, every closed session's history and every export."""
    _journal_with_records(tmp_path, session_id="abc123")
    broken = _journal_with_records(tmp_path, session_id="def456")
    _truncate_last_line(broken)
    with TestClient(create_app(registry=Registry(journal_root=tmp_path)), base_url=LOCAL) as client:
        listing = client.get("/api/journals")
        assert listing.status_code == 200
        assert {entry["session_id"] for entry in listing.json()} == {"abc123", "def456"}
        history = client.get("/api/sessions/def456/history")
        assert history.status_code == 200
        assert history.json()["history"] == ["env['res.partner'].search_count([])"]
        for fmt in ("markdown", "jsonl"):
            assert client.get("/api/journals/def456", params={"fmt": fmt}).status_code == 200


def test_a_closed_session_is_found_without_reading_the_others(tmp_path, monkeypatch):
    """Two thousand journals were parsed to answer for one; the filename
    already says which file it is."""
    _journal_with_records(tmp_path, session_id="abc123")
    _journal_with_records(tmp_path, session_id="def456")
    opened = []
    original = journal.Journal.iter_records

    def tracking(self):
        opened.append(self.path.name)

        return original(self)

    monkeypatch.setattr(journal.Journal, "iter_records", tracking)
    with TestClient(create_app(registry=Registry(journal_root=tmp_path)), base_url=LOCAL) as client:
        assert client.get("/api/sessions/def456/history").status_code == 200
        assert client.get("/api/journals/def456", params={"fmt": "markdown"}).status_code == 200
    assert opened and all("def456" in name for name in opened), opened


# --- the container switch: agents may commit on this container ----------------


def test_reading_the_switches_needs_no_key(client):
    client.registry.agent_commit.turn_on("mig18")
    response = client.get("/api/agent-commit", headers={"X-OS-Session-Key": ""})
    assert response.status_code == 200
    assert [e["container"] for e in response.json()] == ["mig18"]


def test_turning_a_switch_on_needs_the_admin_key(client):
    response = client.put("/api/agent-commit/mig18")
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "admin_only"
    assert client.registry.agent_commit.is_on("mig18") is False


def test_turning_a_switch_off_needs_the_admin_key(client):
    client.registry.agent_commit.turn_on("mig18")
    response = client.delete("/api/agent-commit/mig18")
    assert response.status_code == 403
    assert client.registry.agent_commit.is_on("mig18") is True


def test_turning_on_reports_the_sessions_it_changed(client):
    response = client.put("/api/agent-commit/mig18", headers={"X-OS-Admin-Key": ADMIN_KEY})
    assert response.status_code == 200
    body = response.json()
    assert body["container"] == "mig18" and body["on"] is True
    assert body["since"] and body["sessions"] == ["s1"]


def test_turning_off_something_never_on_is_fine(client):
    response = client.delete("/api/agent-commit/mig18", headers={"X-OS-Admin-Key": ADMIN_KEY})
    assert response.status_code == 200
    assert response.json() == {"container": "mig18", "on": False, "sessions": []}


def test_a_name_docker_would_not_give_is_refused(client):
    response = client.put("/api/agent-commit/-rf", headers={"X-OS-Admin-Key": ADMIN_KEY})
    assert response.status_code == 422


def test_an_unusable_switch_file_is_reported(client, tmp_path):
    (tmp_path / "agent-commit.json").write_text("{nope")
    for response in (
        client.get("/api/agent-commit"),
        client.put("/api/agent-commit/mig18", headers={"X-OS-Admin-Key": ADMIN_KEY}),
    ):
        assert response.status_code == 500
        assert response.json()["detail"]["error"] == "agent_commit_unusable"
    assert (tmp_path / "agent-commit.json").read_text() == "{nope"


def _containers(monkeypatch, *names):
    async def fake_list():

        return [{"id": n, "name": n, "image": "odoo", "status": "Up"} for n in names]

    monkeypatch.setattr("odoo_sheller.api.discovery.list_containers", fake_list)


def test_the_container_listing_carries_the_switch(client, monkeypatch):
    _containers(monkeypatch, "mig18", "integra19")
    client.registry.agent_commit.turn_on("mig18")
    listed = {c["name"]: c["agent_commit"] for c in client.get("/api/containers").json()}
    assert listed == {"mig18": True, "integra19": False}


def test_an_unusable_switch_file_does_not_hide_the_containers(client, monkeypatch, tmp_path):
    _containers(monkeypatch, "mig18")
    (tmp_path / "agent-commit.json").write_text("{nope")
    response = client.get("/api/containers")
    assert response.status_code == 200
    assert response.json()[0]["agent_commit"] is False


def test_an_agent_may_open_with_commit_where_the_switch_is_on(client):
    client.registry.allows = True
    response = client.post(
        "/api/sessions",
        json={"container": "mig18", "database": "db", "owner": {"kind": "agent"},
              "allow_commit": True},
    )
    assert response.status_code == 200
    # Forwarded as "let the switch decide", never as a grant: the session asks
    # the switch when it is built, so one turned off while the probe and the
    # spawn ran is not outlived by a right taken at the door.
    assert client.registry.open_kwargs["allow_commit"] is None


def test_a_reopen_asks_the_switch_about_the_container_it_reopens(client):
    """With `replace` the container comes from the journal, not the request.
    The gate asked the switch about the request's container — none — and
    refused a reopen the same open without `replace` was allowed."""
    client.registry.allows = {"mig18"}
    client.registry.past_target = {
        "container": "mig18", "database": "db", "odoo_bin": "/odoo-bin",
        "target_kind": "docker",
    }
    response = client.post(
        "/api/sessions",
        json={"replace": "lost1", "owner": {"kind": "agent"}, "allow_commit": True},
    )
    assert response.status_code == 200, response.text
    assert client.registry.open_kwargs["allow_commit"] is None


def test_a_reopen_of_a_remote_session_is_not_let_through_by_a_namesake(client):
    """A card's name is free text and can equal a container's."""
    client.registry.allows = {"mig18"}
    client.registry.past_target = {
        "container": "mig18", "database": "db", "odoo_bin": None, "target_kind": "ssh",
    }
    response = client.post(
        "/api/sessions",
        json={"replace": "lost1", "owner": {"kind": "agent"}, "allow_commit": True},
    )
    assert response.status_code == 403


def test_the_admin_key_still_opens_an_agent_with_commit_granted(client):
    response = client.post(
        "/api/sessions",
        json={"container": "mig18", "database": "db", "owner": {"kind": "agent"},
              "allow_commit": True},
        headers={"X-OS-Admin-Key": ADMIN_KEY},
    )
    assert response.status_code == 200
    assert client.registry.open_kwargs["allow_commit"] is True


def test_the_switch_never_opens_a_card_with_commit(client):
    client.registry.allows = True
    response = client.post(
        "/api/sessions",
        json={"target_id": "ssh-1", "owner": {"kind": "agent"}, "allow_commit": True},
        headers=PAGE,
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "needs_a_human"
    assert not hasattr(client.registry, "open_kwargs")


def test_an_open_without_allow_commit_forwards_none(client):
    client.post("/api/sessions", json={"container": "mig18", "database": "db",
                                       "owner": {"kind": "agent"}})
    assert client.registry.open_kwargs["allow_commit"] is None


def test_help_serves_every_topic_once_with_markers_left_in(client):
    """An HTTP client names its own tools, so it gets the text with `{{exec}}`
    still in it — and the list of what it may put there."""
    from odoo_sheller import guidance, rules

    body = client.get("/api/help", headers={"X-OS-Session-Key": ""}).json()
    assert set(body["topics"]) == set(guidance.HELP) | {f"odoo_{major}" for major in rules.majors()}
    assert "remote" not in body["topics"], "an alias is not a topic"
    assert body["instructions"] == guidance.INSTRUCTIONS
    assert "{{" in body["instructions"]
    assert body["markers"] == list(guidance.MARKERS)
    assert body["topics"]["odoo_17"]["text"] == rules.for_major(17)
    for topic, entry in body["topics"].items():
        assert entry["hash"] == hashlib.sha256(entry["text"].encode()).hexdigest(), topic


def test_help_carries_the_version_health_reports(client):
    assert client.get("/api/help").json()["version"] == client.get("/health").json()["version"]


def test_help_answers_the_same_bytes_every_time(client):
    """A client records the hash as what its agent was told; a hash that moves
    between two calls records nothing."""
    assert client.get("/api/help").content == client.get("/api/help").content


def test_help_answers_one_topic(client):
    from odoo_sheller import guidance

    body = client.get("/api/help/jobs").json()
    assert body == {
        "topic": "jobs",
        "text": guidance.HELP["jobs"],
        "hash": hashlib.sha256(guidance.HELP["jobs"].encode()).hexdigest(),
    }


def test_help_resolves_an_alias(client):
    body = client.get("/api/help/remote").json()
    assert body["topic"] == "remote_server"


def test_help_refuses_an_unknown_topic_with_the_list(client):
    response = client.get("/api/help/nonsense")
    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail["error"] == "no_such_topic"
    assert detail["topic"] == "nonsense"
    assert "odoo_19" in detail["topics"]
    assert "/api/help" in detail["recovery"]


def test_help_carries_the_rules_whatever_an_mcp_server_handed_over(client, monkeypatch):
    """The once-per-major pointer is the MCP server's bookkeeping: /api/help
    has no conversation to remember, so it always answers in full."""
    from odoo_sheller import mcp as server
    from odoo_sheller import rules

    monkeypatch.setattr(server, "_rules_given", set())
    first = client.get("/api/help").json()["topics"]["odoo_17"]["text"]
    server._with_rules({"odoo": "17.0"})
    assert 17 in server._rules_given
    assert client.get("/api/help").json()["topics"]["odoo_17"]["text"] == first == rules.for_major(17)
    assert client.get("/api/help/odoo_17").json()["text"] == first


def test_a_reopen_reads_the_lost_journal_once_and_off_the_loop(client):
    """The gate needs the lost session's container and the open needs the rest
    of its target: one read, handed on, and not on the loop that reads every
    session's frames."""
    client.registry.allows = {"mig18"}
    client.registry.past_target = {
        "container": "mig18", "database": "db", "odoo_bin": "/odoo-bin",
        "target_kind": "docker",
    }
    response = client.post(
        "/api/sessions",
        json={"replace": "lost1", "owner": {"kind": "agent"}, "allow_commit": True},
    )
    assert response.status_code == 200, response.text
    assert client.registry.past_reads == [False]
    assert client.registry.open_kwargs["past_target"] == client.registry.past_target


def _post_open(app, body: dict, hang_up: bool) -> list[dict]:
    """POST /api/sessions straight to the ASGI app, with the caller gone (or
    not) by the time the open finishes — which TestClient cannot play."""
    sent: list[dict] = []
    pending = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]

    async def receive():
        if pending:

            return pending.pop(0)
        if hang_up:

            return {"type": "http.disconnect"}
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/api/sessions",
        "raw_path": b"/api/sessions", "query_string": b"", "root_path": "",
        "headers": [
            (b"host", b"127.0.0.1:8765"), (b"content-type", b"application/json"),
        ],
        "server": ("127.0.0.1", 8765), "client": ("127.0.0.1", 50000),
    }
    asyncio.run(app(scope, receive, send))

    return sent


def test_an_agents_open_its_caller_gave_up_on_is_closed(client):
    """The write key is in the response only. A caller that timed out never
    read it, so the session would run for good with an owner nobody can be."""
    sent = _post_open(
        client.app, {"container": "c", "database": "db", "owner": {"kind": "agent"}},
        hang_up=True,
    )

    assert ("close", 10.0) in client.registry.session.calls or (
        ("kill",) in client.registry.session.calls
    )
    assert "s1" not in client.registry.sessions
    assert not any(m.get("status") == 200 for m in sent), "no key went to a caller that left"


def test_an_agents_open_whose_caller_waited_is_left_open(client):
    sent = _post_open(
        client.app, {"container": "c", "database": "db", "owner": {"kind": "agent"}},
        hang_up=False,
    )

    assert any(m.get("status") == 200 for m in sent)
    assert "s1" in client.registry.sessions


def test_a_humans_open_is_not_closed_when_the_page_goes(client):
    """A reload mid-open drops the connection; the session is still the
    person's to find in the list, and nothing about it was agent-held."""
    _post_open(
        client.app, {"container": "c", "database": "db", "owner": {"kind": "human"}},
        hang_up=True,
    )

    assert "s1" in client.registry.sessions


def test_click_module_runs_the_module_with_its_defaults(client):
    response = client.post("/api/sessions/s1/click_module", json={"module": "my"})
    assert response.status_code == 200
    assert response.json()["clickbot"] == {"module": "my"}
    assert client.registry.session.calls[-1] == ("click_module", "my", None, True, 900.0)


def test_click_module_passes_login_debug_and_timeout(client):
    response = client.post(
        "/api/sessions/s1/click_module",
        json={"module": "my", "login": "demo@example.com", "debug": False, "timeout": 60},
    )
    assert response.status_code == 200
    assert client.registry.session.calls[-1] == (
        "click_module", "my", "demo@example.com", False, 60.0)


def test_click_module_needs_the_owner_key(client):
    response = client.post(
        "/api/sessions/s1/click_module", json={"module": "my"},
        headers={"X-OS-Session-Key": ""},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "not_owner"
    assert client.registry.session.calls == []


@pytest.mark.parametrize("bad", ["", "my module", "my.menu", "../x", "my-module", "my\n"])
def test_click_module_refuses_a_bad_module_name(client, bad):
    response = client.post("/api/sessions/s1/click_module", json={"module": bad})
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_module"
    assert client.registry.session.calls == []


@pytest.mark.parametrize("bad", ["demo\nadmin", "a\x00", "", "x" * 257])
def test_click_module_refuses_a_login_with_a_control_character(client, bad):
    response = client.post(
        "/api/sessions/s1/click_module", json={"module": "my", "login": bad})
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_login"
    assert client.registry.session.calls == []


@pytest.mark.parametrize("timeout", [0, -1, 3601])
def test_click_module_refuses_a_timeout_out_of_range(client, timeout):
    response = client.post(
        "/api/sessions/s1/click_module", json={"module": "my", "timeout": timeout})
    assert response.status_code == 422
    assert client.registry.session.calls == []


# --- psql -------------------------------------------------------------------


@pytest.fixture
def psql_client(tmp_path, monkeypatch):
    async def same_name(container, runner=None):

        return container

    monkeypatch.setattr("odoo_sheller.registry.container_name", same_name)
    registry = Registry(
        journal_root=tmp_path / "journals",
        targets=TargetStore(tmp_path / "targets.json", is_file=lambda path: True),
        agent_commit=AgentCommitStore(tmp_path / "agent-commit.json"),
    )
    app = create_app(registry=registry)
    with TestClient(app, base_url=LOCAL) as test_client:
        test_client.registry = registry
        yield test_client
        registry.sessions.clear()


def _stub_psql(monkeypatch, outcome=None, raises=None):
    calls = []

    async def fake(target, sql, *, read_only, commit, timeout):
        calls.append({"target": target, "read_only": read_only, "commit": commit, "timeout": timeout})
        if raises is not None:
            raise raises

        return {
            "output": "x\n", "error": None, "committed": commit, "rolled_back": not commit,
            "truncated": False, "mode": "read_only" if read_only else "read_write",
            **(outcome or {}),
        }  # fmt: skip

    monkeypatch.setattr("odoo_sheller.psql.run_transaction", fake)

    return calls


TARGET_BODY = {"sql": "select 1", "container": "odoo17", "database": "db"}


def test_psql_runs_and_answers_with_its_journal(psql_client, monkeypatch):
    calls = _stub_psql(monkeypatch)
    response = psql_client.post("/api/psql", json=TARGET_BODY)
    assert response.status_code == 200
    answer = response.json()
    assert answer["output"] == "x\n"
    assert answer["mode"] == "read_only"
    assert answer["journal"].startswith("/api/journals/psql_")
    assert calls[0]["timeout"] == pytest.approx(30, abs=1)
    assert psql_client.get(answer["journal"]).status_code == 200


def test_psql_failed_statement_is_an_ordinary_answer(psql_client, monkeypatch):
    _stub_psql(monkeypatch, outcome={"error": "ERROR:  boom"})
    response = psql_client.post("/api/psql", json=TARGET_BODY)
    assert response.status_code == 200
    assert response.json()["error"] == "ERROR:  boom"


@pytest.mark.parametrize(
    "body",
    [
        {"sql": "select 1"},
        {"sql": "select 1", "container": "odoo17"},
        {"sql": "select 1", "database": "db"},
        {"sql": "select 1", "session_id": "s1", "container": "odoo17", "database": "db"},
        {"sql": "select 1", "session_id": "s1", "database": "db"},
    ],
)
def test_psql_target_must_be_named_one_way(psql_client, monkeypatch, body):
    calls = _stub_psql(monkeypatch)
    response = psql_client.post("/api/psql", json=body)
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_target"
    assert calls == []


def test_psql_takes_a_database_name_that_is_not_ascii(psql_client, monkeypatch):
    calls = _stub_psql(monkeypatch)
    body = {"sql": "select 1", "container": "odoo17", "database": "integra_db_19ś"}
    assert psql_client.post("/api/psql", json=body).status_code == 200
    assert calls[0]["target"].database == "integra_db_19ś"


@pytest.mark.parametrize(
    ("container", "database"),
    [("--privileged", "db"), ("a/b", "db"), ("odoo17", "-c x"), ("odoo17", "a b"), ("odoo17", "")],
)
def test_psql_names_are_checked(psql_client, monkeypatch, container, database):
    calls = _stub_psql(monkeypatch)
    response = psql_client.post(
        "/api/psql", json={"sql": "select 1", "container": container, "database": database}
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "invalid_container"
    assert calls == []


def test_psql_timeout_over_the_ceiling_is_422(psql_client, monkeypatch):
    _stub_psql(monkeypatch)
    assert psql_client.post("/api/psql", json={**TARGET_BODY, "timeout": 36}).status_code == 422


def test_psql_sql_over_the_limit_is_422(psql_client, monkeypatch):
    _stub_psql(monkeypatch)
    body = {**TARGET_BODY, "sql": "x" * (1024 * 1024 + 1)}
    assert psql_client.post("/api/psql", json=body).status_code == 422


def test_psql_unknown_session_is_404(psql_client, monkeypatch):
    _stub_psql(monkeypatch)
    response = psql_client.post("/api/psql", json={"sql": "select 1", "session_id": "nope"})
    assert response.status_code == 404


def test_psql_local_session_names_the_target_while_busy(psql_client, monkeypatch):
    calls = _stub_psql(monkeypatch)
    session = FakeSession()
    session.state = SessionState.BUSY
    session.target = Target(kind=DOCKER, container="odoo17", database="db")
    psql_client.registry.sessions["s1"] = session
    response = psql_client.post("/api/psql", json={"sql": "select 1", "session_id": "s1"})
    assert response.status_code == 200
    assert calls[0]["target"].container == "odoo17"
    assert session.state == SessionState.BUSY
    assert session.calls == []


@pytest.mark.parametrize(
    "target",
    [
        Target(kind=ODOOSH, build="12345", host="x.odoo.com"),
        Target(kind=SSH_KIND, label="odoo17", container="odoo17", database="db"),
    ],
)
def test_psql_remote_session_is_refused(psql_client, monkeypatch, target):
    calls = _stub_psql(monkeypatch)
    session = FakeSession()
    session.target = target
    psql_client.registry.sessions["s1"] = session
    response = psql_client.post("/api/psql", json={"sql": "select 1", "session_id": "s1"})
    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "psql_not_available"
    assert calls == []


def test_psql_refused_sql_names_the_word(psql_client, monkeypatch):
    _stub_psql(monkeypatch)
    response = psql_client.post("/api/psql", json={**TARGET_BODY, "sql": "commit"})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["error"] == "psql_refused"
    assert detail["word"] == "commit"
    assert detail["journal"].startswith("/api/journals/psql_")


def test_psql_commit_without_the_switch_says_who_can_change_it(psql_client, monkeypatch):
    _stub_psql(monkeypatch)
    response = psql_client.post("/api/psql", json={**TARGET_BODY, "commit": True})
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["error"] == "commit_not_allowed"
    assert "agents may commit" in detail["recovery"]
    # Nothing ran: an agent must not report a result it never received.
    assert "did not run" in detail["recovery"]
    assert "rolls back" not in detail["recovery"]


@pytest.mark.parametrize(
    ("raises", "status", "error"),
    [
        (PsqlTargetGone("no such container"), 404, "not_found"),
        (PsqlUnavailable("psql"), 503, "psql_unavailable"),
        (PsqlTimedOut(None, "partial"), 504, "psql_timeout"),
    ],
)
def test_psql_driver_failures_map_to_http(psql_client, monkeypatch, raises, status, error):
    _stub_psql(monkeypatch, raises=raises)
    response = psql_client.post("/api/psql", json=TARGET_BODY)
    assert response.status_code == status
    assert response.json()["detail"]["error"] == error


def test_psql_unavailable_names_what_is_missing(psql_client, monkeypatch):
    _stub_psql(monkeypatch, raises=PsqlUnavailable("psql"))
    detail = psql_client.post("/api/psql", json=TARGET_BODY).json()["detail"]
    assert detail["missing"] == "psql"


def test_psql_timeout_says_what_is_known_about_the_commit(psql_client, monkeypatch):
    _stub_psql(monkeypatch, raises=PsqlTimedOut(None, "partial"))
    detail = psql_client.post("/api/psql", json=TARGET_BODY).json()["detail"]
    assert detail["committed"] is None
    assert detail["journal"].startswith("/api/journals/psql_")


def test_psql_busy_is_409(psql_client, monkeypatch):
    _stub_psql(monkeypatch)
    psql_client.registry._psql_running.add("odoo17")
    response = psql_client.post("/api/psql", json=TARGET_BODY)
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "psql_busy"


def test_the_guard_covers_the_psql_route(psql_client, monkeypatch):
    calls = _stub_psql(monkeypatch)
    response = psql_client.post(
        "/api/psql", json=TARGET_BODY, headers={"Origin": "http://evil.example.com"}
    )
    assert response.status_code == 403
    assert calls == []


def test_every_psql_failure_has_an_answer():
    """The route looks a failure up by its exact type: a new one must be listed."""
    assert set(PsqlError.__subclasses__()) == set(PSQL_STATUS)
