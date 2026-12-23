# Architecture

How odoo-sheller works internally: the process model, the wire protocol
between daemon and container, the session state machine, and the journal
format. Start with the README if you just want to run the thing — this is for
understanding or extending it.

## The three pieces

```
browser ──HTTP/WS──> daemon (host or container) ──pipe──> docker exec ──> odoo-bin shell
                     127.0.0.1:8765              stdin/fd 3 + stdout      bootstrap loop
                                                 └────────> ssh ────────> odoo-bin shell
                                                                          (an odoo.sh build)
```

- **The daemon** is the only piece that knows about pipes, framing, and where
  a session runs. It runs as a plain process on the host and speaks HTTP and
  WebSocket to whoever is driving it. A socket that falls more than
  `EVENT_BACKLOG` events behind is hung up on rather than buffered without
  end, and closing a session hangs up its sockets; the UI reconnects and
  resyncs from the API either way.
- **The web UI** is one client of that API, served by the daemon itself at
  `/web`. An MCP server (`odoo_sheller/mcp.py`) is a second client, for an
  agent. Both see the same surface — there is deliberately only one API.
- **The bootstrap** is a small Python loop that runs *inside* the target
  container, under Odoo's own interpreter. It has no dependency on this
  project beyond the standard library, because it runs in whatever Python the
  container happens to ship.

The daemon can also run inside a container, mounting the host's Docker socket
rather than reaching it directly. Nothing below `transport.py` notices:
`docker exec` is `docker exec` whichever side of a container the CLI runs on,
the bootstrap still travels through the heredoc, and the frame protocol, the
session state machine and the API are untouched. What changes is packaging and
a runtime contract — the socket, a bind mount for `~/.odoo-sheller`, and a
published port.

## Reusing `odoo-bin shell`, not reimplementing it

Odoo's own shell command already does the hard part: parse the config, build
the registry, assemble `env`, roll back on exit. odoo-sheller does not
reimplement any of that. It only takes over the one moment where `odoo-bin
shell` would hand control to an interactive console.

The reference is `odoo/cli/shell.py`. Three facts make the whole design work:

- When stdin is not a TTY, `console()` does `exec(sys.stdin.read(),
  local_vars)` — that single `exec` call is the bootstrap's entry point.
- The namespace it executes in already contains `env` and `self`.
- `cr.rollback()` runs after the console function returns, so an ordinary
  process exit is a free rollback — the safety net that makes rollback the
  default everywhere.

Because the bootstrap only depends on the non-TTY branch and the names `env`
and `self`, it is version-neutral by construction — and those facts hold
line-for-line in 15 through 20:

| | 15 | 16 | 17 | 18 | 19 | 20 |
|---|---|---|---|---|---|---|
| non-TTY branch, `cli/shell.py` | 65 | 64 | 65 | 66 | 80 | 80 |
| `env` / `self` in the namespace | 115 | 114 | 116 | 117 | 142 | 141 |
| `signal.signal(SIGINT, …)` | 62 | 61 | 62 | 63 | 77 | 77 |
| `__exit__` that commits, `sql_db.py` | 157 | 173 | 176 | 205 | 240 | 331 |
| `self.port = config['http_port']`, `service/server.py` | 312 | 352 | 387 | 374 | 418 | 219 |

The `cr.rollback()` after `console()` is there in all six. The `sql_db.py` row
is `BaseCursor.__exit__` — `Cursor.__exit__` in 20 — the one that commits when
no exception passed through it; `Savepoint.__exit__` a hundred lines above it
looks similar and only ever rolls back. The `server.py` row is what the
test-port fix writes to.

15 through 19 are verified by live runs — session, commands, namespace,
transactions (a committed record read back from a second session, a rolled
back one gone), interrupt, a real test run. 20 is verified on a master
container, which still calls itself 19.5 and so already passes the gate as a
19: everything above except the committed record, which was not written to a
real migration database.

Reading the sources was not enough there. Every fact in the table holds, and
`run_tests` still died: 20 dropped `httpd` from `ThreadedServer` — only
`GeventServer` keeps one now — while `odoo/tests/shell.py`, byte-identical to
19, still reads it to decide whether to spawn. The bootstrap spawns the daemon
itself and answers that guard; `_os_run_test` carries the reasoning.

The probe (below) refuses anything outside
the range at connect time with a clear message, rather than failing on the
first command.

**What moved is feature-detected, not keyed to a version number.** The
container is the only authority on what its Odoo has, so the bootstrap asks
it rather than parsing `odoo.release`:

| | 15 | 16 | 17, 18, 19 |
|---|---|---|---|
| flush before a commit | `env['base'].flush()` | `env.flush_all()` | `env.flush_all()` |
| discard before a rollback | `env.clear()` | `env.invalidate_all(flush=False)` | same |
| test runner | the fallback | the fallback | `odoo.tests.shell.run_tests` |
| `OdooTestResult` | `odoo.tests.runner` | `odoo.tests.result` | `odoo.tests.result` |
| result counters | unittest's lists | `*_count` integers | integers |
| `run_suite` report | not accepted | `global_report=` | `global_report=` |
| `odoo.cli.COMMAND` | absent | absent | `'shell'` |

`Environment.clear` is the pre-16 equivalent of `invalidate_all(flush=False)`,
not of the default: it invalidates the cache and drops both `tocompute` and
`towrite`, so pending writes are discarded rather than written out — which is
the whole point at a rollback. `_os_run_suite` reads
`run_suite.__code__.co_varnames` instead of trying the keyword and catching
`TypeError`, because a `TypeError` raised inside a test is indistinguishable
from a signature mismatch and must not be retried as one.

`odoo/tests/shell.py` arrived in 17 and is byte-for-byte the same file in 17,
18 and 19, so those three call `run_tests` and this project reimplements
nothing. There is no such file in 15 or 16 — but every primitive it is built
from is older and unchanged: the tag DSL (`tests/tag_selector.py`, and
`tests/common.py` in 15), `loader.make_suite`, `loader.run_suite`, the result
object, `Registry._lock`. So `_os_run_tests_fallback` in the bootstrap is that
file's body against those primitives, used only when `odoo.tests.shell` will
not import. The `workers != 0` refusal is kept, and reaches the caller as the
same `TestRunnerRefused` error.

