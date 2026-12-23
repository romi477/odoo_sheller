"""Spawning the process that runs the shell, and signalling it.

Three kinds of place, one mechanism. Locally that is `docker exec -i` into a
container; on odoo.sh it is `ssh -T` into a build; on a server someone wrote a
card for it is `ssh -T` with whatever that card says to become and to run.
Everything above this module — the frame protocol, the session state machine,
the bootstrap itself — is the same either way, because the design never
depended on anything they do differently.

Signals are the clearest case. Neither `docker exec -i` nor `ssh` without a
tty forwards a signal to the far side, so an interrupt was never sent down
the pipe: it goes as a separate `kill -<SIG> <pid>` using the pid the
bootstrap reported in its hello frame. Built for Docker, it transferred to
SSH unchanged.
"""

import asyncio
import contextlib
import os
import shlex
from dataclasses import dataclass
from pathlib import Path

from odoo_sheller.locate import LOCATE_SOURCE
from odoo_sheller.names import check_ssh_name
from odoo_sheller.paths import bootstrap_path
from odoo_sheller.protocol import FRAME_LINE_LIMIT
from odoo_sheller.recipe import HEREDOC_MARKER, Access, Launch, launch_script

# Prints `export PG…` lines for the database server a running Odoo was given.
DB_ENV_SOURCE = LOCATE_SOURCE + "\nexport_db_options()\n"

DOCKER = "docker"
ODOOSH = "odoosh"
SSH = "ssh"


def docker_bin() -> str:
    """The docker CLI on this host.

    A GUI app inherits a minimal PATH; Docker Desktop is not on it. The
    desktop wrapper resolves the binary and passes the path through
    ODOO_SHELLER_DOCKER. Default stays the name, so a terminal session
    is unchanged.
    """

    return os.environ.get("ODOO_SHELLER_DOCKER") or "docker"

# What odoo.sh calls its instances. Only this one has the production guard: an
# agent never writes to it, and a human only once, by typing its name.
PRODUCTION = "production"

def ssh_destination(build: object, host: object) -> str:
    """`build@host`, the one place either is allowed into an ssh argument."""

    return f"{check_ssh_name('build', build)}@{check_ssh_name('host', host)}"

# Multiplexed connections live here, beside the journals and the admin key.
_SSH_CONTROL = Path.home() / ".odoo-sheller" / "ssh-%C"

SSH_OPTS = (
    # No tty: a pty would merge the frame stream into the log stream, and the
    # split between them is the whole reason stdout can carry frames at all.
    "-T",
    # The daemon has no terminal to answer a password prompt on. Fail fast
    # rather than hang forever waiting for one.
    "-o", "BatchMode=yes",
    # A dead link should become EOF, which the session already treats as an
    # ordinary process death, instead of a wait with no end.
    "-o", "ServerAliveInterval=15",
    # Interrupt and kill each open a second connection. Measured against a
    # real odoo.sh build, a fresh handshake costs ~1.1s and a multiplexed one
    # ~0.13s — and 1.1s is precisely the latency this tool exists to remove.
    "-o", "ControlMaster=auto",
    "-o", f"ControlPath={_SSH_CONTROL}",
    "-o", "ControlPersist=300",
)


@dataclass(frozen=True)
class Target:
    """Where a session runs.

    One identity slot, read differently by kind: a container name locally, a
    build id on odoo.sh, the name on the card for a server reached by ssh.
    `database` and `odoo_bin` are the local half's to choose; on odoo.sh the
    instance dictates both and there is nothing to pick. An `ssh` target
    carries what its card said — already parsed, so that an interrupt later
    does not depend on a key file still being where it was.
    """

    kind: str = DOCKER
    container: str | None = None
    database: str | None = None
    odoo_bin: str | None = None
    build: str | None = None
    host: str | None = None
    # What the instance said it is: staging, production. Read from the build
    # itself at open time, never from whoever asked for the session — the two
    # differ by the digits in a build id, and this is what the commit guard
    # turns on.
    stage: str | None = None
    # The `ssh` kind only: the card's name, and its two fields, parsed.
    label: str | None = None
    access: Access | None = None
    launch: Launch | None = None
    # The id of the card a remote target was opened from. A card's name is free
    # text and can be renamed under a live session; its id is neither, so this
    # is what a screen matches a session to its card by.
    card_id: str | None = None
    # The local kind only: the config the probe found, handed to Odoo with -c.
    # Odoo by itself reads only ODOO_RC and ~/.odoorc, so a dev container's
    # /workspace/odoo.conf would go unread. Found once, by the probe that
    # listed the databases, and never looked up again at launch: a second
    # lookup could land elsewhere, or nowhere, and Odoo dial localhost.
    config: str | None = None

    @property
    def name(self) -> str | None:
        """The identity slot — a container name, a build id, or a card's name."""
        if self.kind == ODOOSH:

            return self.build
        if self.kind == SSH:

            return self.label

        return self.container

    @property
    def is_remote(self) -> bool:
        """Someone else's machine — so being the owner is not enough to write."""

        return self.kind != DOCKER

    @property
    def ssh_dest(self) -> str:
        """odoo.sh authenticates as the build; the host only routes there."""

        return ssh_destination(self.build, self.host)


