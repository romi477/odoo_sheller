# Security model

Read this before pointing odoo-sheller at anything you'd mind losing or
exposing. The short version is in the README; this is the reasoning behind
it.

## The core fact

odoo-sheller executes arbitrary Python as Odoo's superuser (`SUPERUSER_ID`)
against a real database. It is a debugging tool for a developer who already
has that level of access — through `docker exec` into their own container, or
through SSH into an odoo.sh build or a server they can already reach. It does not add a
new privilege, it just makes using an existing one faster. Every other
decision here follows from taking that seriously.

What changed when the second kind of target arrived is not the privilege but
*whose machine it is*. On a local container the database is yours and the
blast radius is your own dev data. On an odoo.sh build, or a server somebody
reaches over SSH, it may be a clone of production, or production itself. The sections below say which guarantees
that changes and which it does not.

## What is protected, and how

**Nothing is written unless you say so, explicitly, every time.** This is
the one architectural safety net and it is load-bearing: closing a session,
killing it, or letting the daemon die all discard whatever the session's
open transaction was holding. There is no autosave, no "save on exit". The
only way anything reaches the database is the **Commit** button (or
`os_commit` for an agent, which additionally requires a human to have
granted the right first). See [architecture.md](architecture.md#committing-and-rolling-back)
for exactly what commit and rollback each do to the ORM cache and why the
order matters.

**Session keys are an accident guard, not an access-control boundary.** The
daemon and every client of it (browser, agent) run as the same local user.
A write key stops one browser tab from accidentally typing into a session
another tab or an agent is using — it does not stop anyone who can already
run code on your machine, because they could just as easily open their own
session. Don't read more security into the key system than that.

Within that limit the keys do close the doors an agent would find first.
Every key is remembered with the kind of owner it was issued to, and the two
acts that lift an agent's commit gate need one issued to a human (or the
admin key): granting `allow_commit`, and handing a session to a human — whose
returned key types as a human, and a local human commits without asking.
Both used to accept the agent's own key. An agent's session cannot be opened
with the right already granted, either. What stays open is a program that
says it is a human when it opens a session of its own: the browser opens
sessions with no credential, and nothing tells the two apart.

**A standing grant on a local container is the one exception, and a human
makes it.** The card of a local container has a switch, *agents may commit*.
While it is on, every agent session on that container holds the right without
a grant per session — any agent, any database in it — until a human turns it
off. It exists for a tool a human drives that reopens its sessions over and
over: a migration that upgrades a database reopens its target before every
upgrade, and a click per session would be ceremony, not a decision. Turning it
on or off takes the admin key, the same as writing a card, and no MCP tool does
either; reading which containers are on needs no key, since it grants nothing.
What it widens is exactly that: an agent there commits without asking first.
What it never does:

- it never applies to a remote target. It is matched by target kind before any
  name: an odoo.sh build or an ssh card is never covered, whatever it is
  called — a card's name is free text and can equal a container's;
- it never lifts the production rule. Local targets have no stage today; if
  one ever has, `commit_forbidden` still wins;
- it never overrides `allow_commit: false` at open. That is a caller saying it
  does not want the right — a migration's read-only source side — and the
  switch honours it for the session's life: neither the open nor turning the
  switch on later gives it the right. A handover starts afresh.

Turning it off takes the right from every agent session on that container,
whatever gave it — a grant made in that session by hand included — so that
off leaves no agent able to commit there. A commit already past the check when
it went off finishes: the daemon cannot recall a write in flight, the same as
with a per-session revoke. The switch is keyed by the container's name, which
outlives `docker compose down/up`; a different container started later under
the same name inherits it. The journal of every session it changes records
the change and its reason, and a session that opened with the right says it
came from the container (`commit_grant`).

**`os_psql` is SQL with no session, and that switch decides what it may do.**
It exists for a registry that does not load and a session that is stuck. One call
is one transaction through `psql` in a local container. With the switch off it is
read-only and rolls back, and `commit=True` runs nothing. With the switch on,
`commit=True` commits once every statement has passed. A session's `allow_commit`
plays no part, in either direction. What this widens is a write with no session
around it, on a container a human has already opened.

