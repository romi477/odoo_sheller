# odoo-sheller

Persistent Odoo shell proxy. Keeps a long-lived Odoo REPL alive inside a local
Docker container and exposes it over HTTP/WebSocket, so a web UI (stage 1) and
later an AI agent (stage 2) can run ORM code without paying registry startup on
every call.

**Status: implemented.** MVP runs: `python -m odoo_sheller` (add `--reload` for
development — it kills live sessions on every restart). Unit tests need no
Docker; `tests/test_e2e.py` runs against an Odoo container, `tests/test_frozen.py`
against a PyInstaller build of the daemon.

Since 1.6.0 there is also a macOS app in `odoo-sheller-app/` — a window and a
supervisor around the same daemon, plus a terminal dock. It adds no second
API. Its design is `docs/desktop-app/architecture.md`; the terminal is the one
thing that widens the attack surface, and `docs/security.md` says how.

| Document | What it holds |
|---|---|
| `docs/README.md` | index of everything below |
| `docs/architecture.md` | the design of record — protocol, session state machine, journal format |
| `docs/ui-guide.md` | UI behavior: screens, states, guarantees |
| `docs/api.md` | every HTTP and WebSocket route, the keys, journal exports |
| `docs/agent-guide.md` | MCP tool list, ownership from the agent's side, Claude Desktop wiring |
| `docs/container.md` | the containerized daemon: the runtime contract for whoever starts it |
| `docs/security.md` | the security model — what's protected, what isn't, and why |
| `docs/development.md` | setup, `--reload`, the test suites |
| `docs/faq.md`, `docs/faq-ru.md` | plain-language FAQ, English and Russian |
| `docs/desktop-app/` | the macOS app: design of record, and the staged work |
| `CHANGELOG.md` | what shipped in each version, newest first |

This file is the short version for working sessions. Where it and
`docs/architecture.md` disagree, `docs/architecture.md` wins.

## Why

Running `docker exec ... odoo-bin shell < script.py` per call costs ~1.4s of
registry load plus per-call boilerplate (temp file, flags, output markers, log
filtering). Over dozens of calls in one session that dominates. A persistent
session removes both: one startup, one namespace, explicit transaction control.

## Architecture

```
browser ──HTTP/WS──> daemon (host or container) ──pipe──> docker exec ──> odoo-bin shell
                     localhost:8765              stdin/fd3 + stdout      bootstrap loop
```

Only the daemon knows about pipes and framing. Browser and (later) agent speak
the same HTTP/WS API — there must never be a second API.

### Modules

| Module | Responsibility |
|---|---|
| `protocol.py` | frame encode/decode |
| `discovery.py` | list containers, probe one for odoo-bin / version / config / databases |
| `locate.py` | where odoo-bin and its config are, asked inside the container by every script sent there |
| `transport.py` | spawn process for a target, expose pipes, signal, kill |
| `bootstrap.py` | the loop that runs *inside* the container |
| `session.py` | one live session: state, request serialization, commit/rollback/close/interrupt |
| `registry.py` | sessions by id; opens a remote target by the id of its card |
| `targets.py` | the cards a human wrote down, in `~/.odoo-sheller/targets.json` |
| `recipe.py` | the grammar of an ssh card's two fields — parsed, whitelisted, never run |
| `rules/` | what each Odoo major expects of Python and XML, handed to the agent with a session |
| `guidance.py` | the instructions and help topics, tool names as `{{markers}}`; MCP renders them, `/api/help` serves them raw |
| `psql.py` | one transaction through `psql` with no session: the SQL guard, the script in the container, the two-step feed |
| `js_tests.py` | whether a session can run a browser suite, the JS part of a test listing, a skipped suite's reason |
| `names.py` | what may stand for a build or a host before ssh sees it |
| `guard.py` | the daemon answers only requests addressed to this machine (Host, Origin) |
| `journal.py` | append-only JSONL record of everything, per session |
| `api.py` | HTTP + WebSocket |
| `web/index.html` | UI, no build step (behavior spec: `docs/ui-guide.md`) |

