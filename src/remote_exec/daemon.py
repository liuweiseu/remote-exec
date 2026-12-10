"""Background mode for ``remote-exec-server``: ``--daemon``, ``--stop``, ``--status``.

``--daemon`` detaches with the classic double fork. The original process waits
on a pipe until the daemon reports that it is listening (or why it could not
start), so startup errors such as a busy port still reach the terminal and the
exit status. The daemon's PID is kept in a pid file, one per port by default,
which ``--stop`` and ``--status`` use.
"""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable
from pathlib import Path

PROCESS_MARKERS = (b"remote-exec-server", b"remote_exec")


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "remote-exec"


def default_pid_file(port: int) -> Path:
    return state_dir() / f"server-{port}.pid"


def default_log_file(port: int) -> Path:
    return state_dir() / f"server-{port}.log"


def default_command_log(port: int) -> Path:
    return state_dir() / f"commands-{port}.log"


def _is_server_process(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False  # another user's process: not ours to manage
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return True  # no /proc (not Linux): trust the pid file
    return any(m in cmdline for m in PROCESS_MARKERS)


def running_pid(pid_file: Path) -> int | None:
    """PID of the server recorded in ``pid_file`` if it is still running, else None."""
    try:
        pid = int(pid_file.read_text().strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 and _is_server_process(pid) else None


def _remove_pid_file(pid_file: Path, pid: int) -> None:
    try:
        if pid_file.read_text().strip() == str(pid):
            pid_file.unlink()
    except OSError:
        pass


Notify = Callable[[str | None], None]


def start(pid_file: Path, run: Callable[[Notify], int]) -> tuple[bool, str]:
    """Run ``run(notify)`` in a detached daemon process.

    ``run`` must call ``notify(None)`` once the server is listening, or
    ``notify(message)`` if it failed to start. Returns ``(ok, message)`` in the
    original process; never returns in the daemon.
    """
    if pid := running_pid(pid_file):
        return False, f"already running (pid {pid}, pid file {pid_file})"
    pid_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

    r, w = os.pipe()
    first = os.fork()
    if first:  # original process: wait for the daemon's report
        os.close(w)
        os.waitpid(first, 0)
        chunks = []
        while chunk := os.read(r, 4096):
            chunks.append(chunk)
        os.close(r)
        report = b"".join(chunks).decode(errors="replace")
        if report.startswith("ok "):
            return True, report[3:].strip()
        return False, report.strip() or "the server exited during startup"

    # First child: new session, then fork again so the daemon can never
    # reacquire a controlling terminal.
    try:
        os.close(r)
        os.setsid()
        if os.fork():
            os._exit(0)
    except BaseException:
        os._exit(1)

    # The daemon.
    code = 1
    reported = False

    def notify(error: str | None) -> None:
        nonlocal reported
        if reported:
            return
        reported = True
        msg = f"ok {os.getpid()}" if error is None else error
        try:
            os.write(w, msg.encode())
            os.close(w)
        except OSError:
            pass

    try:
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        os.close(devnull)
        tmp = pid_file.with_name(f".{pid_file.name}.{os.getpid()}")
        tmp.write_text(f"{os.getpid()}\n")
        os.replace(tmp, pid_file)
        code = run(notify)
    except BaseException as exc:  # noqa: BLE001 - report anything to the waiting parent
        notify(f"{exc}")
    finally:
        notify("the server exited during startup")
        _remove_pid_file(pid_file, os.getpid())
        os._exit(code)


def stop(pid_file: Path, timeout: float) -> tuple[bool, str]:
    """SIGTERM the server in ``pid_file`` and wait up to ``timeout`` seconds for it to exit."""
    pid = running_pid(pid_file)
    if pid is None:
        try:
            pid_file.unlink()  # stale
        except OSError:
            pass
        return True, "not running"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True, "not running"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_server_process(pid):
            _remove_pid_file(pid_file, pid)
            return True, f"stopped (pid {pid})"
        time.sleep(0.1)
    return False, f"pid {pid} did not exit within {timeout:g}s after SIGTERM"