An odoo.sh or SSH target is refused by its kind, before any command is built. The
tool takes no host, build or card, so such a target can only be named through a
session a human opened, and that session gets `psql_not_available`. Enabling
remote targets would be its own decision, and `commit_forbidden` would still have
to win on production.

`COMMIT` is written to `psql` only after the agent's SQL has finished. Nothing in
its input can reach a commit on its own, so a killed client or a dead daemon means
a rollback. The password goes from the Odoo config to `psql` by environment, inside
the container: never through argv, an answer or a journal.

The text is read first, and that reading is **an accident guard, not a boundary**,
in the same way that the session keys are:

- It refuses meta-commands, transaction control, `SET`, `DO`, `CREATE FUNCTION` and
  `CREATE PROCEDURE` (whose bodies it cannot read), `ALTER … SET` on a routine, a
  database, a role or the system (which outlives the call), `LOAD`, `COPY` to anywhere
  but stdout, control characters, `U&"..."` identifiers, an `E''` string continued
  on another line, and calls such as `set_config`, `dblink` and `pg_read_file`, and
  `UPDATE pg_settings`, which a rule turns into `set_config`. Without that last one, a
  call with the switch on could lift `statement_timeout`, or turn off
  `standard_conforming_strings` so that `psql` reads the following lines with backslash
  escapes while the guard read them without, and a `COMMIT` hidden in what the guard
  took for a string would end a dry run. It
  reads text as `psql`'s own lexer does, and a live test holds the two together. It does
  not read the bodies of functions, which is why it refuses creating one. A function already in the database that uses
  `dblink` can commit on another connection, from a read-only call.
- `db_user` is often a superuser in a local Postgres image. SQL there can do more
  than this list catches.
- `DROP TABLE` with `commit=True` on an opened container works, exactly as
  `env.cr.execute` followed by `os_commit` does today.
- Daemon and agent run as the same user, and `os_exec` reaches the same database.

**The admin key exists for the same reason, one level up.** It's needed to
act on a session you never owned, or to delete a journal file — actions
where "any local process can do this anyway" isn't quite true, because they
affect someone else's in-progress work. It is also what writes, changes,
deletes and probes a remote instance's card (`/api/targets`): a card is an
instruction to this machine to open an ssh connection somewhere, and the
daemon takes that instruction only from someone who can read a file a web page
cannot. Reading the list needs no key — it holds names, not secrets. It is never served by any API
endpoint: the daemon prints it once at startup and keeps it in
`~/.odoo-sheller/admin.key`, because an endpoint that returned it would hand
it to anything able to fetch a page from the same unauthenticated daemon.
It prints the key only to a terminal. When stdout is a file — the desktop
app's `daemon.log`, `docker logs`, a `nohup` redirect — it prints where the
key is kept instead: a log outlives the moment and is read by more than the
person at the keyboard. The file is created with mode `0600` in one step;
it used to be written first and narrowed after. It is written whole and then
linked into place, so it never exists without the key in it, and a daemon
that finds it empty stops and names it instead of running with a key nobody
was shown.

A browser tab is that kind of client. Read the file with
`cat ~/.odoo-sheller/admin.key` and paste it into the UI once — it's only asked
for when the daemon actually refuses something, never up front.

The desktop app is not. After `/health` answers it reads `admin.key` itself and
gives the framed page the value in a `postMessage` from the window's own page —
the frame has no Tauri IPC, and this is the same channel the menu already uses
for screen steps. The app never creates the file: a key it invented would not
match the one the daemon is holding. If the file is missing, the prompt is still
there. The MCP server still does not read it.

**The daemon answers only a request addressed to it.** Every HTTP route and
both WebSocket routes check, before any route runs, where the request says it
is going (`odoo_sheller/guard.py`):

- the `Host` must be `127.0.0.1`, `localhost` or `[::1]`, on any port — a `-p`
  mapping moves the port, never the name. Anything else is `foreign_host`
  (`403`). That includes `0.0.0.0`, which a page can fetch and which reaches a
  local service on some systems, and a request with no `Host` or two of them.
  This is what a DNS-rebinding page gets wrong: it names its own domain.
