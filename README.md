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

## Run it on macOS

You need Docker running and [uv](https://docs.astral.sh/uv/getting-started/installation/).
From a clone of this repository:

```bash
packaging/daemon.sh start
```

Then open <http://127.0.0.1:8765/web>. The first start also installs the
dependencies, and Python if it is missing.

There is a desktop app too, with a terminal under the UI, for Apple Silicon.
Building it needs Rust: see [odoo-sheller-app/README.md](odoo-sheller-app/README.md).

## Run it on Linux

You need the same two things, and `docker ps` has to work without `sudo`
([how](https://docs.docker.com/engine/install/linux-postinstall/)). Then the same
command:

```bash
packaging/daemon.sh start
```

## Run it in Docker instead

On either system, with Docker alone. The image is private, so run
`docker login ghcr.io` once, with a token that has `read:packages`.

```bash
packaging/docker.sh start
```

It cannot open odoo.sh builds or SSH servers. Without a clone, use the plain
`docker run` in [docs/container.md](docs/container.md).

## Everyday commands

| | |
|---|---|
| `packaging/daemon.sh status` | Is it running |
| `packaging/daemon.sh stop` | Stop it. Live sessions end, uncommitted work is discarded |
| `packaging/daemon.sh restart` | The same, then start again |
| `packaging/daemon.sh log` | Follow the log |
| `packaging/daemon.sh key` | The admin key, when the UI asks for it |
| `packaging/docker.sh stop` / `log` | The same for the container |

To update: `git pull`, `uv sync`, `packaging/daemon.sh restart`.

## First session

1. **Connect** lists your running containers. Pick a database, press **Open session**.
2. Type Python and run it with `Ctrl+Enter` (`⌘+Enter` on a Mac). `env` and `self`
   are Odoo's own, and variables stay between commands.
3. **Rollback** discards what you did, **Commit** keeps it.
4. **Journals** has every past session, with JSONL and Markdown export.

Every control is described in [docs/ui-guide.md](docs/ui-guide.md).

## Connect an AI agent

Add this to your agent's MCP config, with your own absolute path:

```json
{
  "mcpServers": {
    "odoo-sheller": {
      "command": "<project path>/.venv/bin/odoo-sheller-mcp",
      "args": []
    }
  }
}
```

An agent cannot commit until you allow it. Where that config lives for Claude, Codex,
Cursor and Zed, and the entry for the desktop app or the container:
[docs/agent-guide.md](docs/agent-guide.md#running-under-claude-desktop).

## Limitations

| | |
|---|---|
| Windows | Not supported |
| Desktop app | macOS on Apple Silicon only, and not notarized: macOS asks you to allow a downloaded copy |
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
