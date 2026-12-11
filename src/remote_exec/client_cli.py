"""``remote-exec-client`` command line: ``run``, ``list``, ``ping``, ``add``, ``install-skill``."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.table import Table

from . import __version__
from .add_server import AddServerError, add_server, ssh_config_hosts
from .client import (
    EXIT_CLIENT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_REJECTED,
    CommandRejected,
    RemoteExecClient,
    RemoteExecError,
    ServerUnavailable,
)
from .config import ClientConfig, ConfigError, default_client_config_path, load_client_config
from .security import SecurityError
from .skill import DEFAULT_SKILL_DIR, SKILL_NAME, SkillExistsError, install_skill
from .ui import err, escape, hint, out, success, warning
from .ui import error as _error

PROG = "remote-exec-client"


def error(message: str) -> None:
    _error(PROG, message)


EXIT_STATUS_HELP = """\
[bold]Exit status:[/]

  N      the remote command's exit status (128+N if killed by signal N)
  124    the command timed out (--timeout)
  126    the server's tools policy does not allow a program in the command (see `ping`)
  130    interrupted locally (Ctrl-C); the remote command is terminated
  255    remote-exec error: config, connection, authentication, or the command could not be started
"""

app = typer.Typer(
    name=PROG,
    help="Run shell commands on remote-exec servers and stream their output, like ssh.",
    epilog=f"Config: {default_client_config_path()} (override with --config or $REMOTE_EXEC_CONFIG)",
    no_args_is_help=True,
    add_completion=True,
    context_settings={"help_option_names": ["-h", "--help"]},
    rich_markup_mode="rich",
)


class State:
    config_path: str | None = None


state = State()


def _version(value: bool) -> None:
    if value:
        out.print(f"{PROG} {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    config: Annotated[Optional[str], typer.Option(
        "--config", "-c", metavar="FILE", help="Client config file.")] = None,
    version: Annotated[Optional[bool], typer.Option(
        "--version", "-v", callback=_version, is_eager=True, help="Show the version and exit.")] = None,
) -> None:
    state.config_path = config


def _config_path() -> Path:
    return Path(state.config_path).expanduser() if state.config_path else default_client_config_path()


def _load_config() -> ClientConfig:
    try:
        return load_client_config(state.config_path)
    except (ConfigError, SecurityError) as exc:
        error(str(exc))
        raise typer.Exit(EXIT_CLIENT_ERROR) from None


# ---------------------------------------------------------------- run


def parse_env(items: list[str]) -> dict[str, str]:
    env = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not key:
            raise ConfigError(f"invalid --env {item!r}, expected KEY=VALUE")
        if not sep:
            if key not in os.environ:
                raise ConfigError(f"--env {key}: not set in the local environment")
            value = os.environ[key]
        env[key] = value
    return env


def _write(stream):
    def write(data: bytes) -> None:
        stream.write(data)
        stream.flush()
    return write


async def _execute(client: RemoteExecClient, command: str, cwd, env, timeout, verbose: bool) -> int:
    result = await client.run(
        command, cwd=cwd, env=env, timeout=timeout,
        on_stdout=_write(sys.stdout.buffer), on_stderr=_write(sys.stderr.buffer),
    )
    name = client.endpoint.name
    if result.status == "timeout":
        error(f"{name}: {result.message or 'command timed out'}; remote process group terminated")
    elif result.status == "error":
        error(f"{name}: {result.message or 'remote execution failed'}")
    elif result.signal:
        warning(PROG, f"{name}: remote command killed by signal {result.signal}")
    if verbose:
        dur = f"{result.duration:.3f}s" if result.duration is not None else "?"
        err.print(f"[dim]{escape(name)}: host={escape(result.hostname or '')} status={result.status} "
                  f"exit_code={result.exit_code} duration={dur} id={result.execution_id}[/]")
    return result.local_exit_code


async def _with_client(endpoint, connect_timeout, action) -> int:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    # SIGTERM (e.g. from an agent's tool timeout) cancels the RPC cleanly so the
    # server kills the remote command right away.
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    async with RemoteExecClient(endpoint, connect_timeout=connect_timeout) as client:
        return await action(client)


def _call(config: ClientConfig, target: str, endpoint, connect_timeout, action) -> int:
    """Run ``action(client)`` and map failures to exit codes and messages."""
    try:
        return asyncio.run(_with_client(endpoint, connect_timeout, action))
    except KeyboardInterrupt:
        error("interrupted; remote command cancelled")
        return EXIT_INTERRUPTED
    except asyncio.CancelledError:
        error("terminated; remote command cancelled")
        return 128 + signal.SIGTERM
    except ServerUnavailable as exc:
        error(str(exc))
        if target not in config.servers and not any(c in target for c in ".:"):
            hint(f"'{target}' is not a configured server name (see `{PROG} list`; "
                 f"config: {config.path or default_client_config_path()})")
        return EXIT_CLIENT_ERROR
    except CommandRejected as exc:
        error(str(exc))
        return EXIT_REJECTED
    except (RemoteExecError, SecurityError) as exc:
        error(str(exc))
        return EXIT_CLIENT_ERROR
    except BrokenPipeError:
        # Local stdout closed (e.g. piped into `head`); the RPC was cancelled.
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 141


def complete_server(ctx: typer.Context, incomplete: str) -> list[tuple[str, str]]:
    """Shell completion for SERVER: configured server names, with their description or address."""
    path = ctx.find_root().params.get("config")
    try:
        config = load_client_config(path)
    except Exception:  # never break the user's shell over a bad config
        return []
    return [(name, ep.description or ep.address)
            for name, ep in sorted(config.servers.items()) if name.startswith(incomplete)]


def complete_ssh_host(incomplete: str) -> list[str]:
    """Shell completion for `add`: Host aliases from ~/.ssh/config."""
    return [h for h in ssh_config_hosts() if h.startswith(incomplete)]


ARG_SERVER = typer.Argument(metavar="SERVER", show_default=False, autocompletion=complete_server,
                            help="Server name from the config (see `list`), or HOST[:PORT] (default port 50051).")
OPT_CONNECT_TIMEOUT = typer.Option("--connect-timeout", metavar="SECONDS",
                                   help="Max wait for the server to accept the request [dim](default: 10)[/]")


@app.command(epilog=EXIT_STATUS_HELP)
def run(
    server: Annotated[str, ARG_SERVER],
    command: Annotated[list[str], typer.Argument(
        metavar="COMMAND", show_default=False,
        help="Command line, run as `bash -c COMMAND` on the server; several words are joined with spaces "
             "(like ssh). Put `--` before words that start with '-'.")],
    cwd: Annotated[Optional[str], typer.Option(
        "--cwd", "-C", metavar="DIR", help="Remote working directory (absolute, or '~/...' quoted).")] = None,
    env: Annotated[Optional[list[str]], typer.Option(
        "--env", "-e", metavar="KEY=VALUE",
        help="Set a remote environment variable (repeatable); a bare KEY copies the local value.")] = None,
    timeout: Annotated[Optional[float], typer.Option(
        "--timeout", "-t", metavar="SECONDS", help="Kill the remote command (and its children) after SECONDS.")] = None,
    connect_timeout: Annotated[Optional[float], OPT_CONNECT_TIMEOUT] = None,
    verbose: Annotated[bool, typer.Option("--verbose", help="Print an execution summary to stderr.")] = False,
) -> None:
    """Run COMMAND on SERVER, streaming its stdout/stderr; exits with the remote exit status.

    Examples:

      remote-exec-client run fpga01 --cwd /home/user/proj "vivado -mode batch -source build.tcl"

      remote-exec-client run gpu01 -e CUDA_VISIBLE_DEVICES=0 --timeout 600 "python train.py"

      remote-exec-client run gpu01 -- nvidia-smi -L
    """
    config = _load_config()
    line = " ".join(command)
    if not line.strip():
        error("empty COMMAND")
        raise typer.Exit(2)
    if timeout is not None and timeout <= 0:
        error("--timeout must be > 0")
        raise typer.Exit(2)
    try:
        environment = parse_env(env or [])
        endpoint = config.resolve(server)
    except (ConfigError, SecurityError) as exc:
        error(str(exc))
        raise typer.Exit(EXIT_CLIENT_ERROR) from None
    raise typer.Exit(_call(config, server, endpoint, connect_timeout,
                           lambda c: _execute(c, line, cwd, environment, timeout, verbose)))


# ---------------------------------------------------------------- list / ping


@app.command("list")
def list_servers() -> None:
    """List the configured servers and what they offer."""
    config = _load_config()
    if not config.servers:
        out.print(f"No servers configured [dim](config: {escape(str(config.path or default_client_config_path()))})[/]")
        out.print(f"Add one with: {PROG} add NAME --ssh [USER@]HOST -d \"what it offers\"")
        return
    if not out.is_terminal:
        # Plain aligned columns for scripts and agents.
        width = max(len(n) for n in config.servers)
        for name, ep in config.servers.items():
            out.print(escape(f"{name:<{width}}  {ep.address}" + (f"  {ep.description}" if ep.description else "")))
        return
    table = Table(box=None, header_style="bold", pad_edge=False)
    table.add_column("NAME", style="cyan", no_wrap=True)
    table.add_column("ADDRESS", no_wrap=True)
    table.add_column("DESCRIPTION")
    for name, ep in config.servers.items():
        table.add_row(escape(name), escape(ep.address), escape(ep.description))
    out.print(table)


async def _ping(client: RemoteExecClient) -> int:
    info = await client.server_info()
    ep = client.endpoint
    where = "" if ep.name == ep.address else f" ({escape(ep.address)})"
    success(f"[bold]{escape(ep.name)}[/]: reachable{where}")
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="bold", no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row("  host", escape(info.hostname))
    grid.add_row("  user", escape(info.user))
    grid.add_row("  version", escape(info.version))
    grid.add_row("  shell", escape(info.shell))
    grid.add_row("  allowed programs", escape(", ".join(info.allowed_tools) or "(none)"))
    grid.add_row("  denied programs", escape(", ".join(info.denied_tools) or "(none)"))
    out.print(grid)
    return 0


@app.command()
def ping(
    server: Annotated[str, ARG_SERVER],
    connect_timeout: Annotated[Optional[float], OPT_CONNECT_TIMEOUT] = None,
) -> None:
    """Check that SERVER is reachable and accepts the token; show its user, shell and allowed programs."""
    config = _load_config()
    try:
        endpoint = config.resolve(server)
    except (ConfigError, SecurityError) as exc:
        error(str(exc))
        raise typer.Exit(EXIT_CLIENT_ERROR) from None
    raise typer.Exit(_call(config, server, endpoint, connect_timeout, _ping))


# ---------------------------------------------------------------- add


@app.command()
def add(
    name: Annotated[str, typer.Argument(metavar="NAME", show_default=False, autocompletion=complete_ssh_host,
                                        help="Name for the server in the client config.")],
    ssh: Annotated[Optional[str], typer.Option(
        "--ssh", metavar="[USER@]HOST", autocompletion=complete_ssh_host,
        help="SSH destination to fetch the token from [dim](default: NAME)[/]")] = None,
    address: Annotated[Optional[str], typer.Option(
        "--address", metavar="HOST[:PORT]",
        help="Where remote-exec-server listens [dim](default: the SSH host name, port 50051)[/]")] = None,
    description: Annotated[str, typer.Option(
        "--description", "-d", help="What the server offers; shown by `list` and used by Claude to pick a server.",
        show_default=False)] = "",
    remote_token_file: Annotated[Optional[str], typer.Option(
        "--remote-token-file", metavar="PATH",
        help="Token file on the server [dim](default: ~/.config/remote-exec/token)[/]")] = None,
    force: Annotated[bool, typer.Option("--force", help="Replace an existing server with the same NAME.")] = False,
    no_ping: Annotated[bool, typer.Option("--no-ping", help="Do not check the connection after adding.")] = False,
    connect_timeout: Annotated[Optional[float], OPT_CONNECT_TIMEOUT] = None,
) -> None:
    """Add a server: fetch its token over SSH and write the client config.

    The token is saved as tokens/NAME.token (mode 600) next to the config, the
    entry is added without touching existing comments, and the connection is
    checked like `ping`.

    Example:  remote-exec-client add gpu01 --ssh user@gpu01.example.com -d "GPU computation (CUDA)"
    """
    path = _config_path()
    try:
        # No spinner here: ssh may prompt for a password or a host key confirmation.
        server = add_server(path, name, ssh or name, address=address, description=description,
                            remote_token_file=remote_token_file, force=force)
    except (AddServerError, ConfigError, SecurityError) as exc:
        error(str(exc))
        raise typer.Exit(EXIT_CLIENT_ERROR) from None
    success(f"Added [bold]{escape(server.name)}[/] → {escape(server.host)}:{server.port}")
    out.print(f"  token:  {escape(server.token_file)}")
    out.print(f"  config: {escape(str(path))}")
    if no_ping:
        return
    try:
        endpoint = load_client_config(path).resolve(server.name)
        code = asyncio.run(_with_client(endpoint, connect_timeout, _ping))
    except (RemoteExecError, SecurityError, ConfigError) as exc:
        warning(PROG, f"{server.name} was added, but the connection check failed: {exc}")
        hint(f"is remote-exec-server running on {server.host}:{server.port} and reachable from here? "
             f"Use --address to change the address, then check again with `{PROG} ping {server.name}`")
        raise typer.Exit(EXIT_CLIENT_ERROR) from None
    raise typer.Exit(code)


# ---------------------------------------------------------------- install-skill


@app.command("install-skill")
def install_skill_cmd(
    directory: Annotated[Optional[str], typer.Argument(
        metavar="[DIR]", show_default=False, help=f"Target directory [dim](default: {DEFAULT_SKILL_DIR})[/]")] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite a locally modified copy.")] = False,
) -> None:
    try:
        path, status = install_skill(directory or str(DEFAULT_SKILL_DIR), force=force)
    except SkillExistsError as exc:
        error(str(exc))
        raise typer.Exit(1) from None
    except OSError as exc:
        error(f"cannot install skill: {exc}")
        raise typer.Exit(1) from None
    if status == "unchanged":
        success(f"Skill already up to date: {escape(str(path))}")
    else:
        success(f"Skill {status}: {escape(str(path))}")
        out.print(f"Claude Code can now use it automatically, or invoke it with /{SKILL_NAME}")


install_skill_cmd.__doc__ = f"Install the '{SKILL_NAME}' Claude Code skill so Claude can use this tool."


def main(argv: list[str] | None = None) -> int:
    try:
        app(args=argv, prog_name=PROG)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (0 if code is None else 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