- an `Origin`, when there is one, must be the daemon's own — the same
  authority as the `Host`, not merely a loopback one: a dev server on port
  3000 is a different page. Anything else, `null` included, is
  `foreign_origin`. A WebSocket handshake is not subject to CORS, so for the
  event streams this check is the only thing between a page on another site
  and the daemon; a socket is refused at the handshake.

The UI — in a browser, or in the desktop app's frame — is served by the daemon
and so always passes. A client that is not a browser sends no `Origin`: the MCP
server, the app's supervisor, `curl`. What does not pass is a client that
reaches the daemon by another name, such as `host.docker.internal` from a
second container; that was never a supported way to reach it, and this makes
it fail loudly rather than work by accident.

This is a check on the *request*, not on the person, so it leaves everything
above untouched: keys are still an accident guard, and anyone who can run a
process on this machine can still send a request that passes. It is there for
the page in the browser.

**Anything that reaches `ssh` is a name first.** An odoo.sh `build` and `host`
become an `ssh` argument, and `ssh` reads an argument beginning with `-` as an
option — `-oProxyCommand=…` runs a command on the machine the daemon runs on.
Both are letters, digits, `.`, `_` and `-`, beginning with a letter or a digit
(`transport.check_ssh_name`), refused as `422` otherwise, and every `ssh`
command ends its options with `--` before the destination. Before 1.8.4 the
only thing in the way was a space in a neighbouring argument.

## What is deliberately *not* protected

**The daemon has no authentication and binds `127.0.0.1` only.** Anyone who
can reach the port can run code as your database's superuser. This is not a
gap to be filed as a bug — the daemon is not designed to be reachable from
anywhere but the machine it runs on, and it must never be exposed on a
network interface, tunnelled, or reverse-proxied. If a future version needs
to be reachable remotely, that needs a real authentication design first, not
a workaround.

**There is no guard on a local database.** The tool does not try to guess
whether a container's database looks like production: on your own machine, a
local database is not the one serving real traffic, and a guess would be
wrong in both directions.

**On odoo.sh there is a guard, because the instance says what it is.**
`$ODOO_STAGE` is readable over SSH before a session is opened, so the kind of
instance is a fact rather than a guess. The build's card may declare a stage
too, and the session goes by the stricter of the two: a human can put a
development build behind the production guard, and a card that says `staging`
cannot take that guard off a build that reports `production`. Three things
follow, and they are the whole of the remote safety story:

- **Only a human opens a remote target, from the UI.** Two things hold this.
  `os_open_session` takes a container, a database and an odoo_bin, and no host,
  build or card, so an agent using the tools has no way to *name* a remote
  instance: it reaches one only through a handover a human performed
  deliberately. And the daemon itself refuses `POST /api/sessions` that names a card
  unless it came from the page it serves — a browser puts that page's `Origin` on it,
  `curl`, `requests` and `httpx` put nothing — or carries the admin key
  (`403 needs_a_human`). The person at the UI is the admin already and types
  nothing. **What this is not:** a script can add that header. The daemon cannot
  tell a person's click from a script that imitates one, so this closes the road an
  agent takes without meaning to — `curl` with an id it read from the open list —
  and not one it walks on purpose, which only a boundary outside the daemon (the
  agent not being able to reach the port at all) would.
- **On a remote target, commit is off for everyone until granted.** Locally a
  human owner may commit at will, because they confirm each one in the UI and
  the flag exists to gate an agent. Owning the session is not the same as
  being entitled to write to someone's instance, so there the flag gates the
  human too.
