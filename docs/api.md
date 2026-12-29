# HTTP and WebSocket API

Interactive docs: [Swagger UI](http://127.0.0.1:8765/docs) (`/docs`), schema at
`/openapi.json`. The daemon prints both URLs at startup.

`/docs` is the one page here that is **not** self-contained: the swagger-ui
bundle is loaded from `cdn.jsdelivr.net`, so it needs network even though the
daemon does not. Offline, the page renders blank — read `/openapi.json`
instead. Everything under `/web` is local, CodeMirror included.

There is one HTTP/WebSocket API. The UI is a client of it; stage 2 must not
grow a second surface. `exec` blocks until the command finishes (default
ceiling five minutes, then `SIGINT` and `504`). `409` means busy or still
starting; `410` means the session is dead.

Writes carry the session's write key in `X-OS-Session-Key`; the key is returned
once, when the session is opened or handed over, and never listed again. Acting
on a session you own — including handing it over — needs nothing else.

Handing a session over leaves the old key valid for closing that session and for
taking it back — whoever started it can always stop it or reclaim it. It cannot
type: that check is against the current key alone.

`X-OS-Admin-Key` is for acting on a session you never owned — closing or
reclaiming somebody else's. Your own sessions, including ones you handed to an
agent, need nothing beyond the key you already hold: close, take back and grant
commit all work with it. The daemon prints it at startup and
keeps it in `~/.odoo-sheller/admin.key`; no endpoint serves it, because the UI sits
behind the same unauthenticated API and would hand it to anything that can fetch
a page. A browser tab reads it with `cat ~/.odoo-sheller/admin.key` and pastes
it once when the UI asks. The desktop app reads the same file after `/health`
and never asks. A dead session is exempt: reaping a corpse needs no key at all.
`403` means the key is missing or wrong; `423` means commit is not granted for
that session. See [docs/agent-guide.md](agent-guide.md).

A `504` does not free the session. `SIGINT` is a request, not a guarantee, so
the abandoned command may still hold the container: the session stays busy and
answers `409` until that command's result finally arrives. Use `interrupt`, or
`DELETE` to close or kill.

## Routes

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/health` | liveness and version; no session data, no admin key |
| `GET` | `/api/help` | the guidance an MCP agent is given — instructions, every topic with its SHA-256, the `markers` a client fills with its own tool names. No key, no state |
| `GET` | `/api/help/{topic}` | one topic; an alias resolves, an unknown one is `404 no_such_topic` with the list |
| `GET` | `/api/containers` | running containers, each with `agent_commit`: whether a human switched it on for agents |
| `GET` | `/api/agent-commit` | the local containers switched on for agents, `[{"container", "since"}]`. No key |
| `PUT` / `DELETE` | `/api/agent-commit/{container}` | switch a container on / off for agents; answers with the sessions whose right changed. Admin key |
| `POST` | `/api/probe` | probe one container |
| `GET` | `/api/targets` | the cards — remote instances a human wrote down — odoo.sh then ssh, each newest first. No key: a card's text is not what stands between a local caller and the server — opening it is what is guarded |
| `POST` | `/api/targets` | write a card down. `{"kind": "odoosh", "build", "host"}`, or `{"kind": "ssh", "name", "access", "launch", "stage"?}` — a server someone reaches by ssh: Access is how to arrive (`ssh -i KEY user@host sudo -n -u odoo -H`), Launch is what to run there (`/abs/python /abs/odoo-bin shell -c /abs/odoo.conf --no-http -d acme`; a database is named with `-d` here, and a request that still sends a `database` is a `422`), `stage` is `production` (the default; only a human commits, once, after typing the name) or `staging` (commit off until granted). A recipe the grammar refuses is `422` with `field`. Admin key |
| `PUT` / `DELETE` | `/api/targets/{id}` | change (only what is sent; `null` clears the database) / delete a card. Admin key |
| `POST` | `/api/targets/parse` | what an ssh recipe means, decoded — who it logs in as, what it becomes, what it runs, the assembled form — or every field that is wrong, at once. Touches no network, stores nothing. Admin key |
| `POST` | `/api/targets/probe` | ask an instance about itself, storing nothing. odoo.sh: `stage`, `db_name`, version. ssh: who the recipe lands as, where, which interpreter, whether the executable and the config are readable by that user, which Odoo — and the decoded `breakdown`. Admin key |
| `GET` | `/api/containers/{container}/tests` | test classes/methods in one addon (`?module=`), and `js`: its JS test files, whether the manifest bundles each, and the `run_test` body for its Hoot suite |
| `POST` | `/api/sessions` | open a session, wait for `hello`. A local container needs `container` and `database`; leave `odoo_bin` out and the daemon probes that container for it, refusing an unsupported one with a `422` before anything starts. `target_id` opens a card (`odoosh-<build>`, `ssh-<id>`) instead of a container; the instance dictates the database, and its stage is read from the instance itself, not from the request. Only a human opens a remote target: a request that names a card has to come from the UI (a browser puts the page's `Origin` on it — no key to type) or carry the admin key, and a bare `curl` is `403 needs_a_human`. Optional `client_token` is echoed back in the session description, so a client recognises its own `session_starting` among several. A session opened from a card names it as `target_id`, which is what a screen matches the two by — a card's name is free text and can be changed under a live session. An `agent` owner with `allow_commit: true` is a `403 needs_a_human` without the admin key. A process that dies before `hello` is a `410 session_did_not_start` whose message ends with what Odoo logged |
| `GET` | `/api/sessions` | live sessions |
| `GET` | `/api/sessions/{id}` | one session, with `js_tests`: whether a browser suite can run there; sent with `X-OS-Session-Key`, it adds `key_status` — `owner`, `former_owner` or `invalid` — for that key |
| `POST` | `/api/sessions/{id}/exec` | run code. `read_only: true` is the caller's word that it writes nothing: journalled with the flag, not counted in `pending_commands` |
| `POST` | `/api/sessions/{id}/run_test` | run a whole module's standard tests, one class or one method (`{"test": "module[.TestClass[.test_method]]"}`, optional `timeout`); stdout and Odoo's log lines come back separated, and `failed` lists each failing test as a spec to run again. A browser suite Odoo skipped is `success: false`, `error: "js_tests_skipped"` |
| `POST` | `/api/psql` | One transaction through `psql` in a local container, with no session needed (`sql`, then `container` and `database`, or `session_id`; `commit`, `timeout` up to 35 s). Read-only and rolled back unless a human turned on *agents may commit* and the call says `commit`. odoo.sh and SSH targets answer `psql_not_available` |
| `POST` | `/api/sessions/{id}/click_module` | Odoo's own clickbot over one installed module's menus only (`{"module": "my_module"}`, optional `login`, `debug` — on by default — and `timeout`, default 900 s), in a test transaction; booked as a run. `clickbot` names the menus `clicked`, `failed` with the reason, `unreached` and `hidden` from that user. Nothing is written to hide menus |
| `POST` | `/api/sessions/{id}/commit` | keep the transaction |
| `POST` | `/api/sessions/{id}/rollback` | discard the transaction |
| `POST` | `/api/sessions/{id}/interrupt` | `SIGINT` |
| `DELETE` | `/api/sessions/{id}` | close; `?force=true` kills |
| `POST` | `/api/sessions/{id}/owner` | hand the session over; rotates the write key. A current or former owner's key, or the admin key; handing it to a `human` takes a key issued to a human, or the admin key (`403 needs_a_human`). Body `{"owner": {"kind": "human"\|"agent", "label": "…"}}` — any other `kind` is a `422`, and an absent `label` becomes the kind, so `{"kind": "agent"}` is named `agent` rather than nothing |
| `POST` | `/api/sessions/{id}/policy` | grant or revoke `allow_commit`. A grant takes a key issued to a human, or the admin key (`403 needs_a_human`); revoking, any key that holds the session. `409` on revoking from a local human owner: the right only gates an agent there |
| `GET` | `/api/sessions/{id}/logs` | stderr tail |
| `GET` | `/api/sessions/{id}/history` | feed from the journal; a closed session answers `200` with `session.state: "gone"` and a `session.gone` object; `?logs=true` adds journalled stderr |
| `GET` | `/api/journals` | past sessions; each carries `lines` and `bytes`, the journal file's record count and size on disk |
| `GET` | `/api/journals/{id}` | export (`?fmt=jsonl` or `markdown`) |
| `DELETE` | `/api/journals/{id}` | unlink the file (admin); `409` if the session is still live. The id is matched exactly, never globbed |
| `WS` | `/ws/sessions` | `session_starting` (id assigned, still waiting for `hello`), `session_failed` (with `reason` — a start that never reached `hello`), `session_opened`, `session_closed`, plus owner/policy/state (`activity` on state events) |
| `WS` | `/ws/sessions/{id}` | state changes (`activity` names `exec` / `run_test` / `null`), process death, stderr, and `test_progress` while a test runs — the test asked for, the one running now, and started / failed / errored / skipped counts read off Odoo's log; `null` once the run is over |

## Example

With the daemon up:

```bash
curl -sS http://127.0.0.1:8765/api/containers
curl -sS -X POST http://127.0.0.1:8765/api/probe \
  -H 'Content-Type: application/json' \
  -d '{"container":"integra19"}'
curl -sS -X POST http://127.0.0.1:8765/api/sessions \
  -H 'Content-Type: application/json' \
  -d '{"container":"integra19","database":"integra_db_19_presta"}'
```

## Journal exports

Append-only JSONL per session:

`~/.odoo-sheller/journals/<date>-<container>-<db>-<id>.jsonl`

The file outlives both the session and the daemon. Export from the Journals
tab or `GET /api/journals/{id}`. See [security.md](security.md) before sharing.

Every way out carries the same metadata — session id, container, database, Odoo
and Python versions, in-container pid, opened/closed timestamps, command count,
whether anything was committed, and an `unmasked` flag:

| Route | Where the metadata sits |
|---|---|
| `GET /api/journals` | one object per session in the list |
| `GET /api/sessions/{id}/history` | the `session` key, journal facts overlaid with live state |
| `GET /api/journals/{id}?fmt=jsonl` | a first line `{"kind": "export_meta", …}`; the journal's own records follow untouched |
| `GET /api/journals/{id}?fmt=markdown` | a table at the top of the transcript |

Both exports also set `Content-Disposition`, so a saved file keeps the journal's
name rather than the session id alone.