What else differs is `odoo/tests/tag_selector.py` — 19 split a file-path
variant out of the module part of the grammar, and 20 added an
`available_modules` filter around it — but `filter_spec_re` itself is
untouched, so the spec this project builds, `*/module:Class.method`, parses
the same in all six. The rest of
`cli/shell.py`'s diff is the interactive branch (ipython, ptpython,
`--shell-file`), which is dead code here: stdin is never a tty.

## Starting a session

```bash
docker exec -i <container> sh -c 'exec 3<&0; exec <odoo-bin> shell [-c <config>] -d <db> --no-http <<"OSBOOT"
<bootstrap source>
OSBOOT'
```

A local launch runs one line between `exec 3<&0` and `exec <odoo-bin>`: it
asks a running Odoo for the database server given on its command line and
exports it as `PG*` (see [Target discovery](#target-discovery)).

The same shape reaches an odoo.sh build, with a different prefix and no
arguments of ours at all:

```bash
ssh -T <build>@<host> 'sh -c "exec 3<&0; exec odoo-bin shell <<\"OSBOOT\"
<bootstrap source>
OSBOOT"'
```

`exec 3<&0` duplicates the `docker exec` stdin pipe onto file descriptor 3
before Odoo replaces its own stdin with the heredoc. Odoo reads the bootstrap
source, hits EOF immediately, and executes it; the command channel survives on
fd 3 for as long as the process lives. The bootstrap travels inline as a
heredoc — nothing is written into the container's filesystem, nothing needs
cleanup, and the running bootstrap always matches the daemon that spawned it.

The first thing the bootstrap does is claim stdout for its own frames and
close it to everyone else:

```python
frames = os.fdopen(os.dup(1), "w")   # a private handle to the real stdout
os.dup2(2, 1)                        # fd 1 now points at stderr
```

After this, any stray write to fd 1 — a `print` left in module code, a
background thread, C-level output — lands in Odoo's log stream instead of
corrupting a frame. This is why the split between "commands" and "logs" is by
*stream*, not by markers: stdout carries frames only, stderr carries
everything Odoo would normally print. `frames.flush()` after every frame is
mandatory — stdout is block-buffered when it is not a TTY, and a missing flush
hangs the session with no visible symptom.

## Wire protocol

One JSON object per line, in both directions. JSON's own string escaping
handles newlines inside user output, so the line is an unambiguous frame
boundary without inventing markers.

Daemon → bootstrap:

| `t` | Fields | Meaning |
|---|---|---|
| `exec` | `id`, `code` | run this code |
| `run_test` | `id`, `module`, `test_class`, `test_method` | run one Odoo test method or a whole class |
| `click_module` | `id`, `module`, `login`, `debug`, `timeout` | Odoo's clickbot over one module's menus; answered as a `run_test` with a `clickbot` key (`docs/agent-guide.md`, *Clicking a module*) |
| `commit` | `id` | end the transaction, keep it |
| `rollback` | `id` | end the transaction, discard it |
| `close` | `id` | leave the loop |

Bootstrap → daemon:

| `t` | Fields |
|---|---|
| `hello` | `protocol`, `odoo`, `python`, `db`, `uid`, `pid` |
| `result` | `id`, `stdout`, `result`, `error`, `duration`, `test` (only for `run_test` and `click_module`), `clickbot` (only for `click_module`) |
| `bye` | `id` |

Unknown frame types are ignored on both sides, so a future addition (a
streamed `out` frame, say) does not break an older peer.

### Running a command

Code is compiled through `ast`. If the last statement is a bare expression, it
is split off: everything before it runs normally, the last expression is
evaluated separately, and its `repr()` comes back as `result` — the same thing
an interactive interpreter does when you type an expression with nothing to
capture it. `env['res.partner'].search([])` on its own line shows what it
found without a `print`.

Errors come back as structure, not text: `{"type", "message", "traceback"}`.
The bootstrap's own stack frames are stripped out first, so a traceback shows
only the user's code. Each command compiles under a synthetic filename
(`<os-cell-N>`) so line numbers in that traceback line up with what was typed.

`stdout` and `result` are capped at a fixed size (order of 1 MB) before they
go on the wire, to protect the pipe from an accidental firehose. The journal
(below) keeps the untruncated version; the API trims further for the UI and
marks what it cut.

### Committing and rolling back

The order here is deliberate and not the obvious one:

```python
# commit
env.flush_all()                  # push pending ORM writes to the database
env.cr.commit()
env.invalidate_all(flush=False)

# rollback
env.invalidate_all(flush=False)  # drop the cache before discarding anything
env.cr.rollback()
```

`Environment.invalidate_all()` defaults to `flush=True`. On the rollback path
that default would write out exactly what the rollback is about to throw
away — so `flush=False` is required there, not optional. Invalidation itself
is required on both paths: `cr.commit()` ends the transaction but leaves
`env`'s cache holding what it read before, so a change made concurrently
through the regular web UI would stay invisible to the shell. Skipping this
step doesn't fail loudly — it just quietly lies about the state of the
database.

### Running a test

`run_test` reuses Odoo's own shell-native test runner,
`odoo.tests.shell.run_tests` — built for exactly this, checking
`odoo.cli.COMMAND == 'shell'` before it runs. `module`/`test_class`/
`test_method` become Odoo's own tag-filter spec (`*/module:Class.method`,
`tag_selector.py`), not a reimplementation of test discovery. The bootstrap
redirects `sys.stdout` the same way `exec` does; anything Odoo logs during the
run (failures, tracebacks) goes out through the normal stderr/log stream. The
daemon already tails that per session, but `Session._stderr` is a *bounded*
tail (2000 lines) — a real test class logs far more than that, so an index
taken into it before the run means nothing by the time the result lands, and
the window would come back empty. `Session.run_test` instead registers a
`_StderrWindow` that `_read_stderr` feeds as lines arrive, keeping the run's
own output up to `RUN_STDERR_LIMIT` and reporting `stderr_truncated` past
that. The window is removed in a `finally`, so a run that times out or dies
does not leave a collector filling for the rest of the session.

The same reader also says how far a run has got, because the result only
arrives once the run is over. Odoo's test result logs a line per test, and
the lines are the same in 15 through 20: `Starting X ...` from `startTest`,
`FAIL: X` and `ERROR: X` from `logError`, `skipped X : why` from `addSkip`.
All of them come from the test module's own logger, which always sits under
an addon's `tests` package, so `parse_test_line` anchors on
`odoo.addons.<…>.tests` and an unrelated `ERROR:` from elsewhere is not
counted. The one exception is a fixture that fails outside any test —
`setUpClass`, `setUpModule` and their teardowns. unittest reports those
through an `_ErrorHolder`, and the result logs under the holder's module, not
the test's: `odoo.tests.suite` from 16, `unittest.suite` in 15. The parser
reads those two loggers as well, pinned to the fixture shape
(`setUpClass (dotted.path)`). Before it did, a class that failed to set up
counted nowhere and was missing from `failed`: a module run answered
`errors: 1, failed: []` — nothing to rerun. While a `run_test` holds the
session, each matching line updates
`test_progress`: `spec` (the `module.Class[.method]` asked for), `current`
(the last test started), `started`, `failures`, `errors`, `skipped` and
`started_at` (epoch seconds). `describe()` carries it, and the session
WebSocket gets `{"kind": "test_progress", "progress": …}` on each change —
one event per test, not per log line. It is cleared to `null`, with one
last event, when the session leaves `busy`; a run past its timeout is
still running, so it keeps counting until the late result lands. Odoo set
above `INFO` logs no `Starting` line, and then only `spec` and the clock
move. Nothing here is journalled: the journal already has every line.

The same lines give the result its `failed` list. Each `FAIL:` / `ERROR:`
becomes `{"test": spec, "kind": "failure" | "error"}`, where the spec is the
run's module plus Odoo's own `Class.method` (`rerun_spec`): a subtest is
listed as its method, a class whose `setUpClass` failed as the class, a test
file whose `setUpModule` failed as the whole module — a tag cannot name a
file, and the file's name taken for a class would run nothing — and a
description that fits none of these as Odoo wrote it. A one-line `ERROR:` carries
perf_info after the name, so the patterns strip it. `failed` is part of the
result frame the daemon journals, so a run recovered later through
`os_test_result` has it too.

A spec may also be a bare module. The bootstrap then tags it `/module`, not
`*/module`: no tag means `standard` to Odoo's selector, the set
`--test-tags /module` runs, while `*` would take tests tagged `-standard` or
`external` too — the ones that call real third-party services. The run is
the same `run_tests` call over both suites, at_install and post_install, so
nothing is installed or upgraded and nothing outlives the test's own
rollback.

`exec` collects the same way, into a smaller window (`EXEC_STDERR_LIMIT`),
and returns `stderr` and `stderr_truncated` beside `stdout`. It used to
return neither, and the lines were only on the journal — which cost a real
agent seven lines of its own `logging` handler to scrape the log back out of
the process, because nothing in the response suggested a log existed. The
HTTP API always answers with the lines; the MCP server is where the decision
about tokens belongs, so `os_exec` sends a count by default and the lines
only when asked. Every
`exec` waits out the drain, lines or none: `docker exec` relays stdout and
stderr on their own, so a line Odoo logged just before answering can arrive
after the answer, and a command that seemed to log nothing had. Only a read
(`os_source`, `read_only`) skips it, since it logs nothing anyone asked for and
comes many to a question.

Odoo's runner rolls back the session's own cursor before it tests if that
cursor is mid-transaction (`odoo/tests/shell.py`), to avoid a lock. Across
sessions this is a non-issue — each session is its own process, its own
cursor — but calling `run_test` twice in the *same* session, with `exec` work
left pending in between, silently discards it. `Session.run_test` checks
`pending_commands` before sending the frame and reports
`discarded_pending` in its result rather than let that pass unnoticed.

`run_tests()` also has one non-obvious failure mode: if the container's Odoo
config has `workers != 0`, it returns `None` instead of raising. The bootstrap
treats a `None` report as a structured `error`, not a crash.

The container's own Odoo is normally already listening on `http_port` (8069
by default) — `run_tests()` unconditionally spawns a *second* HTTP daemon in
this process the first time any test runs (`if not server.httpd:
server.http_spawn()`, `odoo/tests/shell.py`), on that same configured port,
because some tests need it available. Binding fails with "address already in
use" and takes the whole session down with it. The bootstrap picks a free
port (`_os_free_port`) before the first `run_tests()` call in a session and
sets **both** `server.port` and `config['http_port']` to it — `server.port`
is what `http_spawn()` actually reads, and it is already fixed from whatever
`config['http_port']` was back when this shell process started
(`odoo/cli/shell.py` calls `server.start()` before our own command loop ever
runs), so mutating the config dict alone at test-run time has no effect on
it; the object's own attribute has to change too. Neither is touched again
after the first spawn in a process — `run_tests()` itself only spawns once,
and a second write would desync the port from the daemon already listening.
Because the chosen port is session-private and freed the moment that
session's process ends, the httpd thread it starts is left running for the
rest of the session's life without needing an explicit shutdown.