- **On `production`, only a human writes, once, by typing its name.** An agent is
  refused with `commit_forbidden`, both at the commit and at the attempt to grant
  it the right, whoever asks: it prepares in a transaction that rolls back, hands
  the session over, and a human commits it — or does not. A human's grant takes
  the target's name, typed by them and checked by the session, and is for one
  commit: attempting one spends it (also when no answer came, since nobody knows
  whether the write happened), and so does a rollback or a handover, which end
  the transaction it was given for. The journal records the grant with the name
  that was typed, its spending, and the stage of every commit. Reading is
  untouched: `exec` and `rollback` work, because inspecting a production instance
  is the legitimate case. The gate is on the commit tool: code an agent runs
  through `exec` can still commit by itself (`env.cr.commit()`, or
  `button_immediate_upgrade()`, which does so on its own), because the daemon
  cannot tell what Python will do. Forbidding that is the agent's instructions'
  job — "never `env.cr.commit()` in code" — and the journal, which holds every
  `exec`'s code, is how it is checked afterwards; so an agent session on
  production is handed over only for data whose accidental write is survivable.
  This used to be refused outright, and on an ssh card
  that was one mislabelled stage away from nothing: a fix that had to be
  committed on a production server meant calling it "staging", and losing every
  signal that it is not. A guard that cannot be passed honestly is passed
  dishonestly.

**A server reached over SSH has the same three guards, with a different source of
truth, and one risk that is new.** Nothing on a plain server says what it is, so
the stage is *declared* by the human who writes the card, and defaults to
`production`, where only a human commits, once. `staging` is closed to commit until
granted, like an odoo.sh staging build. A stage is stored for this
kind and read from the instance for odoo.sh; for odoo.sh a stored stage would be a
caller-named one, which the guard must never trust. Only a human opens one:
`os_open_session` has no host, no build and no card, and `os_open_session(replace=…)`
on a session that ran remotely is refused.

**The new risk is on this machine, not on the server.** Until a card could name a
command line, the API let a caller run code *inside a container*. A field that
holds a command line makes it a way to run commands *on your own machine*: `ssh -o
ProxyCommand=…` executes locally. The daemon has no authentication, so every
layer below is independent of the others:

1. **The admin key** guards every card write, change, delete, probe and decode —
   the key is a file only your user reads, and a page in a browser cannot.
   Reading the list needs none, so the text of a card is not what stands between a
   local caller and the server; the key is what stands between a caller and *making*
   a card. Opening a session on one needs the page's `Origin` or the key (see the
   first guard above): there the cost of a key is paid on every open, by the person
   it is meant not to stop.
2. **A grammar, not a blacklist** (`recipe.py`). Access is `ssh`, a short list of
   options (`-i -p -l -J`, and `-o` with `Port IdentityFile User ProxyJump
   ConnectTimeout IdentitiesOnly`, plus `-T` and `-o BatchMode=yes`, which the daemon
   says itself and are dropped), a destination of letters, digits, `.`, `_` and
   `-` that cannot start with `-`, and optionally `sudo -n [-u USER] [-H]`.
   Everything else is refused with a message that says why, including `ProxyCommand`,
   `LocalCommand`, forwarding, `-F`, a pty, and anything that weakens host key
   checking: an unknown host key has to fail, loudly. `su`, `runuser` and `doas` are
   refused until someone checks that they keep fd 3.
3. **No local shell.** Each field is tokenised and every token re-quoted; the spawn
   is `create_subprocess_exec`. A `;` is a literal argument, never a second command.
4. **Host and Origin** (`guard.py`): the daemon answers only a request addressed to
   it, so a rebound or foreign page gets nowhere, whatever the cards say.
5. **A human reads a decoded breakdown before saving** — who it logs in as, to where,
   which user it becomes, what it runs — and again when a field changes. This is
   for the realistic vector: a recipe pasted from a chat or a wiki.
6. **A probe** shows who the recipe lands as and where before the first session.

What the validation is **not** for: the person who writes a recipe can already run
anything on their server, and the grammar does not stop them. It protects them from
typos and from text they did not write, and protects this machine from whatever
else can reach the port.

