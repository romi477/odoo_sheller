"""One live session: the state machine over a bootstrap process."""

import asyncio
import contextlib
import logging
import re
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace
from enum import Enum

from odoo_sheller import js_tests
from odoo_sheller.journal import Journal
from odoo_sheller.protocol import (
    ProtocolError,
    click_module_frame,
    close_frame,
    commit_frame,
    decode_frame,
    encode_frame,
    exec_frame,
    rollback_frame,
    run_test_frame,
    spec_of,
)
from odoo_sheller.rules import major_of
from odoo_sheller.transport import DOCKER, PRODUCTION, Target, send_signal

logger = logging.getLogger(__name__)


class SessionState(str, Enum):
    STARTING = "starting"
    READY = "ready"
    BUSY = "busy"
    CLOSED = "closed"
    DEAD = "dead"


def _journal_fields(frame: dict) -> dict:
    """Drop the wire type — the journal record already carries its own `kind`."""

    return {key: value for key, value in frame.items() if key != "t"}


class _StderrWindow:
    """Lines Odoo logged while one command ran.

    The session's own `_stderr` is a short rolling tail, so an index into it
    is meaningless once a noisy run has wrapped it. This collects the run's
    own lines as they arrive, keeping the tail if there are too many — and
    knows the difference between "exactly at the ceiling" and "over it".
    """

    def __init__(self, limit: int):
        self.lines: deque[str] = deque(maxlen=limit)
        self.total = 0

    def append(self, line: str) -> None:
        self.lines.append(line)
        self.total += 1

    @property
    def truncated(self) -> bool:

        return self.total > len(self.lines)


class SessionBusy(Exception):
    """A command is already running in this session."""


class SessionNotReady(Exception):
    """The session has not reported hello yet."""


class SessionDead(Exception):
    """The container-side process is gone."""


class CommitNotAllowed(Exception):
    """This session was opened without the right to write to the database."""


class CommitForbidden(CommitNotAllowed):
    """A write that will never be allowed to *this* caller, not one awaiting a grant.

    Subclasses CommitNotAllowed so every existing caller keeps refusing; the
    difference is that there is nothing to ask for. Raised for an agent on a
    production instance, by both `commit` and the attempt to grant it the
    right: only a human writes to production, and only by granting it.
    """


class RunParamsUnsupported(Exception):
    """This Odoo's test tags carry no parameters: 15 has none before 16."""


class ProductionConfirmation(CommitNotAllowed):
    """The right to write to production was asked for without naming it.

    The name is typed by a person in the UI and checked here, so the right
    cannot be given by a click that was meant for something else.
    """


HUMAN_OWNER = {"kind": "human", "label": "browser"}

# Per-run stderr ceiling. The session-wide `_stderr` tail is far too short for
# a whole test class, but an uncapped collector would grow without limit on a
# long run. The journal keeps every line either way.
RUN_STDERR_LIMIT = 20000
# A failed Hoot test's reasons are one log record over many lines: the failed
# assertions first, then the stack Odoo appends to a console error. The head
# is what an agent acts on, so it is the head that is kept.
HOOT_REASON_CHARS = 800
# Reasons for this many failed tests; past it a failure is its id alone, and
# the journal has every line. Together they bound what lands in an agent's
# context at about what a class's log tail costs twice over.
HOOT_REASONS = 10
# A command's own log, bounded so one noisy exec cannot carry a session's
# worth of lines into every response. The journal keeps all of it.
EXEC_STDERR_LIMIT = 2000
# What stands in the log for a line too long for the pipe's reader to hold.
STDERR_TOO_LONG = b"[odoo-sheller: a log line was too long to read and was dropped]\n"
# The stderr reader is its own task: lines already in the pipe when the result
# frame lands have not necessarily been appended yet. Yielding briefly keeps
# the tail of a run's output from being cut at an arbitrary point — the same
# reason `_read_frames` drains stderr before declaring the process dead.
STDERR_DRAIN = 0.05

# What Odoo's test result logs around each test, identical in 15 through 20
# (`odoo/tests/result.py`, `runner.py` in 15): `Starting X ...` from
# startTest, `FAIL: X` / `ERROR: X` from logError, `skipped X : why` from
# addSkip. The logger is the test's own module, which always sits under an
# addon's `tests` package — anchoring on it keeps an unrelated `ERROR:` out
# of the counts. What follows the message is perf_info, empty or `- - -`.
_TEST_LOGGER = r" odoo\.addons\.\S+\.tests(?:\.\S+)?: "
# A fixture that fails outside any test — setUpClass, setUpModule and their
# teardowns — is reported through an `_ErrorHolder`, and the result logs
# under the holder's module, not the test's: `odoo.tests.suite` from 16,
# `unittest.suite` in 15. Those two loggers say nothing else, but the
# description is pinned to the fixture shape anyway.
_SUITE_LOGGER = r" (?:odoo\.tests|unittest)\.suite: "
_FIXTURE = r"((?:setUp|tearDown)(?:Class|Module) \([\w.]+\))"
# perf_info on a one-line message: `- - -`, `- - - -`, or a query count and
# two timings, sometimes followed by a cursor mode.
_PERF = r"(?: - - -(?: -)?| \d+ \d+\.\d+ \d+\.\d+(?: \S+)?)?\s*$"
_TEST_LINES = (
    ("start", re.compile(_TEST_LOGGER + r"Starting (.+?) \.\.\.(?:\s|$)")),
    ("failure", re.compile(_TEST_LOGGER + r"FAIL: (.+?)" + _PERF)),
    ("error", re.compile(_TEST_LOGGER + r"ERROR: (.+?)" + _PERF)),
    ("skip", re.compile(_TEST_LOGGER + r"skipped (.+?) : ")),
    ("failure", re.compile(_SUITE_LOGGER + r"FAIL: " + _FIXTURE + _PERF)),
    ("error", re.compile(_SUITE_LOGGER + r"ERROR: " + _FIXTURE + _PERF)),
    ("skip", re.compile(_SUITE_LOGGER + r"skipped " + _FIXTURE + r" : ")),
)
_PROGRESS_COUNTER = {
    "start": "started", "failure": "failures", "error": "errors", "skip": "skipped",
}