### Interrupting a command

`docker exec -i` without a TTY does not forward signals to the process inside
the container — sending `SIGINT` to the local `docker exec` client does
nothing to the shell it's driving. So the bootstrap reports its own
in-container PID in the `hello` frame, and an interrupt is a separate call:
`docker exec <container> kill -INT <pid>`. A kill is the same shape with
`-KILL`. Neither is sent once the session is dead or closed: the pid belonged
to a process that is gone, and the container may since have handed it to
another. An interrupt there is `410`; a kill only tidies up.

The bootstrap replaces the handler Odoo's shell installs (`shell.py:77`,
every `SIGINT` a `KeyboardInterrupt`) with one that raises only while a
command runs: the code of an `exec` — including the `repr` of its value —
a test run, a commit or a rollback. Raised there, it becomes an ordinary
error frame and the session stays `ready`; this is what makes the UI's
Interrupt button work. Anywhere else the signal means nothing: between
commands, and while a result is being written. Writing is the case that
mattered. Raised mid-write, an interrupt left half a frame on the pipe —
a line the daemon cannot parse, so the result never arrived and the session
stayed busy until it timed out — or escaped the loop altogether and ended
the process, taking the namespace and the open transaction with it. That
was reachable with one click: the `repr` of a large recordset takes seconds,
reads as a hung command, and ran outside the old handler. A `repr` that is
interrupted now renders as `<unrepresentable T: KeyboardInterrupt>`, with no
error: the command itself had already run to the end.