Commands go over plain HTTP request/response — `exec` blocks until the command
finishes (default ceiling 5 min, then `SIGINT` and a timeout error). WebSocket
carries only what arrives on its own: state transitions, process death, stderr
lines. Busy or still starting is `409`, dead session is `410`.

## Core mechanism

Odoo's own `odoo-bin shell` does all setup — config parsing, registry, `env`,
rollback on exit. We do not reimplement any of it. We only take over the part
where it would start an interactive console.

Reference source: `/opt/odoo-src/odoo19/odoo/cli/shell.py`.

Facts it relies on (verified against Odoo 19):

- `shell.py:80-82` — when stdin is not a tty, `console()` does
  `exec(sys.stdin.read(), local_vars)`. This is the entry point for our loop.
- `shell.py:142-143` — namespace contains `env` and `self`.
- `shell.py:149` — `cr.rollback()` runs after the console returns, so dry-run
  by default is free.
- `shell.py:77` — `SIGINT` raises `KeyboardInterrupt`, which gives us a working
  "interrupt running command" button.
- `shell.py:63-67, 89` — the `--shell-file` flag exists but is only read in the
  tty branch. Unusable for us.
- `sql_db.py:240-245` — `with registry.cursor()` commits on clean exit. Together
  with `shell.py:149` that means a normal close discards uncommitted work, and a
  bootstrap crash rolls back.

Startup command shape:

```bash
docker exec -i <container> sh -c 'exec 3<&0; exec <odoo-bin> shell [-c <config>] -d <db> --no-http <<"OSBOOT"
<bootstrap source>
OSBOOT'
```

Before `exec <odoo-bin>` a local launch exports the `--db_*` a running Odoo was
given as `PG*` variables (`locate.py`), so a database server that is not in the
config still works and its password stays in the container.

`exec 3<&0` duplicates the docker exec stdin pipe to fd 3 before Odoo replaces
its own stdin with the heredoc. Odoo reads the bootstrap, hits EOF immediately,
executes it; the command pipe survives on fd 3. The bootstrap is passed inline
as a heredoc — nothing is copied into the container, nothing to clean up.

### Non-obvious constraints

- **stdout is frames only, stderr is Odoo logs.** The split is by stream, not by
  markers. The bootstrap takes a private dup of fd 1 and points fd 1 at stderr,
  so stray prints from Odoo or background threads cannot corrupt the stream.
- **stdout is block-buffered when not a tty.** Flush after every frame or the
  session hangs with no visible cause.
- **`bootstrap.py` runs in a foreign interpreter.** Stdlib only, no imports from
  this project, conservative syntax — container Python versions vary. A test
  must enforce this.
- **Transaction boundaries must invalidate the ORM cache, in the right order.**
  `cr.commit()` ends the transaction but leaves `env` holding stale values, so
  changes made meanwhile through the web UI stay invisible. Commit is
  `flush_all()` then `cr.commit()` then `invalidate_all(flush=False)`; rollback
  is `invalidate_all(flush=False)` then `cr.rollback()`. The `flush=False` is
  required — the default `True` would write out exactly what a rollback is about
  to discard (`odoo/orm/environments.py:357`).
- **Odoo 15 through 20.** The bootstrap is version-neutral by construction —
  it depends only on the non-tty `console()` branch and the names `env` /
  `self` — and those, the rollback around the console, `SIGINT`, and the
  cursor that commits on a clean exit are line-for-line the same in all six.
  15 through 19 are verified by live runs: session, exec, namespace,
  transactions (including a committed record read back from a second session),
  interrupt, and a real `run_test`. 20 is verified on a master container —
  which still calls itself 19.5, so it already passes the gate as a 19 —
  everything above except the committed record, which was not written to
  someone's migration database. `SUPPORTED_MAJORS` (and `UNTESTED_MAJORS`, 13 and 14, let through with a warning and never claimed) in `discovery.py` is the
  whole gate, and the probe refuses anything outside it at connect time
  rather than failing later.
