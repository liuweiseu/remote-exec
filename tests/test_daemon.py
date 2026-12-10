"""remote-exec-server start (background) / stop / status."""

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


def server(*args: str, cwd=None, env=None, **kwargs) -> subprocess.CompletedProcess:
    # Run in the isolated HOME so a default command log stays out of the repo; a wide
    # terminal so rich never folds the paths printed in the summary panels.
    env = {**(env or os.environ), "COLUMNS": "500"}
    return subprocess.run([SERVER, *args], capture_output=True, text=True, timeout=60,
                          cwd=cwd or os.environ["HOME"], env=env, **kwargs)


class Bg:
    """A background server on a free port (loopback only), stopped at teardown."""

    def __init__(self, tmp_path):
        self.port = free_port()
        self.locate = ["--port", str(self.port), "--pid-file", str(tmp_path / "server.pid")]
        self.start = ["start", "--host", "127.0.0.1", *self.locate, "--log-file", str(tmp_path / "server.log")]


@pytest.fixture
def bg(tmp_path):
    b = Bg(tmp_path)
    yield b
    server("stop", *b.locate)


def test_daemon_start_status_stop(bg, tmp_path):
    port = bg.port
    t0 = time.monotonic()
    r = server(*bg.start)  # background is the default
    assert r.returncode == 0, r.stderr
    assert time.monotonic() - t0 < 20  # returns instead of serving in the foreground
    assert "remote-exec-server started" in r.stdout and f"127.0.0.1:{port}" in r.stdout
    assert "INFO" not in r.stdout + r.stderr  # log lines go to the log file, not the terminal
    pid = int((tmp_path / "server.pid").read_text())
    assert pid_alive(pid)

    # Detached: own session, no controlling terminal, stdio not inherited.
    with open(f"/proc/{pid}/stat") as f:
        fields = f.read().rsplit(")", 1)[1].split()
    assert int(fields[3]) != os.getsid(0) and int(fields[4]) == 0  # session, tty_nr

    r = client("run", f"127.0.0.1:{port}", "echo hi")
    assert r.returncode == 0 and r.stdout == b"hi\n", r.stderr

    r = server("status", *bg.locate)
    assert r.returncode == 0 and "running" in r.stdout and str(pid) in r.stdout

    log = (tmp_path / "server.log").read_text()
    assert "listening on" in log

    r = server("stop", *bg.locate)
    assert r.returncode == 0 and f"Stopped remote-exec-server (pid {pid}" in r.stdout
    assert not pid_alive(pid)
    assert not (tmp_path / "server.pid").exists()
    r = server("status", *bg.locate)
    assert r.returncode == 3 and "not running" in r.stdout
    assert "shutting down" in (tmp_path / "server.log").read_text()


def test_daemon_refuses_second_start(bg, tmp_path):
    assert server(*bg.start).returncode == 0
    pid = (tmp_path / "server.pid").read_text()
    r = server(*bg.start)
    assert r.returncode == 1 and "already running" in r.stderr
    assert (tmp_path / "server.pid").read_text() == pid


def test_daemon_reports_bind_failure(bg, tmp_path):
    assert server(*bg.start).returncode == 0
    other = tmp_path / "other.pid"
    r = server("start", "--host", "127.0.0.1", "--port", str(bg.port), "--pid-file", str(other),
               "--log-file", str(tmp_path / "o.log"))
    assert r.returncode == 1 and "address already in use" in r.stderr
    assert not other.exists()


def test_foreground_bind_failure_is_clean(bg):
    assert server(*bg.start).returncode == 0
    r = server("start", "--foreground", "--host", "127.0.0.1", "--port", str(bg.port))
    assert r.returncode == 1
    assert "address already in use" in r.stderr and "Traceback" not in r.stderr


def test_config_errors_are_reported_before_detaching(tmp_path):
    r = server("start", "--port", str(free_port()), "--pid-file", str(tmp_path / "p"), "--max-concurrent", "0")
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
        r = server("start", "--host", "127.0.0.1", "--port", str(port), *env_args, env=env, cwd=start_dir)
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
        assert "(newly generated)" in r.stdout
        assert f"remote-exec-server stop --port {port}" in r.stdout
        assert server("status", "--port", str(port), env=env).returncode == 0
    finally:
        assert server("stop", "--port", str(port), env=env).returncode == 0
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
    r = server("stop", "--pid-file", str(tmp_path / "none.pid"))
    assert r.returncode == 0 and "not running" in r.stdout


def test_stop_and_status_do_not_generate_token(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path)}
    for cmd in ("status", "stop"):
        server(cmd, "--pid-file", str(tmp_path / "p"), env=env)
    assert not (tmp_path / ".config").exists()


def test_stop_and_status_reject_start_options(tmp_path):
    r = server("stop", "--log-file", str(tmp_path / "x"))
    assert r.returncode == 2 and "No such option" in r.stderr


def test_stop_kills_running_commands(bg, tmp_path):
    port = bg.port
    assert server(*bg.start).returncode == 0
    pidfile = tmp_path / "child"
    proc = subprocess.Popen(
        [str(Path(SERVER).parent / "remote-exec-client"), "run", f"127.0.0.1:{port}",
         f"sleep 300 & echo $! > {pidfile}; wait"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert wait_until(lambda: pidfile.exists() and pidfile.read_text().strip(), 10)
    child = int(pidfile.read_text())
    assert server("stop", *bg.locate).returncode == 0
    assert wait_until(lambda: not pid_alive(child), 15), "remote command survived --stop"
    proc.wait(10)