Things to know. A recipe may name root; Odoo as root writes root-owned files into the
filestore, which the odoo user then cannot read, so the form warns and does not
forbid. On a server where the `odoo` user is in the `sudo` group, code run in a
session may be able to `sudo` — one more reason commit and production default
closed. A remote session's journal holds that instance's data: the same trade-off as
odoo.sh, accepted the same way. No password is accepted in either field, and
`sshpass` is not in the grammar. The daemon never writes your `~/.ssh/config` or
`known_hosts`; the app only shows you what to add.

**The host key of a build is trusted on first sight, if you take the app's
suggestion.** `ssh` asks about an unknown host, and the daemon runs it with no
terminal to answer from, so the session dies on the question instead. The
desktop app's **Settings… → SSH** offers the two lines that answer it in
advance:

```
Host *.odoo.com
    StrictHostKeyChecking accept-new
```

That is trust on first use — the same trust a person grants by typing `yes` at
the prompt, granted without the prompt. A host whose key has *changed* since is
still refused, which is the case that would matter. The app only shows the
block: `~/.ssh/config` is yours, and nothing here writes to it.

The refusal codes differ on purpose. `commit_not_allowed` means ask the human
and then watch for the grant; `commit_forbidden` means nothing will ever
grant it to that caller (an agent, on production), and an agent that treated them
alike would poll forever.

**The daemon still never listens anywhere but `127.0.0.1`.** Reaching *out*
over SSH is not the same as being reachable: the connection is outbound, the
API surface is unchanged, and the rule above — never expose the port, never
tunnel *to* it — is exactly as absolute as it was.

### The containerized daemon

The same posture, with the boundary in a different place. Inside the container
the daemon binds `0.0.0.0` — the container's loopback is not what `-p` reaches —
so what keeps this API on the machine is the published port, and only that. Run
it as `-p 127.0.0.1:8765:8765`. Anything wider offers unauthenticated code
execution as `SUPERUSER_ID` to whatever can reach the port.

Mounting `docker.sock` gives the daemon the host's Docker Engine: every
container on the machine, not only Odoo ones, and the Engine socket is
root-equivalent on the host. This is equally true of the native daemon, which
runs as a user who can already do it. It is worth saying here because a
container looks like isolation and provides none of it in this direction.

Journals are unmasked, as everywhere else, and now arrive in the host's
`~/.odoo-sheller` through a bind mount. That is the intent — one place, whatever
started the daemon — and the same rule applies: review one before sharing it.

**Journals are unmasked.** This is the one that's easy to get burned by, so
it gets its own section.

## Journals: what's in them, and why they aren't scrubbed

Every session's journal (`~/.odoo-sheller/journals/*.jsonl`) records the full
code you ran and the full output it produced — stdout, the returned value,
tracebacks — in plain text, forever, until you delete the file yourself. If
your code reads an API key or a password out of the database and prints it,
returns it, or it shows up in a traceback, it is now sitting in that file
exactly as read. The directory is kept `0700` and each new file `0600`, so
other accounts on the machine cannot read it.

This isn't an oversight left for later — it's a genuinely harder problem
than it looks, and doing it badly is worse than not doing it. A naive
approach — mask any value under a dict key named `"password"` or `"key"` —
sounds reasonable and fails silently on real Odoo data: a webservice
integration once stored its key as `{"name": "key", "value": "sk_live_..."}`,
which a name-based filter walks right past, because the *value the field
means* isn't in a key called `key` — the field named `key` is a label, and
the secret is in the sibling field called `value`. Masking that correctly
means understanding the meaning of a field, not pattern-matching its name,
and that's a real piece of work, not a config flag. It isn't in this
version.

**A remote session's journal holds that instance's data, on your machine.**
This was weighed and accepted rather than overlooked. The reasoning: this is
a debugging tool pointed at our own staging builds, those instances and their
data are ours, and production access is not expected to be granted to it as a
matter of course — which is also why a commit there takes a typed name and is for
once, rather than a click. Paying for meaning-aware masking to protect our own staging data is
not worth it today.

Revisit that the moment this is pointed at an instance whose data is not
yours. The smaller of the remaining options is to drop payloads for remote
sessions — keep the code, the transaction boundaries and the test counters,
drop stdout, the returned value and the log. Test-result recovery survives
it, because what needs recovering is the counters and what is sensitive is
the log.

