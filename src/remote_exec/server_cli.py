"""``remote-exec-server`` command line: ``start``, ``stop``, ``status``, ``generate-token``."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Optional

import typer
from rich.panel import Panel
from rich.table import Table

from . import __version__, daemon
from .cmdlog import DEFAULT_COMMAND_LOG, DEFAULT_MAX_MB, CommandLog, RotatingLogHandler
from .config import (
    DEFAULT_PORT,
    ConfigError,
    format_address,
    load_server_config,
    split_host_port,
    validate_port,
)
from .policy import DEFAULT_TOOLS_FILE, PolicyError, PolicyProvider
from .security import DEFAULT_TOKEN_FILE, SecurityError, generate_token_file, is_loopback_host, read_secret_file
from .server import ServerSettings, serve
from .ui import err, error, escape, out, success

PROG = "remote-exec-server"
SERVER_HOST = "0.0.0.0"  # `start` serves other machines by default; a token is always required
EXIT_NOT_RUNNING = 3  # `status`, as in LSB init scripts

log = logging.getLogger("remote_exec.server")

DEFAULTS = {
    "host": SERVER_HOST,
    "port": DEFAULT_PORT,
    "max_concurrent": 32,
    "max_timeout": None,
    "shell": "",
    "kill_grace": 5.0,
    "log_level": "INFO",
    "log_file": None,
    "token_file": None,
    "tls_cert": None,
    "tls_key": None,
    "tls_client_ca": None,
    "allow_root": False,
    "listen": None,
    "tools": None,
    "command_log": None,  # default depends on the mode, see resolve_settings()
    "command_log_max_mb": DEFAULT_MAX_MB,
    "command_log_keep": 0,
    "no_command_log": False,
    "pid_file": None,
}


def resolve_options(args) -> dict:
    """Merge defaults, config file and command line, and validate them (no side effects)."""
    if getattr(args, "listen", None) and (getattr(args, "host", None) is not None
                                          or getattr(args, "port", None) is not None):
        raise ConfigError("--listen cannot be combined with --host/--port")
    # Precedence: defaults < config file < command line; "listen" expands to host+port.
    opts = dict(DEFAULTS)
    for layer in (load_server_config(args.config) if getattr(args, "config", None) else {}, vars(args)):
        layer = {k: v for k, v in layer.items() if v is not None and k != "config"}
        if layer.get("listen"):
            layer["host"], layer["port"] = split_host_port(str(layer.pop("listen")), DEFAULT_PORT)
        opts.update(layer)
    opts["port"] = validate_port(opts["port"])
    if opts["max_concurrent"] < 1:
        raise ConfigError("max_concurrent must be >= 1")
    if opts["max_timeout"] is not None and opts["max_timeout"] <= 0:
        raise ConfigError("max_timeout must be > 0")
    if bool(opts["tls_cert"]) != bool(opts["tls_key"]):
        raise ConfigError("--tls-cert and --tls-key must be given together")
    if opts["tls_client_ca"] and not opts["tls_cert"]:
        raise ConfigError("--tls-client-ca (mTLS) requires --tls-cert/--tls-key")
    if float(opts["command_log_max_mb"]) < 0.001:
        raise ConfigError("command_log_max_mb must be at least 0.001 (1 KiB)")
    if int(opts["command_log_keep"]) < 0:
        raise ConfigError("command_log_keep must be >= 0")
    return opts


def resolve_settings(args, opts: dict | None = None) -> tuple[ServerSettings, dict]:
    opts = opts or resolve_options(args)
    command_log = None
    if not opts["no_command_log"] and opts["command_log"] not in (False, ""):
        path = opts["command_log"]
        if path is None:  # not configured: next to the other daemon files, or in the current directory
            path = daemon.default_command_log(opts["port"]) if opts.get("daemon") else DEFAULT_COMMAND_LOG
        # Relative paths are relative to the directory the server is started from.
        command_log = os.path.abspath(os.path.expanduser(str(path)))

    token = load_or_create_token(opts["token_file"] or DEFAULT_TOKEN_FILE)
    settings = ServerSettings(
        host=str(opts["host"]), port=opts["port"], shell=opts["shell"] or "",
        max_concurrent=int(opts["max_concurrent"]), max_timeout=opts["max_timeout"],
        kill_grace=float(opts["kill_grace"]), token=token,
        tls_cert=opts["tls_cert"], tls_key=opts["tls_key"], tls_client_ca=opts["tls_client_ca"],
        tools_file=opts["tools"], tools_required=bool(opts["tools"]),
        command_log=command_log, command_log_max_mb=float(opts["command_log_max_mb"]),
        command_log_keep=int(opts["command_log_keep"]),
    )
    return settings, opts


def load_or_create_token(path: str | os.PathLike) -> str:
    """Read the token file, generating a new random token there first if it does not exist."""
    target = Path(path).expanduser()
    if not target.exists():
        try:
            generate_token_file(target)
            log.info("generated a new token file %s (mode 600); clients can fetch it with "
                     "`remote-exec-client add NAME --ssh HOST`", target)
        except SecurityError:
            if not target.exists():  # lost a race with another server creating it: use theirs
                raise
    return read_secret_file(target)


def check_safety(settings: ServerSettings, opts: dict) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0 and not opts["allow_root"]:
        raise SecurityError(
            "refusing to run as root: commands would execute with full privileges. "
            "Run as an unprivileged user (or pass --allow-root if you really mean it)."
        )
    if not settings.token:
        raise SecurityError("no authentication token configured")
    if not is_loopback_host(settings.host) and not settings.tls_cert:
        log.warning("TLS is disabled: traffic (including the token) is unencrypted; use only over a trusted/encrypted network such as WireGuard/Tailscale")


def setup_logging(level: str, log_file: str | os.PathLike | None, stderr: bool | int = True,
                  max_mb: float = DEFAULT_MAX_MB, keep: int = 0) -> None:
    """Log to stderr (all records, or only those >= ``stderr`` if it is a level) and/or ``log_file``."""
    handlers: list[logging.Handler] = []
    if stderr is not False:
        console = logging.StreamHandler(sys.stderr)
        if stderr is not True:
            console.setLevel(stderr)
        handlers.append(console)
    if log_file:
        handlers.append(RotatingLogHandler(log_file, int(float(max_mb) * 1024 * 1024), int(keep)))
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
        force=True,
    )


async def _run(settings: ServerSettings, on_started=None) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await serve(settings, stop, on_started)


def _pid_file(opts: dict) -> Path:
    return Path(opts["pid_file"]).expanduser() if opts["pid_file"] else daemon.default_pid_file(opts["port"])


def _log_file(opts: dict) -> Path:
    return Path(opts["log_file"]).expanduser() if opts["log_file"] else daemon.default_log_file(opts["port"])


def _setup_file_logging(opts: dict, log_file: Path | str | None, stderr: bool | int = True) -> None:
    setup_logging(opts["log_level"], log_file, stderr=stderr,
                  max_mb=opts["command_log_max_mb"], keep=opts["command_log_keep"])


def _start_foreground(settings: ServerSettings, opts: dict) -> int:
    if sys.stdout.isatty():
        out.print(_summary_panel(settings, opts, pid=None))
    try:
        asyncio.run(_run(settings))
    except OSError as exc:
        error(PROG, str(exc))
        return 1
    return 0


def _start_background(settings: ServerSettings, opts: dict) -> int:
    log_file = _log_file(opts)

    def run(notify: daemon.Notify) -> int:
        _setup_file_logging(opts, log_file, stderr=False)
        try:
            asyncio.run(_run(settings, on_started=lambda port: notify(None)))
        except Exception as exc:
            log.error("server failed: %s", exc)
            notify(str(exc))
            return 1
        return 0

    with err.status("Starting remote-exec-server...", spinner="dots"):
        ok, msg = daemon.start(_pid_file(opts), run)
    if not ok:
        error(PROG, f"{msg} (log: {log_file})")
        return 1
    out.print(_summary_panel(settings, opts, pid=int(msg)))
    return 0


def _summary_panel(settings: ServerSettings, opts: dict, pid: int | None) -> Panel:
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column(overflow="fold")
    listen = format_address(settings.host, settings.port)
    if settings.host in ("0.0.0.0", "::"):
        listen += f"  [dim](all interfaces; this host: {escape(socket.gethostname())})[/]"
    grid.add_row("Listening", listen)
    grid.add_row("PID", str(pid) if pid else "foreground (Ctrl-C to stop)")
    tls = "mTLS" if settings.tls_client_ca else "TLS" if settings.tls_cert else "[yellow]off[/] (use a trusted network/VPN)"
    grid.add_row("Encryption", tls)
    token = _show(Path(opts["token_file"] or DEFAULT_TOKEN_FILE).expanduser())
    grid.add_row("Token file", token + ("  [green](newly generated)[/]" if opts.get("token_created") else ""))
    log_file = _log_file(opts) if pid else opts["log_file"]
    grid.add_row("Server log", _show(log_file) if log_file else "stderr")
    grid.add_row("Command log", _show(settings.command_log) if settings.command_log else "disabled")
    grid.add_row("Connect", f"remote-exec-client add NAME --ssh {escape(socket.gethostname())}"
                 + ("" if settings.port == DEFAULT_PORT else f" --address {escape(socket.gethostname())}:{settings.port}"))
    if pid:
        grid.add_row("Stop", f"{PROG} stop{_same_args_hint(opts)}")
    title = "[bold green]remote-exec-server started[/]" if pid else "[bold green]remote-exec-server running[/]"
    return Panel(grid, title=title, title_align="left", border_style="green", expand=False)


def _show(path) -> str:
    """A path for display, with the home directory shortened to ~ (escaped for rich)."""
    text = str(path)
    home = os.path.expanduser("~")
    if text == home or text.startswith(home + os.sep):
        text = "~" + text[len(home):]
    return escape(text)


def _same_args_hint(opts: dict) -> str:
    if opts["pid_file"]:
        return f" --pid-file {escape(str(opts['pid_file']))}"
    return "" if opts["port"] == DEFAULT_PORT else f" --port {opts['port']}"


START_OPTIONS = (
    "host", "port", "listen", "config", "pid_file", "log_file", "log_level", "command_log",
    "command_log_max_mb", "command_log_keep", "no_command_log", "token_file", "tls_cert", "tls_key",
    "tls_client_ca", "allow_root", "tools", "shell", "max_concurrent", "max_timeout", "kill_grace",
)


def start_args(daemon: bool = False, **options) -> SimpleNamespace:
    """The `start` options as a namespace for resolve_options(); unset options are None.

    Flags that are off are None too, so that the config file can still turn them on.
    """
    unknown = set(options) - set(START_OPTIONS)
    if unknown:
        raise TypeError(f"unknown start option(s): {', '.join(sorted(unknown))}")
    values = {name: (options.get(name) or None) if isinstance(options.get(name), bool) else options.get(name)
              for name in START_OPTIONS}
    return SimpleNamespace(**values, daemon=daemon)


def _locate_opts(port, listen, config, pid_file) -> dict:
    """Options needed to find a background server (no token is read or created)."""
    try:
        return resolve_options(SimpleNamespace(port=port, listen=listen, config=config, pid_file=pid_file))
    except ConfigError as exc:
        error(PROG, str(exc))
        raise typer.Exit(2) from None


def _uptime(seconds: float) -> str:
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {secs}s"


# ---------------------------------------------------------------- command line

app = typer.Typer(
    name=PROG,
    help="remote-exec gRPC server: runs commands sent by remote-exec-client as the current (non-root) user.",
    no_args_is_help=True,
    add_completion=False,
    context_settings={"help_option_names": ["-h", "--help"]},
    rich_markup_mode="rich",
)

OPT_PORT = typer.Option("--port", "-p", help=f"TCP port [dim](default: {DEFAULT_PORT})[/]", show_default=False)
OPT_LISTEN = typer.Option("--listen", metavar="HOST:PORT", help="Shorthand for --host and --port.")
OPT_CONFIG = typer.Option("--config", metavar="FILE", help="YAML file with server settings (options override it).")
OPT_PID_FILE = typer.Option("--pid-file", metavar="FILE",
                            help=f"PID file of the background server [dim](default: {daemon.state_dir()}/server-PORT.pid)[/]")


def _version(value: bool) -> None:
    if value:
        out.print(f"{PROG} {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: Annotated[Optional[bool], typer.Option("--version", "-v", callback=_version, is_eager=True,
                                                    help="Show the version and exit.")] = None,
) -> None:
    pass


@app.command()
def start(
    host: Annotated[Optional[str], typer.Option(
        "--host", help=f"Address to bind; 127.0.0.1 for this machine only [dim](default: {SERVER_HOST})[/]",
        rich_help_panel="Listen address")] = None,
    port: Annotated[Optional[int], typer.Option(
        "--port", "-p", rich_help_panel="Listen address", help=f"TCP port [dim](default: {DEFAULT_PORT})[/]")] = None,
    listen: Annotated[Optional[str], typer.Option(
        "--listen", metavar="HOST:PORT", rich_help_panel="Listen address",
        help="Shorthand for --host and --port.")] = None,
    foreground: Annotated[bool, typer.Option(
        "--foreground", "-f", help="Run in the foreground instead of in the background (use this under systemd).")] = False,
    config: Annotated[Optional[str], OPT_CONFIG] = None,
    pid_file: Annotated[Optional[str], OPT_PID_FILE] = None,
    log_file: Annotated[Optional[str], typer.Option(
        "--log-file", metavar="FILE", rich_help_panel="Logging",
        help=f"Server log file, rotated like the command log [dim](default: {daemon.state_dir()}/server-PORT.log; "
             "with --foreground: stderr only)[/]")] = None,
    log_level: Annotated[Optional[str], typer.Option(
        "--log-level", rich_help_panel="Logging", help="DEBUG, INFO, WARNING or ERROR [dim](default: INFO)[/]")] = None,
    command_log: Annotated[Optional[str], typer.Option(
        "--command-log", metavar="FILE", rich_help_panel="Logging",
        help=f"File recording every command and its output [dim](default: {daemon.state_dir()}/commands-PORT.log; "
             f"with --foreground: ./{DEFAULT_COMMAND_LOG})[/]")] = None,
    command_log_max_mb: Annotated[Optional[float], typer.Option(
        "--command-log-max-mb", metavar="MB", rich_help_panel="Logging",
        help=f"Start a new command log / log file when it would exceed MB [dim](default: {DEFAULT_MAX_MB:g})[/]")] = None,
    command_log_keep: Annotated[Optional[int], typer.Option(
        "--command-log-keep", metavar="N", rich_help_panel="Logging",
        help="Keep only the N newest rotated command logs / log files [dim](default: 0 = all)[/]")] = None,
    no_command_log: Annotated[bool, typer.Option(
        "--no-command-log", rich_help_panel="Logging", help="Do not write a command log.")] = False,
    token_file: Annotated[Optional[str], typer.Option(
        "--token-file", metavar="FILE", rich_help_panel="Security",
        help=f"Bearer token clients must send; created with a random token if missing "
             f"[dim](default: {DEFAULT_TOKEN_FILE})[/]")] = None,
    tls_cert: Annotated[Optional[str], typer.Option(
        "--tls-cert", metavar="FILE", rich_help_panel="Security", help="Server TLS certificate (PEM).")] = None,
    tls_key: Annotated[Optional[str], typer.Option(
        "--tls-key", metavar="FILE", rich_help_panel="Security", help="Server TLS private key (PEM).")] = None,
    tls_client_ca: Annotated[Optional[str], typer.Option(
        "--tls-client-ca", metavar="FILE", rich_help_panel="Security",
        help="CA for client certificates; enables mTLS.")] = None,
    allow_root: Annotated[bool, typer.Option(
        "--allow-root", rich_help_panel="Security", help="Allow running as root (NOT recommended).")] = False,
    tools: Annotated[Optional[str], typer.Option(
        "--tools", metavar="FILE", rich_help_panel="Execution",
        help=f"tools.yaml with allowed/denied programs, reloaded when changed [dim](default: {DEFAULT_TOOLS_FILE} "
             "if it exists, else everything except ssh)[/]")] = None,
    shell: Annotated[Optional[str], typer.Option(
        "--shell", rich_help_panel="Execution",
        help="Shell used as '<shell> -c <command>' [dim](default: /bin/bash, else /bin/sh)[/]")] = None,
    max_concurrent: Annotated[Optional[int], typer.Option(
        "--max-concurrent", metavar="N", rich_help_panel="Execution",
        help="Max concurrently running commands [dim](default: 32)[/]")] = None,
    max_timeout: Annotated[Optional[float], typer.Option(
        "--max-timeout", metavar="SECONDS", rich_help_panel="Execution",
        help="Upper bound for command timeouts, also for commands without one.")] = None,
    kill_grace: Annotated[Optional[float], typer.Option(
        "--kill-grace", metavar="SECONDS", rich_help_panel="Execution",
        help="Seconds between SIGTERM and SIGKILL when stopping a command [dim](default: 5)[/]")] = None,
) -> None:
    """Start the server [dim](in the background unless --foreground)[/].

    Listens on 0.0.0.0:50051 by default. A bearer token is always required: if the
    token file does not exist yet, a random token is generated on first start.
    Clients fetch it with `remote-exec-client add NAME --ssh HOST`.
    """
    args = start_args(
        host=host, port=port, listen=listen, config=config, pid_file=pid_file, log_file=log_file,
        log_level=log_level, command_log=command_log, command_log_max_mb=command_log_max_mb,
        command_log_keep=command_log_keep, no_command_log=no_command_log, token_file=token_file,
        tls_cert=tls_cert, tls_key=tls_key, tls_client_ca=tls_client_ca, allow_root=allow_root,
        tools=tools, shell=shell, max_concurrent=max_concurrent, max_timeout=max_timeout, kill_grace=kill_grace,
        daemon=not foreground,
    )
    background = not foreground
    try:
        setup_logging(log_level or "INFO", None)
        opts = resolve_options(args)
        # Open the log file before anything is logged, so that startup messages (e.g. a newly
        # generated token file) also end up there, not only on the terminal.
        logfile = _log_file(opts) if background else opts["log_file"]
        if background:
            logfile.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # In the background the summary panel replaces the startup log lines on the terminal.
        _setup_file_logging(opts, logfile, stderr=logging.ERROR if background else True)
        token_path = Path(opts["token_file"] or DEFAULT_TOKEN_FILE).expanduser()
        opts["token_created"] = not token_path.exists()
        settings, opts = resolve_settings(args, opts)
        check_safety(settings, opts)
        PolicyProvider(settings.tools_file, required=settings.tools_required)  # validate tools.yaml early
        if settings.command_log:  # fail now, not on the first command, if the log is not writable
            CommandLog(settings.command_log, int(settings.command_log_max_mb * 1024 * 1024)).close()
    except (ConfigError, SecurityError, PolicyError, OSError) as exc:
        error(PROG, str(exc))
        raise typer.Exit(2) from None
    raise typer.Exit(_start_background(settings, opts) if background else _start_foreground(settings, opts))


@app.command()
def stop(
    port: Annotated[Optional[int], OPT_PORT] = None,
    listen: Annotated[Optional[str], OPT_LISTEN] = None,
    config: Annotated[Optional[str], OPT_CONFIG] = None,
    pid_file: Annotated[Optional[str], OPT_PID_FILE] = None,
) -> None:
    """Stop the background server [dim](running commands are terminated)[/].

    Pass the same --port/--listen/--config/--pid-file the server was started with.
    """
    opts = _locate_opts(port, listen, config, pid_file)
    pid_path = _pid_file(opts)
    pid = daemon.running_pid(pid_path)
    if pid is None:
        daemon.stop(pid_path, timeout=0)  # removes a stale pid file
        out.print(f"[yellow]●[/] remote-exec-server is not running [dim](port {opts['port']})[/]")
        raise typer.Exit(0)
    with err.status(f"Stopping remote-exec-server (pid {pid})...", spinner="dots"):
        ok, msg = daemon.stop(pid_path, timeout=float(opts["kill_grace"]) + 15)
    if not ok:
        error(PROG, msg)
        raise typer.Exit(1)
    success(f"Stopped remote-exec-server [dim](pid {pid}, port {opts['port']})[/]")


@app.command()
def status(
    port: Annotated[Optional[int], OPT_PORT] = None,
    listen: Annotated[Optional[str], OPT_LISTEN] = None,
    config: Annotated[Optional[str], OPT_CONFIG] = None,
    pid_file: Annotated[Optional[str], OPT_PID_FILE] = None,
) -> None:
    """Show whether the background server is running [dim](exit 0) or not (exit 3)[/]."""
    opts = _locate_opts(port, listen, config, pid_file)
    pid_path = _pid_file(opts)
    pid = daemon.running_pid(pid_path)
    if pid is None:
        out.print(f"[red]○[/] remote-exec-server is [bold]not running[/] [dim](port {opts['port']})[/]")
        raise typer.Exit(EXIT_NOT_RUNNING)
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row("Status", "[bold green]running[/]")
    grid.add_row("PID", str(pid))
    grid.add_row("Port", str(opts["port"]))
    try:
        started = pid_path.stat().st_mtime
        grid.add_row("Started", f"{datetime.fromtimestamp(started):%Y-%m-%d %H:%M:%S} "
                                f"[dim](up {_uptime(time.time() - started)})[/]")
    except OSError:
        pass
    grid.add_row("PID file", _show(pid_path))
    grid.add_row("Server log", _show(_log_file(opts)))
    out.print(Panel(grid, title="[bold]remote-exec-server[/]", title_align="left", border_style="green", expand=False))


@app.command("generate-token")
def generate_token(
    file: Annotated[Optional[str], typer.Argument(
        metavar="[FILE]", help=f"Token file [dim](default: {DEFAULT_TOKEN_FILE})[/]", show_default=False)] = None,
    force: Annotated[bool, typer.Option(
        "--force", help="Replace an existing token file (clients with the old token are locked out).")] = False,
) -> None:
    """Create a new random token file (mode 600), e.g. to rotate the token with --force.

    `start` creates the token file automatically if it is missing, so this is
    only needed to rotate the token or to create it in advance.
    """
    try:
        target = generate_token_file(file or DEFAULT_TOKEN_FILE, force=force)
    except SecurityError as exc:
        error(PROG, str(exc))
        raise typer.Exit(1) from None
    success(f"Token written to {escape(str(target))} [dim](mode 600)[/]")
    default = target == DEFAULT_TOKEN_FILE.expanduser()
    out.print("Next steps:")
    out.print(f"  server: {PROG} start" + ("" if default else f" --token-file {escape(str(target))}")
              + ("  [dim](restart it if it is running)[/]" if force else ""))
    out.print(f"  client: remote-exec-client add NAME --ssh {escape(socket.gethostname())}"
              + ("" if default else f" --remote-token-file {escape(str(target))}") + (" --force" if force else ""))


def main(argv: list[str] | None = None) -> int:
    try:
        app(args=argv, prog_name=PROG)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (0 if code is None else 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