Delivering a signal is bounded too (`SIGNAL_TIMEOUT`): a wedged Engine or a
dead SSH link used to hold Interrupt — and the timeout path that sends one —
for as long as it stayed that way.

## Three kinds of place, one mechanism

Everything above `transport.py` — the frame protocol, the session state
machine, the bootstrap itself — is identical for all three (a local container,
an odoo.sh build, a server reached over SSH), and that is not luck. The design
never leaned on anything they do differently:

| What it relies on | Docker | SSH |
|---|---|---|
| stdin survives on fd 3 | `docker exec -i` gives a pipe | `ssh -T` gives a pipe |
| frames on stdout, logs on stderr | two pipes | two channels |
| death is EOF | pipe closes | channel closes |
| signals are *not* forwarded | true without a tty | true without a tty |

The last row is the one worth pausing on. Because `docker exec -i` does not
forward a signal into the container, interrupts were never sent down the
pipe: they go as a separate `kill -<SIG> <pid>` using the pid the bootstrap
reported in its hello frame. SSH behaves the same way, so the workaround
built for Docker transferred without a line of change.

**What differs is the arguments, and on odoo.sh they are not ours.** Its
`odoo-bin` is a wrapper that re-execs the real one and appends its own flags
*after* the caller's:

    '--config', '/home/odoo/.config/odoo/odoo.conf',
    '--database', os.environ['PGDATABASE'],
    '--workers=0',
    '--no-http'

So we pass none. A `-d` of ours would be shadowed by the wrapper's
`--database` anyway, and offering one would imply a choice the build does not
have — an odoo.sh build is one database, full stop. `--workers=0` being
forced there is a small gift: it is exactly the precondition
`odoo.tests.shell.run_tests()` checks.

**One quoting trap.** `docker exec … sh -c script` hands argv straight over,
but `ssh host a b c` joins its arguments and the remote login shell parses the
result *again*. The script is quoted exactly once for that extra parse; the
heredoc survives neither one quote too few nor one too many, and a test pins
it by re-parsing the command with `shlex`.

**SSH options that each earn their place.** `-T`, because a pty would merge
the frame stream into the log stream and the split between them is what lets
stdout carry frames at all. `BatchMode=yes`, because the daemon has no
terminal to answer a password prompt and should fail rather than hang.
`ServerAliveInterval`, so a dead link becomes the EOF the session already
treats as an ordinary death. And `ControlMaster` with `ControlPersist`,
because interrupt and kill each open a second connection: measured against a
real build, a fresh handshake costs ~1.1s against ~0.13s multiplexed — and
1.1s is precisely the latency this tool exists to remove.

### An Odoo installed on a server

The third kind is the one nothing can be discovered about: which user runs Odoo,
which interpreter (usually a venv), where `odoo-bin` and its config are, which
database. The daemon does not guess — the person who can log in writes a card
(`targets.py`, `recipe.py`), in two fields:

    Access   ssh -i ~/.ssh/acme.pem ubuntu@acme.example.com sudo -n -u odoo -H
    Launch   /opt/odoo/env/bin/python /opt/odoo/odoo-bin shell -c /opt/odoo/odoo.conf