# How unittest names a fixture that failed outside any test. A class:
# `setUpClass (odoo.addons.sale.tests.test_sale_order.TestBroken)`. A test
# file: `setUpModule (odoo.addons.sale.tests.test_sale_order)` — whose last
# part is a file, not a class, and no test tag can name a file.
_CLASS_FIXTURE = re.compile(r"^(?:setUp|tearDown)Class \((?:[\w.]+\.)?(\w+)\)$")
_MODULE_FIXTURE = re.compile(r"^(?:setUp|tearDown)Module \([\w.]+\)$")
# `Subtest TestX.test_y (n=2)`: the method is what can be run again.
_SUBTEST = re.compile(r"^Subtest (\w+\.\w+) ")


def rerun_spec(module: str, description: str) -> str:
    """What os_run_test takes to run this failure again.

    Odoo names a test `Class.method`; the module is the run's own, since a
    run only ever loads one module's tests. A failed subtest is rerun as its
    method, a class that failed to set up as the class, and a test file that
    failed to set up as the whole module — the narrowest thing a tag can
    name that still holds it. Anything else is returned as Odoo said it
    rather than guessed at.
    """
    subtest = _SUBTEST.match(description)
    if subtest:

        return f"{module}.{subtest.group(1)}"
    fixture = _CLASS_FIXTURE.match(description)
    if fixture:

        return f"{module}.{fixture.group(1)}"
    if _MODULE_FIXTURE.match(description):

        return module
    if re.fullmatch(r"\w+\.\w+", description):

        return f"{module}.{description}"

    return description


def parse_test_line(line: str) -> tuple[str, str] | None:
    """`(kind, test description)` if Odoo logged this about a test, else None."""
    for kind, pattern in _TEST_LINES:
        match = pattern.search(line)
        if match:

            return kind, match.group(1)

    return None


# What Hoot logs through the browser test that runs it (18+). Hoot runs
# inside one Python test, so `tests_run` says 1 however many ran in the
# browser: these lines are the only record of what did. Shapes from
# web/static/lib/hoot/core/runner.js — a failed test is `Test "<id>" failed:`
# with its reasons on the lines after, and the run ends on `Passed N tests`
# or `Failed N tests (M passed`. The quotes are hoot_utils.js's `stringify`:
# double, unless the name has one — then single, and backticks if it has both.
_HOOT_NAME = r"""(?P<q>["'`])(?P<name>.+)(?P=q)"""
_HOOT_LINES = (
    ("running", re.compile(r"\[HOOT\] Running test " + _HOOT_NAME + r"\s*$")),
    ("failed", re.compile(r"\[HOOT\] Test " + _HOOT_NAME + r" failed:\s*$")),
    ("passed_all", re.compile(r"\[HOOT\] Passed (\d+) tests \(")),
    ("failed_some", re.compile(r"\[HOOT\] Failed (\d+) tests \((\d+) passed")),
    # A filter id with no test or suite behind it, dropped before the run.
    # Logged without the prefix: the logger is still at its default level.
    ("dropped", re.compile(r'Test runner did not find job with ID "(?P<name>-?[0-9a-f]+)"')),
)


# Where Odoo's log starts a new record: `2026-10-14 21:22:19,878 `. A line
# without it continues the record before.
_LOG_RECORD = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} ")


def hoot_hash(text: str) -> str:
    """The id Odoo hands Hoot for a filter: `_generate_hash` in
    web/tests/test_js.py, Hoot's own `generateHash` over a job's full name."""
    value = 0
    for char in text:
        value = ((value << 5) - value + ord(char)) & 0xFFFFFFFF

    return f"{value:08x}"


def hoot_filters(params: str) -> dict[str, str]:
    """What params include, by the id Odoo puts in Hoot's URL for each.

    `_get_filters` in web/tests/test_js.py: split before an `@`, strip, and a
    leading `-` excludes. An excluded id Hoot does not know narrows nothing,
    so only the included ones are kept.
    """
    included = {}
    for part in re.split(r",(?=-?@)", params):
        part = part.strip()
        if part and not part.startswith("-"):
            included[hoot_hash(part)] = part

    return included


def parse_hoot_line(line: str) -> tuple[str, object] | None:
    """`(kind, value)` if Hoot logged this about a test or the run, else None.

    `running` and `failed` carry the test's id — `@module/suite/name`, what
    Hoot's own filter takes back — and `summary` the run's counts.
    """
    for kind, pattern in _HOOT_LINES:
        match = pattern.search(line)
        if match is None:
            continue
        if kind == "passed_all":

            return "summary", {"passed": int(match.group(1)), "failed": 0}
        if kind == "failed_some":

            return "summary", {"passed": int(match.group(2)), "failed": int(match.group(1))}

        return kind, match.group("name")

    return None


