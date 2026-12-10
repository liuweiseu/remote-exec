"""``remote-exec-client`` command line entry point."""

from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys
from pathlib import Path

from . import __version__
from .add_server import AddServerError, add_server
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

PROG = "remote-exec-client"

EPILOG = f"""\
exit status:
  N     the remote command's exit status (128+N if killed by signal N)
  124   the command timed out (--timeout)
  126   the server's tools policy does not allow a program in the command
        (see the allow/deny lists shown by --ping)
  130   interrupted locally (Ctrl-C); the remote command is terminated
  255   remote-exec error: config, connection, authentication, or the command
        could not be started (message on stderr)

default config: {default_client_config_path()}  (override with --config or $REMOTE_EXEC_CONFIG)

examples:
  {PROG} fpga01 hostname
  {PROG} fpga01 --cwd /home/user/project "vivado -mode batch -source build.tcl"
  {PROG} fpga01 -e FPGA_PART=xcvu37p -e BUILD_MODE=release ./build.sh
  {PROG} gpu01 --timeout 60 -- nvidia-smi -L
  {PROG} --list
  {PROG} --add gpu01 --ssh user@gpu01.example.com -d "GPU computation (CUDA, Python)"
  {PROG} --install-skill        # teach Claude Code to use this tool
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=PROG,
        description="Run a shell command on a remote-exec-server and stream its stdout/stderr, "
        "exiting with the remote exit status (like ssh).",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("server", nargs="?", help="server name from the config, or HOST[:PORT] (default port 50051)")
    p.add_argument("command", nargs="*", help="command line; multiple words are joined with spaces (like ssh)")
    p.add_argument("-C", "--cwd", metavar="DIR", help="remote working directory (absolute, or ~/...)")
    p.add_argument("-e", "--env", metavar="KEY=VALUE", action="append", default=[],
                   help="set a remote environment variable (repeatable); bare KEY copies the local value")
    p.add_argument("-t", "--timeout", type=float, metavar="SECONDS",
                   help="kill the remote command (and its children) after SECONDS")
    p.add_argument("-c", "--config", metavar="FILE", help="client config file")
    p.add_argument("--connect-timeout", type=float, metavar="SECONDS",
                   help="max wait for the server to accept the command (default: 10)")
    p.add_argument("--verbose", action="store_true", help="print execution summary to stderr")
    p.add_argument("--list", action="store_true", help="list configured servers and exit")
    p.add_argument("--ping", action="store_true", help="check that SERVER is reachable and show its info")
    p.add_argument("--install-skill", nargs="?", const=str(DEFAULT_SKILL_DIR), metavar="DIR",
                   help=f"install the '{SKILL_NAME}' Claude Code skill as DIR/{SKILL_NAME}.md "
                   f"(default DIR: {DEFAULT_SKILL_DIR}) and exit")
    add = p.add_argument_group(
        "adding a server",
        "--add fetches the server's token over SSH, saves it as tokens/NAME.token next to the config "
        "and adds a NAME entry to the config, then checks the connection like --ping.")
    add.add_argument("--add", metavar="NAME", help="add server NAME to the client config and exit")
    add.add_argument("--ssh", metavar="[USER@]HOST", help="SSH destination to fetch the token from (default: NAME)")
    add.add_argument("--address", metavar="HOST[:PORT]",
                     help="where remote-exec-server listens (default: the SSH host name, port 50051)")
    add.add_argument("-d", "--description", default="", help="what the server offers; shown by --list")
    add.add_argument("--remote-token-file", metavar="PATH",
                     help="token file on the server (default: ~/.config/remote-exec/token)")
    add.add_argument("--no-ping", action="store_true", help="do not check the connection after adding")
    p.add_argument("--force", action="store_true",
                   help="with --install-skill: overwrite a modified skill; with --add: replace an existing server")
    p.add_argument("-v", "--version", action="version", version=f"%(prog)s {__version__}")
    return p


def do_install_skill(directory: str, force: bool) -> int:
    try:
        path, status = install_skill(directory, force=force)
    except SkillExistsError as exc:
        err(f"error: {exc}")
        return 1
    except OSError as exc:
        err(f"error: cannot install skill: {exc}")
        return 1
    if status == "unchanged":
        print(f"skill already up to date: {path}")
    else:
        print(f"skill {status}: {path}")
        print(f"Claude Code can now use it automatically, or invoke it with /{SKILL_NAME}")
    return 0


def do_add(args, parser: argparse.ArgumentParser) -> int:
    if args.server or args.command:
        parser.error("--add takes no SERVER or COMMAND")
    path = Path(args.config).expanduser() if args.config else default_client_config_path()
    ssh_target = args.ssh or args.add
    try:
        server = add_server(path, args.add, ssh_target, address=args.address, description=args.description,
                            remote_token_file=args.remote_token_file, force=args.force)
    except (AddServerError, ConfigError, SecurityError) as exc:
        err(f"error: {exc}")
        return EXIT_CLIENT_ERROR
    print(f"added {server.name}: {server.host}:{server.port} (token: {server.token_file}, config: {path})")
    if args.no_ping:
        return 0
    try:
        endpoint = load_client_config(path).resolve(server.name)
        return asyncio.run(_ping_only(endpoint, args.connect_timeout))
    except (RemoteExecError, SecurityError, ConfigError) as exc:
        err(f"warning: {server.name} was added, but the connection check failed: {exc}")
        err(f"hint: is remote-exec-server running on {server.host}:{server.port} and reachable from here? "
            f"Use --address to change the address, then check again with `{PROG} {server.name} --ping`")
        return EXIT_CLIENT_ERROR


async def _ping_only(endpoint, connect_timeout) -> int:
    async with RemoteExecClient(endpoint, connect_timeout=connect_timeout) as client:
        return await _ping(client)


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


def err(msg: str) -> None:
    print(f"{PROG}: {msg}", file=sys.stderr, flush=True)


def _write(stream):
    def write(data: bytes) -> None:
        stream.write(data)
        stream.flush()
    return write


def list_servers(config: ClientConfig) -> int:
    if not config.servers:
        where = config.path or default_client_config_path()
        print(f"no servers configured (config: {where})")
        return 0
    width = max(len(n) for n in config.servers)
    for name, ep in config.servers.items():
        line = f"{name:<{width}}  {ep.address}"
        if ep.description:
            line += f"  {ep.description}"
        print(line)
    return 0


async def _ping(client: RemoteExecClient) -> int:
    info = await client.server_info()
    print(f"{client.endpoint.name}: ok host={info.hostname} user={info.user} version={info.version} shell={info.shell}")
    print(f"  allowed programs: {', '.join(info.allowed_tools) or '(none)'}")
    print(f"  denied programs:  {', '.join(info.denied_tools) or '(none)'}")
    return 0


async def _execute(client: RemoteExecClient, args, command: str, env: dict[str, str]) -> int:
    result = await client.run(
        command, cwd=args.cwd, env=env, timeout=args.timeout,
        on_stdout=_write(sys.stdout.buffer), on_stderr=_write(sys.stderr.buffer),
    )
    name = client.endpoint.name
    if result.status == "timeout":
        err(f"{name}: {result.message or 'command timed out'}; remote process group terminated")
    elif result.status == "error":
        err(f"{name}: {result.message or 'remote execution failed'}")
    elif result.signal:
        err(f"{name}: remote command killed by signal {result.signal}")
    if args.verbose:
        dur = f"{result.duration:.3f}s" if result.duration is not None else "?"
        err(f"{name}: host={result.hostname} status={result.status} exit_code={result.exit_code} "
            f"duration={dur} id={result.execution_id}")
    return result.local_exit_code


async def _main_async(args, endpoint, command: str | None, env: dict[str, str]) -> int:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    # SIGTERM (e.g. from an agent's tool timeout) cancels the RPC cleanly so the
    # server kills the remote command right away.
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    async with RemoteExecClient(endpoint, connect_timeout=args.connect_timeout) as client:
        if args.ping:
            return await _ping(client)
        return await _execute(client, args, command, env)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_intermixed_args(argv)
    if args.install_skill:
        return do_install_skill(args.install_skill, args.force)
    if args.add:
        return do_add(args, parser)

    try:
        config = load_client_config(args.config)
        if args.list:
            return list_servers(config)
        if not args.server:
            parser.error("missing SERVER")
        command = " ".join(args.command)
        if not args.ping and not command.strip():
            parser.error("missing COMMAND")
        if args.timeout is not None and args.timeout <= 0:
            parser.error("--timeout must be > 0")
        env = parse_env(args.env)
        endpoint = config.resolve(args.server)
    except (ConfigError, SecurityError) as exc:
        err(f"error: {exc}")
        return EXIT_CLIENT_ERROR

    try:
        return asyncio.run(_main_async(args, endpoint, command, env))
    except KeyboardInterrupt:
        err("interrupted; remote command cancelled")
        return EXIT_INTERRUPTED
    except asyncio.CancelledError:
        err("terminated; remote command cancelled")
        return 128 + signal.SIGTERM
    except ServerUnavailable as exc:
        hint = ""
        if args.server not in config.servers and not any(c in args.server for c in ".:"):
            hint = f" ('{args.server}' is not a configured server name; config: {config.path or default_client_config_path()})"
        err(f"error: {exc}{hint}")
        return EXIT_CLIENT_ERROR
    except CommandRejected as exc:
        err(f"error: {exc}")
        return EXIT_REJECTED
    except (RemoteExecError, SecurityError) as exc:
        err(f"error: {exc}")
        return EXIT_CLIENT_ERROR
    except BrokenPipeError:
        # Local stdout closed (e.g. piped into `head`); the RPC was cancelled.
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 141


if __name__ == "__main__":
    sys.exit(main())
