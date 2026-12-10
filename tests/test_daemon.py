"""remote-exec-server --daemon / --stop / --status."""

from __future__ import annotations

import os
import stat
import subprocess
import time
from pathlib import Path

import pytest
from conftest import free_port, pid_alive, wait_until
from test_cli import SERVER, client

from remote_exec import daemon


def server(*args: str, cwd=None, **kwargs) -> subprocess.CompletedProcess:
    # Run in the isolated HOME so a default command log stays out of the repo.
    return subprocess.run([SERVER, *args], capture_output=True, text=True, timeout=60,
                          cwd=cwd or os.environ["HOME"], **kwargs)


@pytest.fixture
def bg(tmp_path):
    """Arguments for a background server on a free port; stopped at teardown."""
    port = free_port()
    args = ["--port", str(port), "--pid-file", str(tmp_path / "server.pid"), "--log-file", str(tmp_path / "server.log")]
    yield port, args
    server("--stop", *args)


def test_daemon_start_status_stop(bg, tmp_path):
    port, args = bg
    t0 = time.monotonic()
    r = server("--daemon", *args)
    assert r.returncode == 0, r.stderr
    assert time.monotonic() - t0 < 20  # returns instead of serving in the foreground
    assert "started in the background" in r.stdout
    pid = int((tmp_path / "server.pid").read_text())
    assert pid_alive(pid)

    # Detached: own session, no controlling terminal, stdio not inherited.
    with open(f"/proc/{pid}/stat") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    assert int(fields[3]) != os.getsid(0) and int(fields[4]) == 0  # session, tty_nr

    r = client(f"127.0.0.1:{port}", "echo hi")
    assert r.returncode == 0 and r.stdout == b"hi\n", r.stderr

    r = server("--status", *args)
    assert r.returncode == 0 and f"pid {pid}" in r.stdout

    log = (tmp_path / "server.log").read_text()
    assert "listening on" in log

    r = server("--stop", *args)
    assert r.returncode == 0 and "stopped" in r.stdout
    assert not pid_alive(pid)
    assert not (tmp_path / "server.pid").exists()
    assert server("--status", *args).returncode == 3
    assert "shutting down" in (tmp_path / "server.log").read_text()


def test_daemon_refuses_second_start(bg, tmp_path):
    _, args = bg
    assert server("--daemon", *args).returncode == 0
    pid = (tmp_path / "server.pid").read_text()
    r = server("--daemon", *args)
    assert r.returncode == 1 and "already running" in r.stderr
    assert (tmp_path / "server.pid").read_text() == pid


def test_daemon_reports_bind_failure(bg, tmp_path):
    port, args = bg
    assert server("--daemon", *args).returncode == 0
    other = tmp_path / "other.pid"
    r = server("--daemon", "--port", str(port), "--pid-file", str(other), "--log-file", str(tmp_path / "o.log"))
    assert r.returncode == 1 and "address already in use" in r.stderr
    assert not other.exists()


def test_foreground_bind_failure_is_clean(bg):
    port, args = bg
    assert server("--daemon", *args).returncode == 0
    r = server("--port", str(port))
    assert r.returncode == 1
    assert "address already in use" in r.stderr and "Traceback" not in r.stderr


def test_config_errors_are_reported_before_detaching(tmp_path):
    r = server("--daemon", "--port", str(free_port()), "--pid-file", str(tmp_path / "p"), "--max-concurrent", "0")
    assert r.returncode == 2 and "max_concurrent" in r.stderr
    assert not (tmp_path / "p").exists()


def test_default_paths_are_per_port(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert daemon.default_pid_file(50051) == tmp_path / "remote-exec" / "server-50051.pid"
    assert daemon.default_log_file(50052) == tmp_path / "remote-exec" / "server-50052.log"


def test_default_pid_and_log_file(tmp_path):
    port = free_port()
    env = {**os.environ, "XDG_STATE_HOME": str(tmp_path)}
    env_args = ("--token-file", str(tmp_path / "new-token"))  # missing: generated (and logged) at startup
    try:
        start_dir = tmp_path / "start-dir"
        start_dir.mkdir()
        r = server("-D", "--port", str(port), *env_args, env=env, cwd=start_dir)
        assert r.returncode == 0, r.stderr
        assert (tmp_path / "remote-exec" / f"server-{port}.pid").exists()
        log = tmp_path / "remote-exec" / f"server-{port}.log"
        text = log.read_text()
        assert "listening on" in text
        assert "generated a new token file" in text  # logged before detaching, still in the file
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        commands = tmp_path / "remote-exec" / f"commands-{port}.log"
        assert commands.exists() and str(commands) in r.stdout
        assert list(start_dir.iterdir()) == []  # nothing written to the directory it was started from
        assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
        assert f"--stop --port {port}" in r.stdout
        assert server("--status", "--port", str(port), env=env).returncode == 0
    finally:
        assert server("--stop", "--port", str(port), env=env).returncode == 0
    assert not (tmp_path / "remote-exec" / f"server-{port}.pid").exists()


def test_stale_and_foreign_pid_files(tmp_path):
    pid_file = tmp_path / "p"
    pid_file.write_text("999999999\n")
    assert daemon.running_pid(pid_file) is None
    ok, msg = daemon.stop(pid_file, timeout=1)
    assert ok and msg == "not running" and not pid_file.exists()

    # A live process that is not a remote-exec-server (pid reused) is never signalled.
    sleeper = subprocess.Popen(["sleep", "30"])
    try:
        pid_file.write_text(f"{sleeper.pid}\n")
        assert daemon.running_pid(pid_file) is None
        daemon.stop(pid_file, timeout=1)
        assert sleeper.poll() is None
    finally:
        sleeper.kill()
        sleeper.wait()


def test_stop_when_not_running(tmp_path):
    r = server("--stop", "--pid-file", str(tmp_path / "none.pid"))
    assert r.returncode == 0 and "not running" in r.stdout


def test_stop_does_not_generate_token(tmp_path):
    token = tmp_path / "token"
    server("--status", "--token-file", str(token), "--pid-file", str(tmp_path / "p"))
    assert not token.exists()


def test_mode_options_are_exclusive():
    r = server("--daemon", "--stop")
    assert r.returncode == 2 and "not allowed with" in r.stderr


def test_stop_kills_running_commands(bg, tmp_path):
    port, args = bg
    assert server("--daemon", *args).returncode == 0
    pidfile = tmp_path / "child"
    proc = subprocess.Popen(
        [str(Path(SERVER).parent / "remote-exec-client"), f"127.0.0.1:{port}",
         f"sleep 300 & echo $! > {pidfile}; wait"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert wait_until(lambda: pidfile.exists() and pidfile.read_text().strip(), 10)
    child = int(pidfile.read_text())
    assert server("--stop", *args).returncode == 0
    assert wait_until(lambda: not pid_alive(child), 15), "remote command survived --stop"
    proc.wait(10)