Until any of that, the practical rule is:

- Journals stay on your machine. They're excluded from version control by
  default (`~/.odoo-sheller/journals/` is outside any repo) — keep it that
  way.
- Before you export a transcript (`.jsonl` / `.md`) or copy one to share it —
  in a bug report, a chat message, anywhere — **read what you're about to
  send.** The UI warns you every time you export or delete, precisely
  because this is the one place a habit of clicking through warnings costs
  something real.
- Deleting a journal (the trash icon, or `DELETE /api/journals/{id}`) is
  permanent and needs the admin key for exactly this reason — it's the one
  irreversible file operation the API exposes.

## The desktop terminal

The daemon still only runs Python inside Odoo. The desktop app's terminal is
a different process: `$SHELL -l` as the user who launched the app, with the
same `PATH` they have in Terminal.app. Anything they can type there they can
type here — `docker`, `ssh`, a compiler, `rm`. Rollback, commit, session
keys and the production guard do not apply to it; those are properties of an
Odoo shell session.

Closing a tab reaps that shell. Quitting the app reaps every tab. The
daemon on 8765 is unchanged: it still binds loopback, it still discards
uncommitted work when it dies, and a remote target is still a human's to
open.

This is the one expansion of the attack surface the app adds. It is not a
sandbox, and it is not the Odoo REPL with a different font.

**It exists only in the desktop app**, in that app's own page, and that is a
boundary rather than a layout choice. Tauri matches a command against the
caller's origin: the capability declares no `remote`, so the page served from
`127.0.0.1:8765` — a remote origin, in a browser or in the app's own main
window — cannot call the terminal commands at all. That page is framed by the app's
window rather than navigated to, precisely so the terminal can sit beneath it
and still be on the other side of that line. Putting a terminal into the
framed page itself would mean either giving it IPC, which hands a shell to
anything that can reach the port, or shipping xterm.js inside the Python
package for a feature that could never work there.

The page that *can* call them draws its own confirmations, too. `window.confirm`
and `window.alert` do nothing in a WKWebView whose host does not implement the
WKUIDelegate panels, and the host here implements only two of them: for a
while the desktop app committed, and discarded uncommitted work, on a single
click with no question asked, because the browser dialog silently answered for
the user. Guards that can be absent without anyone noticing are not guards.

## Threat model, summarized

| Actor | Can do | Cannot do |
|---|---|---|
| Anyone on `127.0.0.1` | Open sessions, run arbitrary code, read/write the database (after Commit) | Anything requiring network access to the daemon — there isn't any |
| Whatever pastes a recipe into the form | Nothing: the form shows what the recipe means, and the grammar refuses what would act on this machine | Run a command locally through an ssh option, a quoted `;`, or `su`; weaken host key checking |
| A web page in your browser, on any site | Nothing: a request from it names another `Host`, or carries another `Origin`, and is refused as `foreign_host` or `foreign_origin` — a socket at the handshake | Reach the API or the event streams, or make the daemon run a command through an `ssh` argument |
| A browser tab that isn't a session's owner | Watch that session's output live | Type into it, commit, or grant itself commit rights |
| An agent with a session of its own | Run code, rollback, read journals it can reach; commit on a local container a human switched on for agents | Commit elsewhere without a human granting it first — a grant, or a handover to a human, made with its own key is refused as `needs_a_human`; turn the container switch on; act on a session it wasn't opened in or handed |
| An agent handed a remote session | Run code, run tests, rollback, read the instance | Open a remote target itself; commit until granted; commit at all on `production`, whoever grants what |
| Anyone holding the admin key | Act on any session or journal, including ones they don't own | Bypass Commit's requirement for a human confirmation on a human-owned session |
| Anyone using the desktop terminal | Run anything `$SHELL -l` can run, as the user who launched the app | Nothing the same user couldn't run in Terminal.app |

If your threat model includes "another user on this machine, or malicious
code already running as you," none of the above is a defense — at that
point the database itself is already compromised, with or without
odoo-sheller in the picture.
