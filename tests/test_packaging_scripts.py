"""packaging/daemon.sh and packaging/docker.sh, run for real by /bin/sh.

The daemon script runs an actual daemon, on a free port and with a HOME of its
own: the pid file, the graceful stop and the refusal to touch somebody else's
daemon are the reasons it exists. The Docker script talks to a stub, so what is
checked is the command it builds.
"""

import json
import os
import re
import signal
import socket
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DAEMON = ROOT / "packaging" / "daemon.sh"
DOCKER = ROOT / "packaging" / "docker.sh"


def sh(script, *argv, env):
    return subprocess.run(
        ["/bin/sh", str(script), *argv],
        capture_output=True, text=True, env=env, check=False, timeout=60,
    )


@pytest.fixture
def home(tmp_path):
    if not (ROOT / ".venv" / "bin" / "odoo-sheller").exists():
        pytest.skip("no .venv in the checkout: the script would create one")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "ODOO_SHELLER_PORT": str(port)}
    yield env
    sh(DAEMON, "stop", env=env)


def pidfile(env):
    return Path(env["HOME"]) / ".odoo-sheller" / "daemon.pid"


def test_the_daemon_starts_once_answers_and_stops(home):
    assert "not running" in sh(DAEMON, "status", env=home).stdout
    started = sh(DAEMON, "start", env=home)
    assert started.returncode == 0, started.stdout + started.stderr
    assert f"http://127.0.0.1:{home['ODOO_SHELLER_PORT']}/web" in started.stdout
    pid = pidfile(home).read_text().strip()
    again = sh(DAEMON, "start", env=home)
    assert again.returncode == 0
    assert f"already running (pid {pid})" in again.stdout
    assert pidfile(home).read_text().strip() == pid
    assert len(sh(DAEMON, "key", env=home).stdout.strip()) > 20
    assert "stopped" in sh(DAEMON, "stop", env=home).stdout
    assert "not running" in sh(DAEMON, "status", env=home).stdout
    log = (Path(home["HOME"]) / ".odoo-sheller" / "daemon.log")
    assert log.stat().st_mode & 0o077 == 0
    assert "Application shutdown complete" in log.read_text()


def test_a_daemon_somebody_else_started_is_used_and_never_stopped(home):
    assert sh(DAEMON, "start", env=home).returncode == 0
    pid = int(pidfile(home).read_text())
    pidfile(home).unlink()
    try:
        started = sh(DAEMON, "start", env=home)
        assert started.returncode == 0
        assert "not started by this script" in started.stdout
        assert not pidfile(home).exists()
        stopped = sh(DAEMON, "stop", env=home)
        assert stopped.returncode == 1
        os.kill(pid, 0)
    finally:
        os.kill(pid, signal.SIGTERM)


def test_a_pid_reused_by_another_program_is_not_killed(home):
    """A pid file outlives a reboot; the number in it may be anybody's by then."""
    other = subprocess.Popen(["sleep", "60"])
    try:
        pidfile(home).parent.mkdir()
        pidfile(home).write_text(str(other.pid))
        sh(DAEMON, "stop", env=home)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_a_daemon_that_cannot_start_shows_why(home):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", int(home["ODOO_SHELLER_PORT"])))
        taken.listen()
        started = sh(DAEMON, "start", env=home)
    assert started.returncode == 1
    assert "address already in use" in started.stderr.lower()
    assert not pidfile(home).exists()


def test_the_agent_entry_is_the_one_the_desktop_app_shows(home):
    """One path to paste, whichever way the daemon is run: the app keeps a link
    there for its own bundle, and this makes the same one from the checkout."""
    shown = sh(DAEMON, "mcp", env=home)
    assert shown.returncode == 0, shown.stderr
    link = Path(home["HOME"]) / ".odoo-sheller" / "bin" / "odoo-sheller-mcp"
    assert json.loads(shown.stdout) == {
        "mcpServers": {"odoo-sheller": {"command": str(link), "args": []}}
    }
    assert link.resolve() == (ROOT / ".venv" / "bin" / "odoo-sheller-mcp").resolve()


def test_a_link_that_works_is_left_and_a_broken_one_is_replaced(home):
    link = Path(home["HOME"]) / ".odoo-sheller" / "bin" / "odoo-sheller-mcp"
    link.parent.mkdir(parents=True)
    app = Path(home["HOME"]) / "the-app-server"
    app.touch()
    link.symlink_to(app)
    sh(DAEMON, "mcp", env=home)
    assert link.resolve() == app.resolve()
    app.unlink()
    sh(DAEMON, "mcp", env=home)
    assert link.exists()


@pytest.fixture
def docker(tmp_path):
    """A docker that records what it was asked, and answers from the environment."""
    stub = tmp_path / "docker"
    stub.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$HOME/calls"\n'
        'case "$1 $2 $3" in\n'
        '  *Labels*) [ -n "$HAS" ] || exit 1; echo "$HAS" ;;\n'
        '  *State.Status*) [ -n "$HAS" ] || [ -f "$HOME/ran" ] || exit 1; echo "${STATE:-running}" ;;\n'
        '  *Health*) echo "${HEALTH:-healthy}" ;;\n'
        '  "run "*) [ -z "$RUN" ] || exit "$RUN"; touch "$HOME/ran" ;;\n'
        "esac\n"
    )
    stub.chmod(0o755)

    return {"PATH": f"{tmp_path}:{os.environ['PATH']}", "HOME": str(tmp_path)}


def calls(env):
    return (Path(env["HOME"]) / "calls").read_text()


def test_the_container_gets_everything_the_contract_requires(docker):
    result = sh(DOCKER, "start", env=docker)
    assert result.returncode == 0, result.stdout + result.stderr
    run = next(line for line in calls(docker).splitlines() if line.startswith("run "))
    project = (ROOT / "pyproject.toml").read_text()
    version = re.search(r'^version = "(.+)"', project, re.MULTILINE)[1]
    assert "-p 127.0.0.1:8765:8765" in run
    assert f"-v {docker['HOME']}/.odoo-sheller:/data/.odoo-sheller" in run
    assert ":/var/run/docker.sock " in run
    assert f"-e ODOO_SHELLER_UID={os.getuid()} -e ODOO_SHELLER_GID={os.getgid()}" in run
    assert run.endswith(f"ghcr.io/romi477/odoo-sheller:{version}")
    # Before Docker can create it, as root.
    assert (Path(docker["HOME"]) / ".odoo-sheller").is_dir()


def test_a_version_can_be_asked_for(docker):
    sh(DOCKER, "start", "1.12.0", env=docker)
    assert "odoo-sheller:1.12.0" in calls(docker)


def test_a_running_container_is_left_alone(docker):
    result = sh(DOCKER, "start", env={**docker, "HAS": "daemon"})
    assert result.returncode == 0
    assert "already running" in result.stdout
    assert "run -d" not in calls(docker)


def test_a_container_of_that_name_that_is_not_ours_is_never_removed(docker):
    env = {**docker, "HAS": "<no value>", "STATE": "exited"}
    for command in ("start", "stop"):
        assert sh(DOCKER, command, env=env).returncode == 1
    assert "rm " not in calls(docker)


def test_a_failed_run_leaves_no_container_behind(docker):
    """`docker run` on a taken port leaves one in `created`, and the next try
    then fails on the name instead."""
    result = sh(DOCKER, "start", env={**docker, "RUN": "125"})
    assert result.returncode == 1
    assert "rm odoo-sheller" in calls(docker)
