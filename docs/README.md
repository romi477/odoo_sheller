# Documentation

Everything here assumes you've read the top-level [README](../README.md):
how to run it, a first session, and the limitations live there.
This folder goes deeper on the parts worth explaining once, properly.

| Document | What it covers |
|---|---|
| [architecture.md](architecture.md) | How odoo-sheller actually works: the three processes, the wire protocol between daemon and container, the session state machine, and the journal format |
| [ui-guide.md](ui-guide.md) | Using the web UI screen by screen — Connect, Sessions, Journals — with every control and what it guarantees |
| [agent-guide.md](agent-guide.md) | Giving an AI agent access through the MCP server: the tool list, ownership and handover from the agent's side, running it under Claude Desktop |
| [api.md](api.md) | The HTTP and WebSocket API: every route, the keys, what a journal export carries |
| [container.md](container.md) | Running the daemon as a container: the runtime contract a caller codes against — flags, label, health, exit codes |
| [security.md](security.md) | The actual security model: what's protected, what deliberately isn't, and why journals aren't masked |
| [development.md](development.md) | Working on this repository: setup, running with reload, the test suites |
| [faq.md](faq.md) | Plain-language questions and answers, in English |
| [faq-ru.md](faq-ru.md) | То же самое по-русски |
| [desktop-app/architecture.md](desktop-app/architecture.md) | The macOS app on Tauri: what wraps the daemon, why the port is fixed, where the UI comes from, packaging and signing |
| [desktop-app/implementation.md](desktop-app/implementation.md) | Building it: stages with acceptance criteria, the changes this repository needs, and the test matrix |

## Where to start

- **Just want to run it?** The [README](../README.md) is enough — install,
  start the daemon, open the browser.
- **Want to understand what you're running before you trust it with a
  database?** [security.md](security.md), then [architecture.md](architecture.md).
- **Confused by something in the UI?** [ui-guide.md](ui-guide.md) documents
  every control; [faq.md](faq.md) / [faq-ru.md](faq-ru.md) answer the
  questions people actually ask.
- **Wiring up an agent?** [agent-guide.md](agent-guide.md).
- **Building the desktop app?** [desktop-app/architecture.md](desktop-app/architecture.md)
  for the design, [desktop-app/implementation.md](desktop-app/implementation.md)
  for the work.

[CHANGELOG.md](../CHANGELOG.md), at the repository root, tracks what shipped
in each version.