- **What moved between versions is feature-detected, never keyed to a number.**
  The bootstrap asks the interpreter it is in, because the container is the
  only authority on what it has:
  - `env.flush_all()` / `env.invalidate_all(flush=False)` arrived in 16. Before
    that the same two things are `env['base'].flush()` and `env.clear()` —
    `Environment.clear` invalidates the cache and drops `tocompute` and
    `towrite`, so it discards rather than flushes, which is what a rollback
    needs.
  - `odoo/tests/shell.py` arrived in 17 and is byte-for-byte identical in 17,
    18, 19 and 20, so those call `run_tests` — but in 20 that file reads a
    `server.httpd` its own threaded server no longer has, so the bootstrap
    supplies one before calling it. For 15 and 16 there is no such file,
    but every primitive it is built from is older and unchanged, so
    `_os_run_tests_fallback` is that file's body against them. It drops the
    `odoo.cli.COMMAND != 'shell'` guard, because `odoo.cli` has no `COMMAND`
    before 17 and the shell is where we already are.
  - `OdooTestResult` lives in `odoo/tests/result.py` from 16, in
    `odoo/tests/runner.py` in 15; and there its counters are unittest's lists,
    not the `*_count` integers, so `_os_test_counts` prefers the integers and
    falls back to `len()`.
  - `run_suite` gained `global_report` in 16. `_os_run_suite` reads
    `run_suite.__code__.co_varnames` rather than trying the keyword and
    catching `TypeError`: a `TypeError` from inside a test looks identical and
    must not be retried as a signature mismatch.

## Session model

```
starting ──(hello)──> ready ──(exec)──> busy ──(result)──> ready
    │                   │                 │
    └───(died)──────────┴─────────────────┴──> dead
                        └──(close)──> closed
```

- `ready` is reached on the bootstrap's `hello` frame, never on a timer.
- One command at a time per session. A second command while `busy` is rejected,
  not queued — a queue would lie to the caller about ordering and timing.
- A command that hits its timeout keeps the session `busy`: `SIGINT` is a
  request, not a guarantee, so the command may still hold the container. The
  session returns to `ready` only when the late result arrives (journalled as
  `abandoned_result`). `close` is accepted even while busy.
- Many sessions, keyed by id, each with its own target. The UI drives one; the
  registry is plural from day one so stage 2 does not need a rewrite.
- Process death (container restart, crash, kill) is a normal outcome: EOF on
  stdout moves the session to `dead` and pending requests fail with the tail of
  stderr attached.
- Sessions cannot outlive the daemon. Daemon dies, pipe dies, container process
  dies.

## Target discovery

Local targets are discovered live, not configured. `docker ps` lists running
containers; a one-shot probe inside a chosen container reports odoo-bin path,
Odoo version, Python version, config file location, and database list (via
`psycopg2`, which any Odoo container has). Where odoo-bin and the config are is
`locate.py`, shared by every script sent into a container; the probe's config
travels with `odoo_bin` to the launch, which passes it with `-c`. The lookup: the usual paths, then a running Odoo's
command line, then a short bounded walk from the working directory and
`/workspace`-style roots. Then the user picks a database and connects. Last used target is remembered in `localStorage`.

Remote targets are *entered*, as cards a human wrote down, and kept by the
daemon in `~/.odoo-sheller/targets.json`. An odoo.sh build is a build id and a
host; a server reached over SSH is two fields — **Access**, how to arrive as the
right user (`ssh -i KEY user@host sudo -n -u odoo -H`, a *prefix*), and
**Launch**, what to run there (`/abs/python /abs/odoo-bin shell -c /abs/conf`) —
plus an optional database and a stage the human declares (default `production`).
`sudo` closes every fd above 2, so the script that does `exec 3<&0` runs
*inside* the user switch. Both fields are data: tokenised, whitelisted
(`recipe.py`), re-quoted token by token, never given to a local shell. A session
opens a card by `target_id`; writing, changing, probing a card needs the admin
key. Odoo 13 and 14 open with a warning and are not claimed.

## Journal

