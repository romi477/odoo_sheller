# Development

How it works inside is [architecture.md](architecture.md); what each module is
for is the table in [AGENTS.md](../AGENTS.md#modules). The desktop app has its own
[README](../odoo-sheller-app/README.md).

## Setup

```bash
uv sync
```

`uv.lock` pins the full dependency tree. Do not edit it by hand: after changing
`pyproject.toml`, run `uv lock` and commit both. Without uv:

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

## Running the daemon

```bash
uv run odoo-sheller --reload
```

| Flag | Default | |
|---|---|---|
| `--host` | `127.0.0.1` | Anything wider offers unauthenticated code execution to the network |
| `--port` | `8765` | |
| `--reload` | off | Restarts on a Python change. **Every restart ends every live session**: the daemon owns the pipes. `odoo_sheller/web/` is not watched: reload the page instead |

In the background it is [`packaging/daemon.sh`](../packaging/daemon.sh). To have
it from any directory, put an alias in `~/.zshrc` or `~/.bashrc`:

```bash
alias shellerd="<project path>/packaging/daemon.sh"
```

## Tests

```bash
# Unit tests (no Docker required)
uv run pytest -m "not e2e and not frozen and not container"

# Live Odoo 19 container
uv run pytest tests/test_e2e.py -v -m e2e

# Frozen daemon (after packaging/freeze.sh)
uv run pytest tests/test_frozen.py -v -m frozen

# Containerized daemon (after docker build -f packaging/docker/Dockerfile -t odoo-sheller:dev .)
uv run pytest tests/test_container.py -v -m container
```

Without uv, use `.venv/bin/pytest` the same way.

A bare `pytest` also collects the e2e, frozen and container tests. They need a running
target (defaults below). Creating and deleting records there is expected;
tests use the prefix `pt-e2e-` and clean up after themselves. Frozen tests
also need `packaging/dist/odoo-sheller/odoo-sheller` (or `ODOO_SHELLER_FROZEN`).

| Variable | Default |
|---|---|
| `PT_E2E_CONTAINER` | `integra19` |
| `PT_E2E_DB` | `integra_db_19_presta` |
| `PT_E2E_ODOO_BIN` | `/opt/odoo/odoo-bin` |
| `PT_E2E_NON_ODOO` | `odoo-postgres` |

```bash
PT_E2E_CONTAINER=integra19 \
PT_E2E_DB=integra_db_19_presta \
PT_E2E_ODOO_BIN=/opt/odoo/odoo-bin \
PT_E2E_NON_ODOO=odoo-postgres \
uv run pytest tests/test_e2e.py -v -m e2e
```

Lint:

```bash
uv run ruff check odoo_sheller tests
```

## When something looks wrong

| Symptom | Likely cause |
|---|---|
| Session hangs with no frames | Missing `flush()` after a bootstrap write, or a `print` that hit fd 1 before the dup |
| Interrupt does nothing | Signals must go to the in-container pid (`docker exec <container> kill -INT <pid>`), not the local `docker exec` client |
| Rollback raises a constraint error | `invalidate_all` was called with the default `flush=True` |
