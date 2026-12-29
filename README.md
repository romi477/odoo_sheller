<p align="center"><img src="odoo_sheller/web/logo.svg" alt="odoo-sheller" width="128" height="128"></p>

# odoo-sheller

An Odoo shell that stays open. A small local daemon starts `odoo-bin shell` once
and keeps it alive, so each command runs at once instead of paying Odoo's startup
again. You use it from a browser; an AI agent uses the same sessions over MCP.

It reaches Odoo **15 through 20** in a local Docker container, on an odoo.sh build,
or on a server over SSH. Nothing is installed on the Odoo side.

> **Before you point it at real data.** It runs any Python as Odoo's superuser.
> Nothing is written until you press **Commit**. The daemon has no password and
> listens on `127.0.0.1` only: never expose its port. Session journals are kept
> unmasked in `~/.odoo-sheller/journals/`, so read one before you share it.
> More in [docs/security.md](docs/security.md).

## How it fits together

The **daemon** is the program: it holds the Odoo sessions and serves the UI on
<http://127.0.0.1:8765/web>. You look at it through a **browser** or through the
**desktop app**, which is a window around the same daemon with a terminal under it.
Both show the same sessions, and you need only one of them.

| | macOS | Linux |
|---|---|---|
| Daemon and a browser | [yes](#macos-daemon-and-a-browser) | [yes](#linux-daemon-and-a-browser) |
| Desktop app | [yes, you build it](#macos-desktop-app) | [no](#linux-desktop-app) |
| Daemon in Docker and a browser | [yes](#either-system-daemon-in-docker) | [yes](#either-system-daemon-in-docker) |

Not sure? Take the daemon and a browser: it is one command. Run everything below
from a clone of this repository.

## macOS: daemon and a browser

Needs Docker running and [uv](https://docs.astral.sh/uv/getting-started/installation/).

```bash
packaging/daemon.sh start
```

Open <http://127.0.0.1:8765/web>. The first start also installs the dependencies,
and Python if it is missing.

## macOS: desktop app

The daemon is inside the app, so there is nothing else to start. For Apple Silicon.

**1. Once, install the build tools:** uv, as above, [Rust](https://rustup.rs), and

```bash
xcode-select --install
```

```bash
cargo install tauri-cli --locked
```

**2. Build it and put it in `/Applications`:**

```bash
packaging/app.sh install
```

The first build takes minutes. Then open **odoo-sheller** like any other app; Docker
has to be running. To get a `.dmg` for somebody else instead, run
`packaging/app.sh dmg`.

If a daemon is already running, the app uses it and leaves it running when you quit.
Otherwise the app starts its own, and quitting stops it along with its sessions.

Shortcuts, settings and running it from source:
[odoo-sheller-app/README.md](odoo-sheller-app/README.md).

## Linux: daemon and a browser

Needs Docker, [uv](https://docs.astral.sh/uv/getting-started/installation/), and
`docker ps` working without `sudo`
([how](https://docs.docker.com/engine/install/linux-postinstall/)).

```bash
packaging/daemon.sh start
```

Open <http://127.0.0.1:8765/web>.

## Linux: desktop app

There is none yet. The browser shows the same UI; what you go without is the app's
built-in terminal, its menu shortcuts and its Settings window.

## Either system: daemon in Docker

If you would rather install nothing but Docker. The image is private, so run
`docker login ghcr.io` once, with a token that has `read:packages`.

```bash
packaging/docker.sh start
```

Open <http://127.0.0.1:8765/web>. This one cannot open odoo.sh builds or SSH servers.
Without a clone, use the plain `docker run` in [docs/container.md](docs/container.md).

## Everyday commands

For a daemon you started with a script. The desktop app looks after its own.

| | |
|---|---|
| `packaging/daemon.sh status` | Is it running |
| `packaging/daemon.sh stop` | Stop it. Live sessions end, uncommitted work is discarded |
| `packaging/daemon.sh restart` | The same, then start again |
| `packaging/daemon.sh log` | Follow the log |
| `packaging/daemon.sh key` | The admin key, when the UI asks for it |
| `packaging/daemon.sh mcp` | The entry for an AI agent's config |
| `packaging/docker.sh stop` / `log` | The same for the container |

To update, `git pull`, then:

- daemon: `uv sync` and `packaging/daemon.sh restart`
- desktop app: `packaging/app.sh install`

## First session

1. **Connect** lists your running containers. Pick a database, press **Open session**.
2. Type Python and run it with `Ctrl+Enter` (`⌘+Enter` on a Mac). `env` and `self`
   are Odoo's own, and variables stay between commands.
3. **Rollback** discards what you did, **Commit** keeps it.
4. **Journals** has every past session, with JSONL and Markdown export.

Every control is described in [docs/ui-guide.md](docs/ui-guide.md).

## Connect an AI agent

Claude, Cursor and other agents reach the daemon through a small MCP server that comes
with it. The daemon has to be running: an agent does not start it. An agent also cannot
commit until you allow it.

### On Linux, or on macOS with `daemon.sh`

After `packaging/daemon.sh start`, one command connects Claude Code:

```bash
claude mcp add --scope user odoo-sheller -- ~/.odoo-sheller/bin/odoo-sheller-mcp
```

or Codex:

```bash
codex mcp add odoo-sheller -- ~/.odoo-sheller/bin/odoo-sheller-mcp
```

For any other agent, print the entry and paste it into the agent's config:

```bash
packaging/daemon.sh mcp
```

| Agent | Config file, on Linux and macOS |
|---|---|
| Cursor | `~/.cursor/mcp.json` |
| Zed | `~/.config/zed/settings.json`, under `context_servers` instead of `mcpServers` |

### On macOS with the desktop app

Open **Settings… → MCP** in the app and press copy. It is the same entry that
`daemon.sh mcp` prints, so switching between the two changes nothing. The commands
above work too, once the app has been started.

### With the daemon in Docker

`command` is `docker`, and `args` is
`["exec", "-i", "odoo-sheller", "python", "-m", "odoo_sheller.mcp"]`.

More on each agent, Claude Desktop included:
[docs/agent-guide.md](docs/agent-guide.md#running-under-claude-desktop).

## Limitations

| | |
|---|---|
| Windows | Not supported |
| Desktop app | macOS on Apple Silicon only. Not notarized, so a downloaded `.dmg` is blocked until you [allow it](odoo-sheller-app/README.md#a-dmg-to-send-someone) |
| Linux | Tested on Debian. Not tested with SELinux (Fedora, RHEL) |
| Daemon in Docker | Local containers only: no odoo.sh, no SSH servers |
| Odoo 13 and 14 | Open with a warning, not fully tested. Older ones are refused |
| Commands | One at a time per session, five minutes at most by default. Output arrives when the command ends |
| Restarting the daemon | Ends every live session |
| Production, over odoo.sh or SSH | An agent never commits there; a human confirms each commit by typing the name |

## Documentation

| | |
|---|---|
| [UI guide](docs/ui-guide.md) | Every screen and control |
| [Agent guide](docs/agent-guide.md) | MCP setup, tools, handing a session over |
| [API](docs/api.md) | HTTP and WebSocket routes, keys, journal exports |
| [Container](docs/container.md) | Flags, health and exit codes of the image |
| [Security](docs/security.md) | What is protected and what is not |
| [Architecture](docs/architecture.md) | How it works inside |
| [Development](docs/development.md) | Setup, tests, troubleshooting |
| FAQ | [English](docs/faq.md), [Russian](docs/faq-ru.md) |
| [Changelog](CHANGELOG.md) | What shipped when |