def bootstrap_source() -> str:

    return bootstrap_path().read_text(encoding="utf-8")


def _script(target: Target, source: str) -> str:
    """The shell one-liner that hands stdin to the bootstrap on fd 3.

    `exec 3<&0` duplicates the command pipe before Odoo replaces its own
    stdin with the heredoc; Odoo reads the bootstrap, hits EOF, executes it,
    and the command channel survives on fd 3 for the life of the process.
    """
    if any(line.strip() == HEREDOC_MARKER for line in source.splitlines()):
        raise ValueError(f"bootstrap source contains the heredoc marker {HEREDOC_MARKER}")
    if target.kind == SSH:
        # Taken as written, plus `-d` when the card names a database. The
        # launch runs inside the card's own user switch, which is why the
        # script is assembled here and not before it.
        return launch_script(target.launch, f"{source}\n{HEREDOC_MARKER}\n")
    before = ""
    if target.kind == ODOOSH:
        # odoo.sh's own odoo-bin wrapper appends --database, --config,
        # --workers=0 and --no-http *after* whatever it is given, so a -d of
        # ours would be shadowed anyway. Passing one would only imply a
        # choice that does not exist: the build has exactly one database.
        launch = "odoo-bin shell"
    else:
        # The database server of an Odoo already running here, asked in the
        # container so its password stays there. fd 0 is the command pipe: the
        # lookup reads nothing from it.
        before = (
            f'eval "$(python3 -c {shlex.quote(DB_ENV_SOURCE)} </dev/null 2>/dev/null 3<&-)"; '
        )
        config = f"-c {shlex.quote(target.config)} " if target.config else ""
        launch = (
            f"{shlex.quote(target.odoo_bin)} shell {config}"
            f"-d {shlex.quote(target.database)} --no-http"
        )

    return (
        f'exec 3<&0; {before}exec {launch} <<"{HEREDOC_MARKER}"\n'
        f"{source}\n{HEREDOC_MARKER}\n"
    )


def build_command(target: Target, source: str) -> list[str]:
    script = _script(target, source)
    if target.kind == SSH:

        return target.access.ssh_argv(["sh", "-c", script], base=SSH_OPTS)
    if target.kind == ODOOSH:
        # `docker exec … sh -c script` hands argv straight over, but `ssh host
        # a b c` joins its arguments and the remote login shell parses the
        # result again. Quote once, for that one extra parse — the heredoc
        # does not survive getting it wrong in either direction.
        return ["ssh", *SSH_OPTS, "--", target.ssh_dest, f"sh -c {shlex.quote(script)}"]

    return [docker_bin(), "exec", "-i", target.container, "sh", "-c", script]


def signal_command(target: Target, pid: int, signal_name: str) -> list[str]:
    signal = [f"-{signal_name}", str(pid)]
    if target.kind == SSH:
        # As the user the session runs as: a signal to another user's process
        # is not delivered.

        return target.access.ssh_argv(["kill", *signal], base=SSH_OPTS)
    if target.kind == ODOOSH:

        return ["ssh", *SSH_OPTS, "--", target.ssh_dest, "kill", *signal]

    return [docker_bin(), "exec", target.container, "kill", *signal]


async def spawn(argv: list[str]) -> asyncio.subprocess.Process:

    return await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        limit=FRAME_LINE_LIMIT,
    )


# How long delivering one signal may take. `docker exec … kill` answers in a
# fraction of a second, a multiplexed ssh in about one; a wedged Engine or a
# dead link used to hold Interrupt — and the timeout path that sends one —
# for as long as it stayed wedged.
SIGNAL_TIMEOUT = 15.0


async def send_signal(
    target: Target, pid: int, signal_name: str, timeout: float = SIGNAL_TIMEOUT
) -> None:
    proc = await asyncio.create_subprocess_exec(
        *signal_command(target, pid, signal_name),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        raise TimeoutError(
            f"{signal_name} to pid {pid} was not delivered within {timeout:.0f}s"
        ) from None