**Access is a prefix, because `sudo` closes every file descriptor above 2.** The
whole transport rests on `exec 3<&0` keeping the command pipe alive, so the
script that does it has to run *inside* the user switch, never before it. The
transport assembles `ssh <ours> <card's options> -- dest sudo -n -u odoo -H sh -c
'exec 3<&0; exec <launch> <<"OSBOOT" …'`, quoted once for ssh's own re-parse, and
the same prefix carries the interrupt (`… kill -INT <pid>` — as the user the
session runs as, since another user's process does not take the signal) and the
probe. This is verified on a real server (`exec 3<&0` before `sudo` is
`Bad file descriptor`, after it is fine), by a unit test with a `sudo` shim that
closes the descriptors, and by `tests/test_e2e_ssh.py` against the real thing.
Typed into a terminal, "ssh, then `sudo su`, then `su odoo`" are three commands in
sequence; here stdin is our pipe and they nest, so the equivalent is one line.
`su`, `runuser` and `doas` are refused until someone has checked that they keep
fd 3.

**Both fields are data, not code.** Each is tokenised with `shlex` (unquoted
`; & | ( )` are refused as "this is one command", and so is a lone one in quotes;
inside a longer argument they are data), checked against a whitelist, and every
token is quoted again on the way out; the spawn is `create_subprocess_exec`, with
no local shell. Access accepts `-i -p -l -J` and
`-o` with `Port IdentityFile User ProxyJump ConnectTimeout IdentitiesOnly`, in
any of ssh's spellings, before or after the host, and normalises them (`-l
ubuntu` becomes `ubuntu@host`, `~` is expanded here, a named key has to exist).
`-T` and `-o BatchMode=yes` are accepted and dropped: the daemon says both on
every connection, and a command copied from a terminal that worked has them.
It refuses what would make ssh act on *this* machine — `ProxyCommand`,
`LocalCommand`, forwarding, `-F`, a pty — and anything that would weaken host key
checking, each with a message that says why. Launch is an absolute path, a
standalone `shell` token (the first argument after the script — Odoo allows
only a leading `--addons-path=…` before it), and is **not modified**: nothing is
appended: a database is named by writing `-d NAME` in it, and a card has no
separate Database field.

**What the server's config can do to `shell`.** `odoo-bin shell` calls
`server.start(preload=[], stop=True)`. With `workers = 0` (the default) that is the
threaded server, which with `stop` starts neither HTTP nor cron. With `workers`
above 0 — which a server that is in use usually has — it is the *prefork* server,
and `PreforkServer.start` binds the HTTP port before the shell starts (and closes it
again right after the registry preload). Beside the running service that is
`OSError: [Errno 98] Address already in use`, from the shell, before it has loaded
anything. This was found on the real server, whose config says `workers = 4`, and
reproduced there and in the double. `--no-http` makes the prefork server's address
empty so nothing is bound; `--workers=0` takes the threaded path (and is what lets
`run_test` run, which refuses `workers != 0`). `--xmlrpc-port`/`--http-port` only
*move* the bind, which works while nothing listens on the new port. The launch is
not modified, so the form warns when it has none of these, the probe reads `workers`
and `http_port` from the config and says what will happen, and a session that does
die on the port is told what to add.

**The stage is declared.** Nothing on a plain server says what it is, so the card
carries a stage, defaulting to `production` — which only a human writes to, once,
after typing its name — or `staging`, closed to commit until granted like an
odoo.sh staging build. For odoo.sh the stage is read from the instance and never stored,
because a stored one would be a caller-named one and the commit guard would be
decorative.

**The probe is plain `sh`.** The interpreter in the card may be the very thing
being checked, so `probe_ssh` runs a fixed POSIX script with the card's tokens as
arguments (never spliced in) and reports who it landed as, where, the interpreter
version, whether the executable and the config are readable by that user, and the
Odoo version read from `odoo/release.py` beside `odoo-bin`. The config being
readable only by `odoo` is the normal shape of such a server, so a missing
`sudo` reads as exactly that. When the version cannot be read the gate is applied
when the session says it (`hello`). An ssh or sudo failure comes back with what to
do — above all, an untrusted host key is "connect once from a terminal", never
accepted by the daemon itself.

## Session state machine

```
starting ──(hello)──> ready ──(exec)──> busy ──(result)──> ready
    │                   │                 │
    └───(died)──────────┴─────────────────┴──> dead
                        └──(close)──> closed
```

- `ready` is reached only on the bootstrap's `hello` frame — never assumed
  after a fixed delay. `starting` covers however long Odoo's registry load
  takes, which varies by module count.
- One command at a time, full stop: one process, one namespace, one open
  transaction. A second command arriving while `busy` is refused outright,
  never queued — a queue would misrepresent to the caller when their command
  actually ran. `busy` does not say *what* is running: `describe()` and every
  WebSocket `state` event carry `activity` (`exec`, `run_test`, or `null`
  when the session is not busy) so the UI can tell a test from an ordinary
  command. A timeout leaves the session `busy` and leaves `activity` set
  until the late result arrives. The web UI maps `activity: run_test` to a
  rose `testing` badge and a blinking lamp on that session's tab (see
  [ui-guide.md](ui-guide.md)); ordinary `exec` stays cyan `busy`.
- **A command that hits its timeout does not free the session.** `SIGINT` is a
  request, not a guarantee: the code on the other end can catch
  `KeyboardInterrupt`, or be blocked in a C call that ignores signals
  entirely. The session stays `busy` until the real result frame eventually
  arrives — at which point it's journalled as `abandoned_result` and the
  session returns to `ready`. Reporting `ready` any earlier would let a new
  command queue up silently behind the one that's still actually running,
  which is the exact ordering lie the "no queue" rule exists to prevent.
  `close` is the one frame still accepted while `busy`, so a stuck session is
  never unkillable.
- Many sessions can be live at once, each keyed by id with its own container
  and database. The registry that tracks them is plural from the start — the
  web UI drives several as tabs, and an agent attaches to the same registry
  rather than a separate one.
- Process death is a normal, expected outcome, not a special case: EOF on the
  pipe moves a session straight to `dead`, and anything still waiting on a
  result fails with the tail of stderr attached, so the cause is visible
  without digging through logs. That includes a process that dies before
  `hello`: `POST /api/sessions` answers `410 session_did_not_start` with the
  last lines Odoo logged — a database that does not exist, a broken config.
  It used to say only `process ended`, which left an agent, which does not
  see the startup log the UI streams, with nothing to act on.
- **The late result of an abandoned command is booked as if it had come in
  time.** An `exec` that ran on past its ceiling counts as pending work: it
  may have written. A commit that finally got its lock did commit: a
  `commit` record (with `late: true`) follows the `abandoned_result`, the
  pending count clears, and the journal stops reading "discarded" over a
  write that happened. A test run that blew its ceiling keeps its stderr
  window and its parsers until the late result lands, and that
  `abandoned_result` carries what an answer in time would — `failed`, the
  run's `stderr`, `discarded_pending` and `hoot` — so `os_test_result`
  reads the same outcome either way.
- **Closing a busy session never passes through `ready`.** The command a
  close cuts short is still what the container is doing, so the session
  stays `busy` — with its original `activity` — until it is `closed`. It used
  to report `ready`, then `busy` with `close`, then `ready` again: free to
  anyone watching, and a live test run's card gone while the run went on.
- **A session opened to run one test closes itself.** `autoclose` is asked
  for at open time and is never set for a human's session. The session
  announces itself finished once the run has really settled *and* been
  journalled — not on the state change, which happens first and would put
  `session_close` ahead of the result in the transcript — and the registry
  closes it on that. A run that blew its ceiling is deliberately not settled:
  it still owns the container, so the announcement waits for the late result.
  A process that died announces too, so a dead entry does not linger in the
  registry. The result stays readable afterwards: `/api/sessions/{id}/history`
  answers from the journal long after the session is gone.
- Sessions cannot outlive the daemon. The daemon owns the pipes; when it
  exits, the container-side process loses its stdin and exits too.

## Ownership and agent access

An owner is a kind and a name: the kind is `human` or `agent` and nothing
else, because it decides whether commit is gated; the name is free text and
falls back to the kind when a caller sends none. Both matter beyond the
badge — the journal records who ran every command, and `os_history` hands
that back to an agent reading its own past.

Every session has an owner — `human` or `agent` — and a write key. The key is
returned exactly once, at open or at handover, and is required for `exec`,
`commit`, and `rollback`. Watching a session (seeing its output as it happens)
needs no key at all; only typing into it does.

The key is in that one response, so an agent's open whose caller has already
gone when Odoo comes up (a tool call times out well before the daemon stops
waiting for `hello`) has no one to hold it: the daemon closes that session and
answers `499 caller_gone`. A person's open is left in the list.

A **handover** moves the right to type without disturbing anything else: the
process, its namespace, and any open transaction all survive. The previous
owner's key stops working for typing, but keeps working for `close`, `kill`,
and taking the session back — giving away the right to type is not the same
as giving away the session. That holds only for a key whose holder gave the
session away. When somebody else takes it, with the admin key or a ticket of
their own, the key it was taken from keeps nothing: `key_status` still says
`former_owner`, and every act with it is refused.

The human is always the admin: they can watch any session, interrupt it,
close or kill it, hand it to an agent, and grant or revoke `allow_commit` —
but they never type into a session they don't currently own themselves.
`allow_commit` only gates an *agent* locally; a human owner confirms each
commit through the UI instead, so there's nothing to grant there. On a
remote instance it gates everyone, and on production nothing lifts it.

A handover never carries a grant: the new owner starts where anyone of their
kind starts on that target (`_starts_with_commit`). That used to be "a human
may", full stop — so a remote session handed to an agent and taken back came
home able to commit without any grant, and on production claimed a right
nothing would honour.

**A grant is a human's act, and so is giving a session to a human.** Every
key is remembered with the kind it was issued to. A grant
(`POST /policy {"allow_commit": true}`) needs a key issued to a human —
the owner's, or the one who handed the session over — or the admin key; so
does a handover whose new owner is `human`, because the key that comes back
types as a human, and a local human commits without asking. Both used to
accept any key `held_by` accepts, the agent's own included. An agent's
session cannot be opened with `allow_commit: true` either, without the admin
key. All three refuse with `403 needs_a_human`. Revoking stays open to
whoever holds the session. What this does not stop is a program that claims
to be a human when it opens a session of its own: the browser opens sessions
with no credential either, and the daemon cannot tell the two apart — the
keys guard against accidents, not against a client set on lying.

**A container switch is that grant, made ahead of time.** A human can turn on
*agents may commit* for a local container (`PUT /api/agent-commit/{name}`,
admin key; `DELETE` turns it off; `GET /api/agent-commit` lists them with no
key, and `/api/containers` carries `agent_commit` on each). The store is
`~/.odoo-sheller/agent-commit.json` (`agent_commit.py`), keyed by docker's
name for the container; an open that names a container by id is resolved with
`docker inspect` at every local open, so a switch turned on later still finds
the session. The registry
gives each local session a predicate for its container, and a remote session
none — so `_starts_with_commit` is true for an agent on a switched-on
container, at open and after a handover. `allow_commit` at open then means:
absent, the switch decides; `true`, accepted from an agent only where the
switch is on (elsewhere still `needs_a_human`); `false`, an opt-out the switch
honours for the session's life. Flipping the switch sweeps the live local
sessions on that container at once: on grants every agent session that has
not opted out, a hand-revoked one included; off revokes from every agent
session, whatever gave the right. Each change is a `policy_changed` with
`reason: "container switch on" | "container switch off"`. Where a right came
from is `commit_grant` — `"container"`, `"session"`, or `null` — in the
session description, `session_open` and every `policy` event. A switch file
that cannot be read counts as nothing switched on for opening sessions, and is
reported by the switch routes as `agent_commit_unusable`.

`GET /api/sessions/{id}` with a key reports what that key is worth there —
`key_status`: `owner`, `former_owner` or `invalid` — and nothing about any
other key. `os_attach_session` checks it once, so a wrong key is refused at
the handover rather than on the first command.

`odoo_sheller/mcp.py` is the agent's client over stdio. It holds no session
state of its own beyond ids and keys — every actual operation is the same
HTTP call the browser would make. See [agent-guide.md](agent-guide.md) for the
tool list and how a handover looks from the agent's side.

## Target discovery

Targets are found live, never configured up front. `docker ps` lists running
containers; a one-shot probe inside a chosen container reports the `odoo-bin`
path, Odoo and Python versions, the config file location, and the database
list (read via `psycopg2`, which any Odoo container already has installed —
nothing extra to add). The probe process exits the moment it has answered.

**Where odoo-bin and its config are** is asked by one piece of code,
`locate.py`'s `LOCATE_SOURCE`, at the head of every script sent into a
container — the probe, the test listing, os_psql's runner — so no two of them
can disagree. Cheapest first, a later step only
when the earlier found nothing: the usual paths (PATH, the official image's,
Debian's); the command line of an Odoo running there, read from `/proc`, which
names its `-c` as well — an argument counts only as a file, so `gosu odoo` is a
user, and a relative path is read against that process's cwd; then a walk from the working directory — `docker exec`
starts in the container's WorkingDir, where a dev compose file mounts its
checkout — and `/workspace`, `/home`, `/opt`, `/srv`, `/mnt`, `/app`, `/code`,
`/odoo`. The walk is four levels deep, steps over addons, Odoo's own package,
hidden directories but `.devcontainer`, and system trees, and stops after 1.5s; a file named
`odoo-bin` counts only with `odoo/release.py` beside it, a config only with an
`[options]` section, and the config nearest the checkout wins — taken from
the walk only when the walk found odoo-bin too; one found otherwise takes a
config beside it or a level up, never another instance's from across the disk.
The config is `ODOO_RC` first, as Odoo reads it, then the running server's `-c`,
then the image's usual places. `ODOO_SHELLER_SEARCH_ROOTS`, set in the container, replaces the roots. Odoo on
its own reads only `ODOO_RC` and `~/.odoorc`, so the launch hands the config
over with `-c`; with none there is no `-c`, as before. It is the probe's config,
carried with `odoo_bin` — the browser sends both, an open without `odoo_bin`
probes for both, a replacement takes both from the journal — and never looked
up again at launch: a second lookup could time out or land elsewhere, and Odoo
would dial localhost with nothing to say why. A session's `os_psql` gets the
same path; a call by container alone looks for one as the probe does.

**The database server** may not be in the config at all: the official image
takes `HOST`, `USER` and `PASSWORD` from the environment and hands the server
`--db_host`, `--db_user` and the rest. `locate.py` reads those from the running
Odoo's command line, and they fill only what the config leaves unset — in the
probe, in os_psql's runner, and at launch, where they are exported as `PGHOST`,
`PGPORT`, `PGUSER` and `PGPASSWORD`, which Odoo (19 and up) or libpq (before)
reads below the config. The launch is the one thing that looks up again, and
it does so inside the container, so the password never travels to the daemon
or into its `docker exec` arguments. Code in the session can read it from its
environment, as it can from the server's command line. Local containers only:
a server reached over SSH may run several Odoos.
A major outside `SUPPORTED_MAJORS` (15 through 20) and `UNTESTED_MAJORS` (13 and
14) is refused right here, with a specific message naming what would work,
rather than accepted and left to fail on the first real command. 13 and 14 are
let through with `untested: true` and a `warning`, and are not claimed: nothing
has run on either here. A reading of their source says a session, exec, commit,
rollback and interrupt should work (`odoo/cli/shell.py` is the same file as in 15,
and `Environment.clear` and `BaseModel.flush` are there for the boundaries),
that 14's `run_test` is 15's (its `odoo/tests/loader.py` and `runner.py` have the
shapes the fallback expects), and that 13's cannot work — it keeps its runner in
`odoo.modules.module` and has no loader to build a suite from — so the
bootstrap answers `TestRunnerUnsupported` there, before spawning anything. Every discovery command is bounded
(`DISCOVERY_TIMEOUT`, 30s): a paused container or a wedged Engine used to hang
the request with no end. A launcher that is not installed where the daemon
runs — no `docker` on a GUI's PATH, no `ssh` in the container image — is an
answer naming it, not a 500.

`POST /api/sessions` for a local container needs `container` and `database`
— those are choices. `odoo_bin` is a fact about the container, so when a
caller leaves it out the daemon runs the same probe and takes it from there,
refusing an unsupported or unreadable container before anything is spawned.
The browser always passes the path it already probed for; an agent usually
does not know it, and used to get a bare `http_422` for not asking.

**An odoo.sh build is entered, not discovered.** There is no `docker ps` for
odoo.sh, so this is the one place the "discovered live, never configured"
principle does not hold, and the UI should say so rather than blur it. The
probe is correspondingly smaller: no path guessing, no config candidates, no
database list — the build answers from its own environment, over
`POST /api/targets/probe`.

**A remote instance is a card a human wrote down.** `build` and `host` are no
longer part of the body of `POST /api/sessions`: a session opens a card by
`target_id` (`odoosh-<build>`), and a card is written, changed, deleted and
probed with the admin key (`POST`/`PUT`/`DELETE /api/targets`,
`POST /api/targets/probe`) — it is an instruction to this machine to open an
ssh connection somewhere, and only a human gives one. Reading the list needs no
key: it holds names, not secrets. A build card has an optional name and is
called by its build without one; `PUT` changes its name, build and host
together, because odoo.sh makes a new build on every push and the named card is
what follows it. The id is derived from the build, so a new build is a new id:
the card `PUT` returns carries it, and a session opened on the old build keeps
the old one. The cards live in
`~/.odoo-sheller/targets.json` (`targets.py`): one JSON file, one key per kind
of target, written atomically and mode 0600, left untouched when it cannot be
read. It replaces the list the browser used to keep in `localStorage`, which a
desktop-app frame does not reliably keep.

| Needed | Comes from |
|---|---|
| database | `$PGDATABASE` |
| version | `$ODOO_VERSION` |
| instance kind | `$ODOO_STAGE` — `staging`, `production` |
| odoo-bin | already on `PATH` |

Listing databases is impossible there in any case: the instance user gets
`permission denied for table pg_database`, because it reaches only its own.

The stage is read here, before a session exists, and taken from the probe
rather than the request when one is opened — a caller that could name its own
stage would make the commit guard in `docs/security.md` decorative, and
production differs from staging by the digits in a build id alone. A build card
may declare a stage as a server card does (`production` or `staging`,
`production` when `POST /api/targets` names none), and the session goes by the
stricter of the card's and the build's (`targets.odoosh_stage`): production if
either says so, otherwise what the build reports, and the card's only when the
build reports nothing. A card can close a build further than it says it is,
never open one. A card written before builds had a stage declares none and
goes by the build alone, as it always did — and when the build reports none
either, it is guarded as production: an unknown stage is never the lenient one.

A second one-shot, `GET /api/containers/{container}/tests?module=`, lists
test classes and methods for one addon technical name. It walks files on
disk (`tests/test_*.py`), not "installed in this database", and does not
open a session. The MCP tool is `os_list_tests`.

## Journal

The daemon keeps one append-only JSONL file per session under
`~/.odoo-sheller/journals/`. It records: the session opening (target,
versions), every `exec` with its code, every result in full (never the
truncated wire version), every commit/rollback/interrupt, process death, and
Odoo's own stderr lines — all interleaved by timestamp, so it's possible to
see which log lines a given command produced.

The file outlives both the session and the daemon process. It is never
rewritten, only appended to, and it can be exported as raw JSONL or rendered
as a Markdown transcript; both forms carry the same session metadata (id,
container, database, versions, in-container PID, timestamps, command count,
whether anything was committed — a commit that failed does not count).

Reading journals is built for a machine that has kept thousands of them, a
few reaching a hundred megabytes:

- A session's journal is found by its filename, which ends in the session
  id. Finding one used to mean summarising every journal on disk — measured
  at 4.5 seconds per closed session's history on 2,000 files and 1.4 GB.
- Where a session ran (`target_of_past_session`) is read from the head of the
  file and no further.
- The journal list keeps each file's summary until the file's size or mtime
  moves; a journal only grows, so only live and new ones are read again.
  Summaries stream through `session_meta` in one pass, never holding a file
  whole.
- Everything that does read a whole file — the list, a history, an export —
  runs off the event loop (`asyncio.to_thread`). On the loop, those seconds
  were seconds in which no live session heard from its process.
- A line that is not a record — the tail of a write cut short by a kill or a
  full disk — is skipped with a warning, not raised. One such line used to
  take down the journal list, every closed session's history and every
  export at once.
- `exec` with `read_only: true` is the caller's word that the code writes
  nothing. It is journalled with that flag and kept out of
  `pending_commands`; `os_source` reads that way, so a source read no longer
  makes a handover warn or a test run report work discarded.

The Markdown transcript renders those stderr records as an `Odoo log` block
after the command they belong to, consecutive lines grouped into one fence.
It used to drop them, and that mattered more than it sounds: Markdown is the
default export, so a transcript stated that a session had produced no log at
all — and a traceback Odoo *logs* rather than raises vanished with it, since
only an exception result was rendered.

Truncation is purely a *display* concern: the wire protocol caps payload size
to protect the pipe, but the journal stores whatever the bootstrap sent in
full, and the API shortens further only when handing something to the UI. The
complete text is always recoverable straight from the journal file.

**Journals are unmasked.** Anything your code reads out of the database —
including a credential or an API key — lands in the journal in plain text.
See [security.md](security.md) for why this isn't "fixed" and what that means
in practice.

## Reading source from inside the instance

An agent debugging Odoo needs to read code, and the shortcut is
`docker exec <container> sed -n '363,470p' <path>`. One did exactly that
after the guidance telling it not to had been written — twice over: the
`code` topic sits behind an `os_help` call it had no reason to make for what
looked like "read a file", and the topic's own wording said `file_open` was
for files that are *not* Python, which is false and sent it to the shell.

`os_source` closes the ergonomic gap that the wording alone could not:

- `os_source(path=..., first=, last=)` reads a file through
  `odoo.tools.file_open`, which is confined to the addons paths — a path
  outside them, or one climbing out with `..`, raises `FileNotFoundError`
  rather than reading. Absolute and module-relative paths both work, and the
  range is 1-based inclusive, like `sed`.
- `os_source(model=..., method=...)` reads through the *loaded registry*:
  `text` is the implementation that actually runs, and `overrides` is the
  chain of modules that define that method, in resolution order — first runs,
  last is the base, and `super()` walks the rest. Only classes with the method
  in their `__dict__` count: on `account.move.action_post` that is three
  modules against fifty-two in the MRO, and listing all fifty-two answers a
  question nobody asked. `module=` reads one link of the chain instead of the
  winner. This is the answer a filesystem cannot give, and the reason the
  shell shortcut is wrong rather than merely unsupported.
- `os_source(path=<a directory>)` lists every file under it with its line
  count, `__pycache__` and bytecode dropped. "What is in this module" is the
  question that precedes "read me line 363", and leaving it to the shell is
  what makes the shell the habit.

The snippet it runs is one function whose imports and locals stay inside it,
and which pops its own name from the session before doing anything — so a
read that raises leaves the workspace as clean as one that succeeds. It
returns the payload as a JSON string rather than printing it: this server's
stdout carries JSON-RPC, and the test that forbids `print(` anywhere in the
module is the reason the habit never starts.

## The instruction budget

A host delivers only the first **2048 characters** of an MCP server's
instructions. This is measured rather than documented: two different hosts
cut this server's text mid-sentence at exactly that offset, with a truncation
marker, and no resource or tool call could reach the remainder. At 16 kB the
server was sending eight times what arrives, and the loss was invisible from
this side — the daemon has no way to know what the model was shown.

The cost was not hypothetical. One agent built a `logging` handler to capture
a log that `os_exec` already returns; another ran a queue job through
`Job.load` because the two lines about `queue_job__no_delay` sat at offset
13 000. Both had read everything they were given.

The split that follows from the cap:

- `INSTRUCTIONS` (1.8 kB) carries only rules an agent would break without
  knowing they exist: one command per session, rollback as the default state,
  the commit grant and the difference between `commit_not_allowed` and
  `commit_forbidden`, ownership, and the paths and endpoints that are not
  theirs. It also names every help topic, so what is missing stays
  discoverable even when the text itself is cut.
- `HELP` holds everything longer than a rule, addressed by topic, and
  `os_help(topic)` fetches one. Read-only, opens no session, and cheaper than
  the workaround an agent invents when a rule was never shown to it.
- Per-tool guidance lives in that tool's `description`, which hosts deliver
  whole — verified up to ~1 kB, the length of `os_run_test`'s.
- The texts themselves — `INSTRUCTIONS`, `HELP` and the rules files — live in
  `odoo_sheller/guidance.py` and `odoo_sheller/rules/` with every tool written
  as a marker, `{{run_test}}`. The MCP server spells each as its `os_` tool
  (`render_for_mcp`); `GET /api/help` serves them with the markers left in,
  for a client that names its tools itself (`docs/container.md`). A golden
  test holds the MCP rendering to the text it had before the markers.

The test suite pins the cap (`INSTRUCTION_CAP`), that every topic is named in
the delivered text, and that nothing which used to be in the instructions was
deleted rather than moved.

## SQL through `psql`

`POST /api/psql` runs one transaction in a local container with no session
(`psql.py`, `Registry.run_psql`). The tool and its rules are in
`docs/agent-guide.md`; what it widens is in `docs/security.md`. The mechanism:

```
docker exec -i <container> python3 -c <script> <db> <read_only> <ms> <ms> <ms>
```

The script carries no secret and stays out of stdin, which is `psql`'s. It reads the
Odoo config by the probe's rules, prints `OSPSQL-PID <pid>` or `OSPSQL-MISSING <what>`,
and `execve`s `psql`, so the printed pid is the one to signal; killing a `docker exec`
client leaves its process running. The database and password travel by environment.
`PGOPTIONS` sets `statement_timeout`, `lock_timeout` and
`idle_in_transaction_session_timeout` so the server clears up on its own, past the
daemon's deadline by two seconds.

The daemon feeds it in two steps, with stdin open between them:

```
\set AUTOCOMMIT off
BEGIN READ ONLY;      (or BEGIN;)
<the agent's SQL>
;
\echo <nonce>-sql
```

The newline and `;` close the agent's text whatever it ended in: left open, `psql`
would hold it past the meta-command and send it joined to the next line. The nonce is
random per call and matched as a whole line. Its coming back means every statement
passed, since `ON_ERROR_STOP` ends `psql` at the first error. Only then does the daemon
write `COMMIT;` and `\echo <nonce>-commit`, or `ROLLBACK;`, and close stdin. `committed`
is true on the `COMMIT` tag followed by that second marker, even if the deadline then
passes before `psql` exits. It is false if `COMMIT` was never sent, or failed: exit 3
is `ON_ERROR_STOP` ending the script on the server's error. It is null otherwise, such
as a connection lost during `COMMIT`.

A call's journal is a file of its own (`psql_open`, `psql_sql`, `psql_result`). Its id
has no hyphen, because `session_id_of` reads the text after the filename's last one.
`target_from_records` looks for `session_open`, so it offers no reopen.

## What's deliberately not here

Outgoing HTTP call tracing, record-level "what changed" diffs, synchronous
execution of `with_delay` jobs, live streaming of output while a command runs,
Odoo in Docker on a remote server (an ssh card could carry a `docker exec -i`
Launch line; nothing verifies it), and Odoo 12 or older (13 and 14 are let
through, untested). None
of these are technically precluded by the protocol or the API — they're just
not built, and the UI doesn't pretend they exist.