The daemon keeps an append-only JSONL file per session under
`~/.odoo-sheller/journals/`: session open with target and versions, every `exec`
with its code, every result in full, transaction boundaries, interrupts,
process death, and Odoo's stderr lines interleaved by time. It outlives both the
session and the daemon, and is exportable as raw JSONL or as a Markdown
transcript.

Every export carries session metadata (id, container, database, versions, pid,
timestamps, command count, committed flag): the JSONL stream gets an
`export_meta` first line, the Markdown transcript a header table, and
`/api/sessions/{id}/history` a `session` key. The file on disk is never
rewritten.

Truncation is a display concern only: the bootstrap caps payloads at a hard
ceiling to protect the pipe, the journal stores whatever arrived in full, and
the API shortens it for the UI. The full text is always recoverable from the
journal.

## MVP scope

In: discovery, connect, persistent REPL, frame protocol, commit / rollback /
close / interrupt / kill, stderr panel, web UI.

Out, deliberately deferred: outgoing HTTP tracing, `changed` record diffing,
synchronous `with_delay` execution, live streaming of output while a command
runs, and Odoo in Docker on a remote server (an ssh card's Launch line could be
`docker exec -i …`; nothing verifies it).

Since shipped past the MVP line: the MCP server; odoo.sh builds as a second kind
of target; and an Odoo installed on a server, reached over SSH, as a third — a
card a human writes, since a plain box cannot be discovered.

## Conventions

- Stage 1 is the web UI; stage 2 attaches an agent to the same API.
- Docs and specs in English. Discussion in this project happens in Russian.
- The native daemon is a plain venv on macOS; the only non-Python
  dependency is the `docker` CLI. It also ships as an image that mounts the
  host's Docker socket. Nothing is installed inside the target container —
  the bootstrap needs only `sh` and Odoo's own Python. If a system utility
  ever becomes necessary, reach for the image rather than grow host setup
  steps.

## Ownership (stage 2)

Sessions have an owner (`human` or `agent`) and a write key, returned once at
open or handover and required by `exec`, `commit`, `rollback`. The human is the
admin: they watch any session, interrupt, close and kill it, hand it around and
grant `allow_commit` — but never type into a session they do not own. Handover
keeps the process, namespace and open transaction; only the right to type moves.
`odoo_sheller/mcp.py` is the agent's client, over stdio, with no logic of its own.

A human may also switch a local container on for agents (*agents may commit*,
admin key, `agent_commit.py`): every agent session there then holds the right
until it is turned off; never on a remote target, and `allow_commit: false` at
open opts a session out.

Keys are an accident guard, not a security boundary: daemon and agent run as the
same user. Details: `docs/agent-guide.md`, `docs/architecture.md`.

## Security posture

This tool executes arbitrary code as `SUPERUSER_ID` against a real database.
Rollback is the default everywhere; commit is always an explicit, confirmed act.

- The daemon binds `127.0.0.1` only and has no authentication. Anyone who can
  reach the port can execute code. Never expose it.
- **Journals are unmasked.** They can contain credentials and API keys read out
  of the database. Masking must key off field meaning, not dict key names — a
  name-based filter once let a webservice key through a `{"name": "key",
  "value": ...}` structure and into a transcript in plain text. Proper masking
  is out of scope for the MVP, so journals stay local, stay out of git, and must
  be reviewed before being shared.
- Production guards exist only where the target says what it is. A local
  database is never guessed at. An odoo.sh build reports `$ODOO_STAGE`, and
  its card may declare a stage too — the stricter of the two wins, so a card
  can make a build production and never take production away. There: only a human opens a remote target (no MCP tool takes a host, a build or
  a card, and the daemon refuses an open that does not come from its own page —
  a bare `curl` — unless it carries the admin key), commit is off until granted even for a human
  owner, and on `production` an agent never writes (`commit_forbidden`): only a
  human owner commits there, after typing the target's name, and the grant is for
  one commit.
  A remote session's journal holding that instance's data was weighed and
  accepted; see `docs/security.md`.