class Session:
    def __init__(
        self,
        session_id,
        target: Target,
        process,
        journal: Journal,
        on_event=None,
        owner: dict | None = None,
        allow_commit: bool | None = None,
        client_token: str | None = None,
        autoclose: bool = False,
        container_switch: Callable[[], bool] | None = None,
    ):
        self.id = session_id
        self.target = target
        self.process = process
        self.journal = journal
        # Opaque, chosen by whoever asked for the session. Container and
        # database do not identify one: an agent may open the same target while
        # a browser is opening its own, and both need to know which is theirs.
        self.client_token = client_token
        self.owner = dict(owner or HUMAN_OWNER)
        # Whether a human has switched this session's container on for every
        # agent (`agent_commit.py`). The registry passes one for a local
        # container only; asked each time, so a switch flipped later is seen.
        self._container_switch = container_switch or (lambda: False)
        # Docker's name for the container, which is what a switch is keyed by.
        # The registry sets it; None for a remote target, which no switch reaches.
        self.container_name: str | None = None
        # `allow_commit: false` at open is a caller saying it does not want the
        # right — the migration runner's read-only source side. The switch
        # honours that for the session's life; a handover starts afresh.
        self.opted_out = allow_commit is False
        # Where the right came from: "container" (the switch), "session" (a
        # grant made in this session), None (no right, or a local human, who
        # needs none). An agent tells a standing grant from a one-off by it.
        self.commit_grant: str | None = None
        if allow_commit is None:
            self.allow_commit = self._starts_with_commit()
        else:
            self.allow_commit = allow_commit
        if target.stage == PRODUCTION:
            self.allow_commit = False
        if self.allow_commit and not self._needs_no_grant():
            self.commit_grant = "container" if self._switch_covers() else "session"
        # Held by whoever may execute code here. Rotated on every transfer, so a
        # previous owner's key stops working the moment ownership moves.
        self.write_key = secrets.token_urlsafe(24)
        # Keys of previous owners. None of them can type any more.
        self.former_keys: set[str] = set()
        # Those among them whose holder gave the session away: they keep the
        # right to end it or to take it back. A key taken from keeps nothing.
        self._given_keys: set[str] = set()
        # Who each key was issued to, current and former. Granting commit, or
        # handing a session to a human, is a human's act: an agent holding its
        # own key must not be able to do either and so lift its own gate.
        self._key_kinds: dict[str, str | None] = {self.write_key: self.owner.get("kind")}
        self.hello: dict | None = None
        # Whether a browser suite can run here: known from hello on, None before.
        self.js_tests: dict | None = None
        self.pending_commands = 0
        self.inherited_pending = 0
        self._state = SessionState.STARTING
        self._closing = False
        self._on_event = on_event
        self._next_id = 0
        self._waiter: asyncio.Future | None = None
        self._waiter_id: int | None = None
        # Set when a command outlives its ceiling. The command keeps running in
        # the container (SIGINT is a request, not a guarantee), so the session
        # stays BUSY until its result frame finally arrives. Going READY here
        # would let a second command queue up behind the first one in the pipe.
        self._abandoned_id: int | None = None
        # The frame type of that command, so its late result is accounted for
        # the way an answer in time would have been: an exec is pending work,
        # a commit or rollback that finally finished ends the transaction.
        self._abandoned_kind: str | None = None
        # What is holding BUSY (`exec`, `run_test`, …). None when not busy.
        # A timeout leaves the session BUSY, so this stays set until the result.
        self._activity: str | None = None
        # How far the running test has got, read off Odoo's own log lines.
        # None unless a run_test holds BUSY — see `parse_test_line`.
        self._test_progress: dict | None = None
        # What failed in the running test, as specs to run again. A whole
        # module's log is thousands of lines; this is the part an agent acts on.
        self._test_failed: list[dict] = []
        # What Hoot reported during the current run; None until it says anything.
        # The test run in flight: its stderr window and what it discarded.
        # It outlives `run_test` when the run blows its ceiling.
        self._run: dict | None = None
        self._hoot: dict | None = None
        # What this run's params include, by Hoot id, and whether the run was
        # already stopped for one Hoot did not know.
        self._hoot_filters: dict[str, str] = {}
        self._hoot_stopping = False
        self._stop_task: asyncio.Task | None = None
        # The failed Hoot test whose reasons are being read, and the lines so far.
        self._hoot_reason_for: str | None = None
        self._hoot_reason: list[str] = []
        self._test_module: str | None = None
        self._hello_waiter: asyncio.Future = asyncio.get_running_loop().create_future()
        self._stderr: deque[str] = deque(maxlen=2000)
        # A session opened to run one test and then get out of the way. It
        # announces itself finished once the run has really settled, and the
        # registry closes it — see `_maybe_autoclose`.
        self.autoclose = autoclose
        self._ran_test = False
        self._autoclose_announced = False
        # Live windows, one per in-flight run_test — see `_StderrWindow`.
        self._stderr_collectors: list[_StderrWindow] = []
        self._reader = asyncio.create_task(self._read_frames())
        self._stderr_reader = asyncio.create_task(self._read_stderr())

    @property
    def state(self) -> SessionState:

        return self._state

    def stderr_tail(self, limit: int = 200) -> list[str]:
        if limit <= 0:
            # `[-0:]` is the whole list, not none of it.

            return []

        return list(self._stderr)[-limit:]

    def describe(self) -> dict:

        return {
            "id": self.id,
            "state": self._state.value,
            # The identity slot: a container name locally, a build id on
            # odoo.sh. Kept under this key so every existing reader — the UI,
            # the journal, the MCP tools — keeps working.
            "container": self.target.name,
            "database": self.target.database,
            # A local container has neither, and a reader that only knows
            # about containers keeps working because the slot above is shared.
            "kind": self.target.kind,
            "host": self.target.host,
            "stage": self.target.stage,
            # The card a remote session came from; None for a container.
            "target_id": self.target.card_id,
            "odoo": (self.hello or {}).get("odoo"),
            "python": (self.hello or {}).get("python"),
            "pending_commands": self.pending_commands,
            # How many of those were run by a previous owner.
            "inherited_pending": self.inherited_pending,
            "owner": dict(self.owner),
            "allow_commit": self.allow_commit,
            "commit_grant": self.commit_grant,
            "client_token": self.client_token,
            "activity": self._activity,
            "test_progress": dict(self._test_progress) if self._test_progress else None,
            "js_tests": dict(self.js_tests) if self.js_tests else None,
            # Odoo's clickbot needs a browser and not Hoot's runner, so it
            # runs where `js_tests` cannot: os_click_module.
            "clickbot": js_tests.clickbot_capability(self.hello) if self.hello else None,
        }

    def _js_tests(self) -> dict:
        """Computed once, from what the bootstrap already found; never raises."""
        try:
            described = js_tests.capability(self.hello)
        except Exception as exc:  # noqa: BLE001
            logger.warning("session %s: browser suite check failed: %s", self.id, exc)

            return {"runner": None, "available": False, "reason": "probe_failed", "tested": None}
        if described["reason"] == "probe_failed":
            logger.warning(
                "session %s: browser suite check failed: %s", self.id, (self.hello or {}).get("js")
            )

        return described

    # -- lifecycle -------------------------------------------------------

    async def start(self, timeout: float = 90.0) -> dict:
        try:
            self.hello = await asyncio.wait_for(self._hello_waiter, timeout)
        except TimeoutError:
            self._die(f"no hello frame within {timeout:.0f}s")
            await self._stop_process()
            raise SessionDead("session did not start: " + self._stderr_text()) from None
        if self._closing or self._state in (SessionState.CLOSED, SessionState.DEAD):
            raise SessionDead("session is closed")
        if not self.target.database and self.hello.get("db"):
            # A server card may leave the database to the server's config. The
            # shell knows which one it opened; until hello nothing did, and a
            # session that cannot say what it is writing to is not one to
            # commit in blind.
            self.target = replace(self.target, database=self.hello["db"])
        self.js_tests = self._js_tests()
        self._set_state(SessionState.READY)
        self.journal.write(
            "session_open",
            owner=dict(self.owner),
            allow_commit=self.allow_commit,
            commit_grant=self.commit_grant,
            container=self.target.name,
            database=self.target.database,
            odoo_bin=self.target.odoo_bin,
            config=self.target.config,
            # `kind` is the record's own type, so the target's goes under its
            # own name. Without it a journal cannot say whether reopening the
            # same target is even a thing a caller may do.
            target_kind=self.target.kind,
            host=self.target.host,
            odoo=self.hello.get("odoo"),
            python=self.hello.get("python"),
            pid=self.hello.get("pid"),
        )

        return self.hello

    async def close(self, timeout: float = 10.0) -> None:
        if self._state in (SessionState.CLOSED, SessionState.DEAD):
            # A dead session's log reader may have written after it died.
            self.journal.close()

            return
        self._closing = True
        self._fail_pending_waiters("session is closed")
        await asyncio.sleep(0)
        with contextlib.suppress(Exception):
            await self._request(close_frame(self._take_id()), timeout)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.process.wait(), timeout)
        if self.process.returncode is None:
            await self.kill()

            return
        self._set_state(SessionState.CLOSED)
        self.journal.write("session_close")
        self._cancel_readers()
        self.journal.close()

    async def kill(self) -> None:
        self._closing = True
        was_dead = self._state is SessionState.DEAD
        was_over = was_dead or self._state is SessionState.CLOSED
        self._fail_pending_waiters("session is closed")
        pid = (self.hello or {}).get("pid")
        # The pid of a process that is gone: by now the container may have handed
        # it to another one, an Odoo worker or the server itself.
        if pid and not was_over:
            with contextlib.suppress(Exception):
                await send_signal(self.target, pid, "KILL")
        with contextlib.suppress(ProcessLookupError):
            self.process.kill()
        with contextlib.suppress(Exception):
            await self.process.wait()
        if not was_dead:  # a dead session keeps its cause of death
            self._set_state(SessionState.CLOSED)
            self.journal.write("session_close", killed=True)
        self._cancel_readers()
        self.journal.close()

    def transfer_owner(self, owner: dict, given: bool = True) -> str:
        """Hand the session to someone else and return the new write key.

        The process, its namespace and the open transaction all survive: that is
        the point of a handover. Only the right to type into it moves.

        `given` says the owner is handing it over. False when somebody else is
        taking it, and then the owner's key keeps no right to it.
        """
        previous = dict(self.owner)
        self.owner = dict(owner)
        # Whatever is pending now belongs to whoever is leaving. A commit by
        # the new owner would write it too, so the count is kept rather than
        # left to be noticed: os_commit refuses on it once, and the UI can say
        # whose work is in the transaction.
        self.inherited_pending = self.pending_commands
        self.former_keys.add(self.write_key)
        if given:
            self._given_keys.add(self.write_key)
        self.write_key = secrets.token_urlsafe(24)
        self._key_kinds[self.write_key] = self.owner.get("kind")
        # A grant does not travel either way: the new owner starts where
        # anyone of their kind starts on this target. That used to be "a human
        # may", full stop — and on a remote instance a session handed to an
        # agent and taken back came home able to commit, with no grant ever
        # made, while on production it claimed a right nothing would honour.
        self.opted_out = False
        self.allow_commit = self._starts_with_commit()
        self.commit_grant = "container" if self.allow_commit and self._switch_covers() else None
        self.journal.write(
            "owner_changed",
            **{"from": previous, "to": dict(self.owner),
               "pending_commands": self.pending_commands},
        )
        self._emit({"kind": "owner", "owner": dict(self.owner), "session": self.id})

        return self.write_key

    def _starts_with_commit(self) -> bool:
        """Whether the current owner holds the right without being granted it.

        A human drives the UI and confirms every commit there; an agent has
        to be granted the right explicitly. On a remote instance neither
        applies: being the owner is enough locally, and is not enough on
        someone's own Odoo, so a human starts without the right there too —
        and on production a human holds it only once they have granted it.
        An agent on a local container a human switched on holds it too: the
        switch is that grant, made ahead of time.
        """

        return self._needs_no_grant() or self._switch_covers()

    def _needs_no_grant(self) -> bool:
        """A local human: they confirm each commit in the UI instead."""

        return (
            self.owner.get("kind") == "human"
            and not self.target.is_remote
            and self.target.stage != PRODUCTION
        )

    def _switch_covers(self) -> bool:
        """Whether the container switch gives this session the right.

        An agent's, on a local container, never on production, and not one
        that opted out at open. Matched by target kind before anything else: a
        server card's name is free text and can equal a container's.
        """

        return (
            self.owner.get("kind") == "agent"
            and self.target.kind == DOCKER
            and self.target.stage != PRODUCTION
            and not self.opted_out
            and self._container_switch()
        )

    def apply_container_switch(self, on: bool) -> bool:
        """Follow the container switch at once; whether the right changed.

        On grants every agent session the switch covers, one whose right was
        taken away by hand included: turning it on is a fresh act. Off takes
        the right from every agent session on the container, whatever gave it
        — a human's grant in that session too — so that off leaves no agent
        able to commit there. A commit already past the check finishes.
        """
        if on:
            if self.allow_commit or not self._switch_covers():

                return False
            self.allow_commit = True
            self.commit_grant = "container"
        else:
            if not self.allow_commit or self.owner.get("kind") == "human":

                return False
            self.allow_commit = False
            self.commit_grant = None
        self.journal.write(
            "policy_changed",
            allow_commit=self.allow_commit,
            reason="container switch on" if on else "container switch off",
        )
        self._emit_policy()

        return True

    def _emit_policy(self) -> None:
        self._emit({
            "kind": "policy",
            "allow_commit": self.allow_commit,
            "commit_grant": self.commit_grant,
            "session": self.id,
        })

    def held_by_human(self, key: str | None) -> bool:
        """`held_by`, for a key that was issued to a human.

        What separates "the agent this session was handed to" from "the human
        who handed it over": both hold a key that `held_by` accepts, and only
        one of them may grant commit or give the session to a human.
        """

        return self.held_by(key) and self._key_kinds.get(key) == "human"

    def key_status(self, key: str | None) -> str:
        """What a presented key is worth here, without saying whose it is."""
        if key and key == self.write_key:

            return "owner"
        if key and key in self.former_keys:

            return "former_owner"

        return "invalid"

    def set_allow_commit(self, allowed: bool, confirm: str | None = None) -> None:
        fields: dict = {"allow_commit": allowed}
        if allowed and self.target.stage == PRODUCTION:
            # Production is written to by a human who says so, once, and by
            # nobody else. An agent that holds the session cannot be granted
            # the right whoever asks: the work is handed back first.
            if self.owner.get("kind") != "human":
                raise CommitForbidden(self._production_refusal())
            if confirm != self.target.name:
                raise ProductionConfirmation(
                    "writing to production has to be confirmed by typing its "
                    f"name, {self.target.name!r}"
                )
            fields.update(stage=PRODUCTION, confirmed=confirm)
        self.allow_commit = allowed
        self.commit_grant = "session" if allowed and not self._needs_no_grant() else None
        self.journal.write("policy_changed", **fields)
        self._emit_policy()

    def _spend_production_grant(self, reason: str) -> None:
        """Take a production grant back: it is for one commit, not a session.

        Called when a commit is *attempted*, not only when it succeeds — after
        a timeout nobody knows whether the write happened, and the next one is
        another decision — and when the transaction it was given for ends.
        """
        if self.target.stage == PRODUCTION and self.allow_commit:
            self.allow_commit = False
            self.commit_grant = None
            self.journal.write(
                "policy_changed", allow_commit=False, stage=PRODUCTION, reason=reason
            )
            self._emit_policy()

    def _production_refusal(self) -> str:

        return (
            f"this session runs on production ({self.target.name} at "
            f"{self.target.host}); only a human commits there, once they have "
            "granted it — an agent never does. Rollback is not refused"
        )

    def _may_commit(self) -> bool:
        """Whether a commit may even be attempted.

        Locally a human owner confirms in the UI, so the flag is an agent
        gate. On a remote instance that reasoning does not carry: the flag
        gates everyone, and on production an agent is refused outright, however
        the flag stands.
        """
        if self.target.stage == PRODUCTION and self.owner.get("kind") != "human":
            raise CommitForbidden(self._production_refusal())
        if self.owner.get("kind") == "human" and not self.target.is_remote:

            return True

        return bool(self.allow_commit)

    async def interrupt(self) -> None:
        if self._state in (SessionState.DEAD, SessionState.CLOSED):
            # Its pid may belong to another process by now.
            raise SessionDead(f"session is {self._state.value}")
        pid = (self.hello or {}).get("pid")
        if not pid:
            raise SessionNotReady("no pid yet")
        await send_signal(self.target, pid, "INT")
        self.journal.write("interrupt", actor=dict(self.owner))

    # -- commands --------------------------------------------------------

    async def execute(
        self, code: str, timeout: float = 300.0, read_only: bool = False
    ) -> dict:
        """Run code; `read_only` is the caller's word that it writes nothing.

        Such a command is journalled like any other, flagged, and not counted
        as pending work: a source read from os_source is not something a
        handover should warn about, nor a test run report as discarded.
        """
        self._ensure_acceptable("exec")
        request_id = self._take_id()
        flags = {"read_only": True} if read_only else {}
        self.journal.write(
            "exec", id=request_id, code=code, actor=dict(self.owner), **flags
        )
        # Collected the same way as for a test run: the lines are on the
        # journal either way, but a caller that is not handed them concludes
        # there was no log — and writes a logging handler of its own.
        window = _StderrWindow(EXEC_STDERR_LIMIT)
        self._stderr_collectors.append(window)
        try:
            # `docker exec` relays stdout and stderr on their own, so a line
            # Odoo logged before answering can reach us after the answer, with
            # nothing collected yet to say it is coming. Only a read
            # (os_source) skips the wait: it logs nothing anyone asked for.
            result = await self._request(
                exec_frame(request_id, code), timeout,
                account="read" if read_only else "exec",
                drain=lambda: bool(window.total) or not read_only,
            )
        finally:
            self._stderr_collectors.remove(window)
        result = {
            **result,
            "stderr": list(window.lines),
            "stderr_truncated": window.truncated,
        }
        self.journal.write("result", **_journal_fields(result))
        if not read_only:
            self.pending_commands += 1

        return result

    async def run_test(
        self,
        module: str,
        test_class: str | None = None,
        test_method: str | None = None,
        timeout: float = 300.0,
        params: str | None = None,
    ) -> dict:
        self._ensure_acceptable("run_test")
        major = major_of((self.hello or {}).get("odoo"))
        if params and major is not None and major < 16:
            # 15's selector has no `[...]`: it logs `Invalid tag`, selects
            # nothing, and the run reports success over zero tests.
            raise RunParamsUnsupported(
                f"Odoo {self.hello.get('odoo')} test tags take no params; they arrived in 16"
            )

        return await self._run_activity(
            lambda request_id: run_test_frame(request_id, module, test_class, test_method, params),
            {"module": module, "test_class": test_class, "test_method": test_method,
             "params": params},
            spec_of(module, test_class, test_method, params),
            module,
            params,
            # A browser suite asked for: Odoo skipping it is not a pass.
            bool(params) or spec_of(module, test_class, test_method) == js_tests.HOOT_TEST,
            timeout,
        )

    async def click_module(
        self,
        module: str,
        login: str | None = None,
        debug: bool = True,
        timeout: float = 900.0,
    ) -> dict:
        """Odoo's clickbot over one module's menus: a run, booked as one."""
        self._ensure_acceptable("run_test")

        return await self._run_activity(
            lambda request_id: click_module_frame(request_id, module, login, debug, timeout),
            {"module": module, "test_class": None, "test_method": None, "params": None,
             "clickbot": {"login": login, "debug": debug}},
            f"clickbot:{module}",
            module,
            None,
            # Its skip is read off its own counts, in `_run_result`.
            False,
            timeout,
        )

    async def _run_activity(
        self, frame_for, journalled, spec, module, params, browser, timeout,
    ) -> dict:
        # Odoo's own run_tests() rolls back env.cr if it holds an open
        # transaction before testing (odoo/tests/shell.py) — silently, unless
        # we say so here. Whatever was pending is gone either way.
        discarded_pending = self.pending_commands > 0
        self.pending_commands = 0
        self.inherited_pending = 0
        request_id = self._take_id()
        self.journal.write("run_test", id=request_id, **journalled, actor=dict(self.owner))
        self._ran_test = True
        window = _StderrWindow(RUN_STDERR_LIMIT)
        self._stderr_collectors.append(window)
        # Cleared with `_activity`, when the session leaves BUSY: a timed-out
        # run is still running and still worth watching.
        self._test_progress = {
            "spec": spec,
            "current": None,
            "started": 0,
            "failures": 0,
            "errors": 0,
            "skipped": 0,
            "started_at": time.time(),
        }
        self._emit_test_progress()
        self._test_failed = []
        self._hoot = None
        self._hoot_reason_for = None
        self._hoot_filters = hoot_filters(params) if params else {}
        self._hoot_stopping = False
        self._test_module = module
        self._run = {
            "window": window, "discarded_pending": discarded_pending, "params": params,
            "browser": browser, "js_skip": None,
        }
        try:
            # Booked, shown and abandoned as a run whatever its frame.
            result = await self._request(
                frame_for(request_id), timeout, account="run_test", activity="run_test",
                drain=lambda: True,  # let the reader catch up on the tail
            )
        except TimeoutError:
            # Past its ceiling, and still running and logging in the
            # container: the window and the parsers stay on until
            # `_settle_abandoned` books the late result with them — or the
            # session ends, which ends the run too.
            raise
        except BaseException:
            # Death, a close: a collector left behind would keep filling for
            # the rest of the session.
            self._end_run()
            raise
        result = self._run_result(result)
        self._end_run()
        self.journal.write("result", **_journal_fields(result))
        self._maybe_autoclose()

        return result

    def _run_result(self, frame: dict) -> dict:
        """The bootstrap's answer to a run, with what the session read of it."""
        run = self._run
        result = {
            **frame,
            "failed": self._test_failed,
            "stderr": list(run["window"].lines),
            "stderr_truncated": run["window"].truncated,
            "discarded_pending": run["discarded_pending"],
        }
        if self._hoot is not None:
            self._end_hoot_reason()
            result["hoot"] = self._hoot
        if run["browser"] and run["js_skip"]:
            # Skipped, not run: a client reading only `success` and `error`
            # must not see a pass.
            result["hoot"] = {**(self._hoot or {}), "skipped": True, "reason": run["js_skip"]}
            if isinstance(result.get("test"), dict):
                result["test"] = {**result["test"], "success": False}
            result["error"] = result.get("error") or "js_tests_skipped"
        if isinstance(result.get("clickbot"), dict):
            result = self._clickbot_result(result, run)

        return result

    def _clickbot_result(self, result: dict, run: dict) -> dict:
        """What a clickbot run comes to. Nothing that clicked nothing is a pass."""
        clickbot = dict(result["clickbot"])
        test = result.get("test")
        test = dict(test) if isinstance(test, dict) else {
            "module": clickbot.get("module"), "test_class": None, "test_method": None,
            "tests_run": 0, "failures": 0, "errors": 0, "skipped": 0, "success": False,
        }
        error = result.get("error")
        if clickbot.get("restored") is False:
            # The process goes on answering menus through our wrapper. That
            # outranks whatever ended the run, an interrupt most likely, but
            # does not erase it.
            if error is not None:
                clickbot["cause"] = error
            self.journal.write("clickbot_restore_failed", id=result.get("id"), cause=error)
            error = "clickbot_restore_failed"
        elif error is None and clickbot.get("refused"):
            error = clickbot["refused"]
        elif error is None and (test["tests_run"] == 0 or test["skipped"] > 0):
            # ChromeBrowser skips its test when it cannot start, and 15 logs
            # that skip with no reason: decided from the counts, not the line.
            clickbot["skipped"] = {"reason": run["js_skip"]}
            error = "js_tests_skipped"
        if error is not None:
            test["success"] = False

        return {**result, "clickbot": clickbot, "test": test, "error": error}

    def _end_run(self) -> None:
        run, self._run = self._run, None
        if run is not None and run["window"] in self._stderr_collectors:
            self._stderr_collectors.remove(run["window"])
        self._test_module = None

    async def commit(self, timeout: float = 300.0) -> dict:

        return await self._boundary("commit", commit_frame, timeout)

    async def rollback(self, timeout: float = 300.0) -> dict:

        return await self._boundary("rollback", rollback_frame, timeout)

    async def _boundary(self, kind, builder, timeout) -> dict:
        if kind == "commit" and not self._may_commit():
            raise CommitNotAllowed(
                "this session is on production: a commit needs the grant, and the "
                "grant is for one commit"
                if self.target.stage == PRODUCTION
                else "this session may not commit; a human has to grant the right first"
            )
        # Before an id is spent or a grant can be: a request this session cannot
        # take right now — busy, not ready, closed — is not an attempt, and a
        # journal that said otherwise over a grant that burned would be lying.
        self._ensure_acceptable(kind)
        request_id = self._take_id()
        try:
            result = await self._request(builder(request_id), timeout)
        finally:
            self._spend_production_grant(
                "commit attempted" if kind == "commit" else "transaction ended"
            )
        self.journal.write(
            kind, id=request_id, error=result.get("error"), actor=dict(self.owner),
            stage=self.target.stage,
        )
        if not result.get("error"):
            # The transaction is over either way, so nobody's work is pending
            # any more — including whatever a handover carried in.
            self.pending_commands = 0
            self.inherited_pending = 0

        return result

    def _ensure_acceptable(self, frame_type: str) -> None:
        """Raise unless the session can take this frame right now.

        Called before anything is journaled or an id is spent, so a rejected
        command leaves no trace of having been attempted.
        """
        if self._state is SessionState.DEAD:
            raise SessionDead("session is dead: " + self._stderr_text())
        if self._state is SessionState.CLOSED:
            raise SessionDead("session is closed")
        if self._closing and frame_type != "close":
            raise SessionDead("session is closed")
        if self._state is SessionState.STARTING:
            raise SessionNotReady("session is still starting")
        # `close` is the one frame allowed through a busy session: it is how a
        # command abandoned at timeout gets cleaned up.
        if self._state is SessionState.BUSY and frame_type != "close":
            raise SessionBusy(self._busy_reason())

    async def _request(
        self, frame: dict, timeout: float, account: str | None = None,
        activity: str | None = None, drain=False,
    ) -> dict:
        """Send one frame and wait for its answer.

        `account` is how a late answer is booked if this one is abandoned —
        the frame type unless the caller says otherwise; see
        `_settle_abandoned`. `activity` is what the session says it is doing,
        the frame type by default. `drain`, a callable asked once the answer
        is in, says whether to wait `STDERR_DRAIN` for the log tail.

        That wait happens here, still busy, so that a caller journals its
        result before anything can yield: `ready` is when a watcher reloads
        the feed, and gets no other event for this command. A result written
        after the drain left the cell `running` for good.
        """
        self._ensure_acceptable(frame.get("t", ""))

        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        self._waiter = waiter
        self._waiter_id = frame.get("id")
        # Set before BUSY so the state event already names the work. A close
        # accepted while busy must not overwrite it: the original command is
        # still what the container is doing.
        if self._state is not SessionState.BUSY:
            self._activity = activity or frame.get("t")
        self._set_state(SessionState.BUSY)
        self.process.stdin.write(encode_frame(frame).encode("utf-8"))
        await self.process.stdin.drain()
        abandoned = False
        try:

            answer = await asyncio.wait_for(waiter, timeout)
            if drain and drain():
                await asyncio.sleep(STDERR_DRAIN)

            return answer
        except TimeoutError:
            abandoned = True
            self._abandoned_id = frame.get("id")
            self._abandoned_kind = account or frame.get("t")
            pid = (self.hello or {}).get("pid")
            if pid:
                with contextlib.suppress(Exception):
                    await send_signal(self.target, pid, "INT")
            self.journal.write("timeout", id=frame.get("id"), seconds=timeout)
            raise TimeoutError(f"command exceeded {timeout}s, interrupt sent") from None
        finally:
            if self._waiter is waiter:  # a concurrent close may own it by now
                self._waiter = None
                self._waiter_id = None
            # Not while closing: the command a close cut short is still what
            # the container is doing, and going READY in between told every
            # watcher the session was free — then busy with `close`, then
            # free again, then closed — and cleared a live test run's card.
            if self._state is SessionState.BUSY and not abandoned and not self._closing:
                self._set_state(SessionState.READY)

    def held_by(self, key: str | None) -> bool:
        """True for the current owner and for anyone who gave it away.

        Enough to close the session or take it back; never enough to type,
        which always checks `write_key` itself.
        """

        return bool(key) and (key == self.write_key or key in self._given_keys)

    def _busy_reason(self) -> str:
        if self._abandoned_id is not None:

            return (
                f"command {self._abandoned_id} exceeded its ceiling and is still "
                "running in the container; interrupt or kill the session"
            )

        return "a command is already running"

    def _take_id(self) -> int:
        self._next_id += 1

        return self._next_id

    # -- pipes -----------------------------------------------------------

    async def _read_frames(self) -> None:
        while True:
            try:
                line = await self.process.stdout.readline()
            except ValueError:
                # asyncio wraps LimitOverrunError: a clipped bootstrap frame
                # still exceeds the default 64 KiB limit. Swallowing it here
                # keeps the session usable; raising the spawn limit is what
                # makes the frame readable in the first place.
                self._overrun_frame()
                continue
            if not line:
                break
            try:
                frame = decode_frame(line.decode("utf-8", "replace"))
            except ProtocolError:
                continue
            kind = frame.get("t")
            if kind == "hello":
                if not self._hello_waiter.done():
                    self._hello_waiter.set_result(frame)
            elif kind == "result" and frame.get("id") == self._abandoned_id:
                if self._run is not None:
                    # The same drain an answer in time gets: the log tail may
                    # still be behind this frame.
                    await asyncio.sleep(STDERR_DRAIN)
                if frame.get("id") == self._abandoned_id:  # not dead meanwhile
                    self._settle_abandoned(frame)
            elif (
                kind in ("result", "bye")
                and self._waiter is not None
                and not self._waiter.done()
                and frame.get("id") == self._waiter_id
            ):
                self._waiter.set_result(frame)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(self._stderr_reader), timeout=0.2)
        self._die("process ended")

    async def _read_stderr(self) -> None:
        journalled = True
        while True:
            try:
                line = await self.process.stderr.readline()
            except ValueError:
                # Left to raise, this ended the reader: the log stopped, and
                # the process froze once the pipe filled.
                line = STDERR_TOO_LONG
            if not line:
                break
            text = line.decode("utf-8", "replace").rstrip("\n")
            self._stderr.append(text)
            for collector in self._stderr_collectors:
                collector.append(text)
            try:
                self.journal.write("stderr", line=text)
            except OSError as exc:
                # A full disk. The pipe still has to be read; said once.
                if journalled:
                    logger.warning("session %s: log not journalled: %s", self.id, exc)
                journalled = False
            self._emit({"kind": "stderr", "line": text})
            self._note_test_line(text)

    def _note_test_line(self, line: str) -> None:
        # `_test_module` lasts as long as the run's own window: into the drain
        # after the result, when the session is READY again and the progress
        # card already gone. The stderr reader can be behind the result frame,
        # and what it reads then — Hoot's summary is the last line Hoot
        # logs — belongs to the run.
        if self._test_module is None and self._test_progress is None:

            return
        self._note_hoot_line(line)
        parsed = parse_test_line(line)
        if parsed is None:

            return
        kind, description = parsed
        if kind == "skip" and self._run is not None and self._run["js_skip"] is None:
            self._run["js_skip"] = js_tests.skip_reason(line)
        if kind in ("failure", "error") and self._test_module:
            failed = {"test": rerun_spec(self._test_module, description), "kind": kind}
            if self._run is not None and self._run["params"]:
                # A browser test without its params is the suite of every
                # module, not the part of it that failed.
                failed["params"] = self._run["params"]
            if failed not in self._test_failed:
                self._test_failed.append(failed)
        if self._test_progress is None:

            return
        self._test_progress[_PROGRESS_COUNTER[kind]] += 1
        if kind == "start":
            self._test_progress["current"] = description
        self._emit_test_progress()

    def _note_hoot_line(self, line: str) -> None:
        if self._hoot_reason_for is not None:
            if not _LOG_RECORD.match(line):
                # Past the clip there is nothing to keep but the fact of it.
                if sum(len(kept) + 1 for kept in self._hoot_reason) <= HOOT_REASON_CHARS:
                    self._hoot_reason.append(line)

                return
            self._end_hoot_reason()
        parsed = parse_hoot_line(line)
        if parsed is None:

            return
        if self._hoot is None:
            self._hoot = {"passed": None, "failed": None, "failed_tests": [], "reasons": {}}
        kind, value = parsed
        if kind == "failed":
            if value not in self._hoot["failed_tests"]:
                # Hoot logs a failure once from the test and once more in the
                # run's summary of failed reasons; one entry is what to rerun.
                self._hoot["failed_tests"].append(value)
            if value not in self._hoot["reasons"] and len(self._hoot["reasons"]) < HOOT_REASONS:
                self._hoot_reason_for = value
                self._hoot_reason = []
        elif kind == "summary":
            # One per browser test, and a class or a module can run several.
            for key, count in value.items():
                self._hoot[key] = (self._hoot[key] or 0) + count
        elif kind == "dropped":
            self._note_dropped_filter(value)
        elif kind == "running" and self._test_progress is not None:
            self._test_progress["current"] = value
            self._emit_test_progress()

    def _note_dropped_filter(self, hoot_id: str) -> None:
        """Hoot dropped a filter id it has nothing for.

        With no include filter left, Hoot runs every test it has: a typo in
        params is not a narrower run but every module's JS suite, far past
        any ceiling, ending in a timeout with nothing to show. So a dropped id
        that is one of ours stops the run at once; one that is not — 20 adds
        an id per module of the run — is only noted.
        """
        name = self._hoot_filters.get(hoot_id)
        unknown = self._hoot.setdefault("unknown_filters", [])
        if (name or hoot_id) not in unknown:
            unknown.append(name or hoot_id)
        pid = (self.hello or {}).get("pid")
        if name is None or self._hoot_stopping or not pid:

            return
        self._hoot_stopping = True
        self.journal.write(
            "interrupt", actor={"kind": "daemon"}, reason="hoot_unknown_filter",
            filters=[name],
        )
        self._stop_task = asyncio.get_running_loop().create_task(self._send_interrupt(pid))

    async def _send_interrupt(self, pid: int) -> None:
        with contextlib.suppress(Exception):
            await send_signal(self.target, pid, "INT")

    def _end_hoot_reason(self) -> None:
        """File the reasons read so far under the failed test they belong to."""
        name, lines = self._hoot_reason_for, self._hoot_reason
        self._hoot_reason_for = None
        self._hoot_reason = []
        text = "\n".join(lines).strip()
        if name is None or not text or self._hoot is None:

            return
        if len(text) > HOOT_REASON_CHARS:
            text = text[:HOOT_REASON_CHARS].rstrip() + "\n[clipped]"
        self._hoot["reasons"][name] = text

    def _emit_test_progress(self) -> None:
        self._emit({
            "kind": "test_progress",
            "progress": self.describe()["test_progress"],
            "session": self.id,
        })

    def _stderr_text(self) -> str:

        return "\n".join(self.stderr_tail(20))

    def _overrun_frame(self) -> None:
        """The current line was dropped; unblock whoever is waiting for it."""
        waiting = (
            self._waiter is not None
            and not self._waiter.done()
            and self._waiter_id is not None
        )
        # The id has to be the command this line belonged to. On the abandoned
        # path `_request` has already cleared `_waiter_id`, and an
        # `abandoned_result` journalled with `id: null` never rejoins its exec
        # entry: `feed_from_records` drops it and the cell reads `running` for
        # the rest of the journal's life.
        error = {
            "t": "result",
            "id": self._waiter_id if waiting else self._abandoned_id,
            "stdout": "",
            "stdout_truncated": False,
            "result": None,
            "result_truncated": True,
            "error": {
                "type": "FrameTooLarge",
                "message": "result frame exceeded the stdout line limit",
                "traceback": "",
            },
            "duration": 0.0,
        }
        if waiting:
            self._waiter.set_result(error)
        elif self._abandoned_id is not None:
            self._settle_abandoned(error)

    def _settle_abandoned(self, frame: dict) -> None:
        """The command we stopped waiting for has finally finished.

        Nobody is listening for its result any more, so it goes to the journal
        and the session becomes usable again. What it did is booked the way an
        answer in time would have been: an exec that ran on past its ceiling
        may still have written, and a commit that finally got its lock did
        commit — the journal has to say so, or a transcript reads "discarded"
        over a write that happened.
        """
        kind = self._abandoned_kind
        self._abandoned_id = None
        self._abandoned_kind = None
        if kind == "run_test" and self._run is not None:
            # Booked as an answer in time would have been: the failures, the
            # log and Hoot's counts — what os_test_result reads back.
            frame = self._run_result(frame)
            self._end_run()
        self.journal.write("abandoned_result", **_journal_fields(frame))
        if kind == "exec":
            self.pending_commands += 1
        elif kind in ("commit", "rollback"):
            self.journal.write(
                kind, id=frame.get("id"), error=frame.get("error"),
                actor=dict(self.owner), late=True, stage=self.target.stage,
            )
            if not frame.get("error"):
                self.pending_commands = 0
                self.inherited_pending = 0
        if self._state is SessionState.BUSY and not self._closing:
            self._set_state(SessionState.READY)
        self._maybe_autoclose()

    def _maybe_autoclose(self) -> None:
        """Say the session has done what it was opened for.

        Announced only after the run has really settled *and* been journalled:
        the registry closes on this, and closing any earlier would put
        `session_close` ahead of the result in the transcript. A run that blew
        its ceiling is deliberately not settled — it still owns the container,
        so the announcement waits for `_settle_abandoned`.
        """
        if not (self.autoclose and self._ran_test) or self._autoclose_announced:

            return
        self._autoclose_announced = True
        self._emit({"kind": "autoclose", "session": self.id})

    def _fail_pending_waiters(self, reason: str) -> None:
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_exception(SessionDead(reason))
        if not self._hello_waiter.done():
            self._hello_waiter.set_exception(SessionDead(reason))

    def _die(self, reason: str) -> None:
        if self._closing or self._state in (SessionState.CLOSED, SessionState.DEAD):

            return
        self._set_state(SessionState.DEAD)
        self.journal.write("session_died", reason=reason, stderr=self.stderr_tail(50))
        self.journal.close()
        self._maybe_autoclose()
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_exception(SessionDead(f"{reason}: {self._stderr_text()}"))
        if not self._hello_waiter.done():
            # The cause is in what Odoo logged on its way out — a database
            # that does not exist, a broken config, an import error. Without
            # it an agent was told only "process ended" and had nothing to
            # act on; the UI was not, because it streams the startup log.
            tail = self._stderr_text()
            self._hello_waiter.set_exception(SessionDead(
                f"{reason} before the session started"
                + (f": {tail}" if tail else "")
            ))

    def _cancel_readers(self) -> None:
        for task in (self._reader, self._stderr_reader):
            task.cancel()

    async def _stop_process(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self.process.kill()
        with contextlib.suppress(Exception):
            await self.process.wait()
        self._cancel_readers()
        await asyncio.gather(
            self._reader,
            self._stderr_reader,
            return_exceptions=True,
        )

    def _set_state(self, state: SessionState) -> None:
        if state is self._state:

            return
        if state in (SessionState.CLOSED, SessionState.DEAD):
            self._abandoned_id = None  # nothing is coming back now
            self._abandoned_kind = None
            self._end_run()
        if state is not SessionState.BUSY:
            self._activity = None
            if self._test_progress is not None:
                self._test_progress = None
                self._emit_test_progress()
        self._state = state
        self._emit({
            "kind": "state",
            "state": state.value,
            "session": self.id,
            "activity": self._activity,
        })

    def _emit(self, event: dict) -> None:
        if self._on_event is not None:
            self._on_event(event)
