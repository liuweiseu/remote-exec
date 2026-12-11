"""``remote-exec-client add``: register a server in the client config.

The server's token is fetched over SSH (anyone who can log in there can read it
anyway), stored in its own private file next to the config, and a server entry
pointing at it is added to the config. The config file is edited as text so
existing comments and formatting are kept; the result is parsed and checked
before it replaces the original.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import DEFAULT_PORT, ConfigError, load_client_config, split_host_port
from .security import DEFAULT_TOKEN_FILE, write_private_file

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_PLAIN_RE = re.compile(r"[A-Za-z0-9_./~@-][A-Za-z0-9_./~@:-]*")
_TOP_KEY_RE = re.compile(r"(?P<key>[^\s#:][^:#]*?)\s*:(?:\s+(?P<value>[^#]*?))?\s*(?:#.*)?$")
SSH_TIMEOUT = 120


class AddServerError(Exception):
    pass


@dataclass
class NewServer:
    name: str
    host: str
    port: int = DEFAULT_PORT
    token_file: str = ""
    description: str = ""


# ---------------------------------------------------------------- ssh


def ssh_hostname(target: str) -> str:
    """The host name SSH really connects to for ``target`` (resolves ~/.ssh/config aliases)."""
    try:
        r = subprocess.run(["ssh", "-G", target], capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                key, _, value = line.partition(" ")
                if key == "hostname" and value.strip():
                    return value.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return target.rpartition("@")[2]


def ssh_config_hosts(path: Path | None = None, _seen: set | None = None) -> list[str]:
    """Concrete ``Host`` aliases from ``~/.ssh/config`` (and files it ``Include``s), for completion."""
    ssh_dir = Path("~/.ssh").expanduser()
    path = path or ssh_dir / "config"
    seen = _seen if _seen is not None else set()
    if path in seen:
        return []
    seen.add(path)
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    hosts: list[str] = []
    for line in lines:
        words = line.split("#", 1)[0].replace("=", " ", 1).split()
        if len(words) < 2:
            continue
        key = words[0].lower()
        if key == "host":
            hosts += [w for w in words[1:] if not any(c in w for c in "*?!")]
        elif key == "include":
            for pattern in words[1:]:
                pattern = os.path.expanduser(pattern)
                base = Path(pattern) if os.path.isabs(pattern) else ssh_dir / pattern
                for inc in sorted(base.parent.glob(base.name)):
                    hosts += ssh_config_hosts(inc, seen)
    return list(dict.fromkeys(hosts))


def _remote_path_arg(path: str) -> str:
    """Quote ``path`` for the remote shell, keeping a leading ``~/`` expandable."""
    if path == "~":
        return "~"
    if path.startswith("~/"):
        return "~/" + shlex.quote(path[2:])
    return shlex.quote(path)


def fetch_token_via_ssh(target: str, remote_token_file: str | None = None) -> str:
    """Read the server's token file over SSH. Prompts (password, host key) reach the terminal."""
    path = remote_token_file or str(DEFAULT_TOKEN_FILE)
    cmd = ["ssh", target, "cat " + _remote_path_arg(path)]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=SSH_TIMEOUT)
    except FileNotFoundError:
        raise AddServerError("ssh not found; install OpenSSH or configure the server manually") from None
    except subprocess.TimeoutExpired:
        raise AddServerError(f"ssh {target} timed out after {SSH_TIMEOUT}s") from None
    if r.returncode != 0:
        detail = r.stderr.decode(errors="replace").strip()
        msg = f"cannot read {path} on {target} via ssh (exit {r.returncode})"
        if detail:
            msg += f": {detail}"
        if "No such file" in detail:
            msg += ("\nhint: run `remote-exec-server start` on the server once (it creates its token file), "
                    "or pass --remote-token-file if the server uses another file")
        raise AddServerError(msg)
    token = r.stdout.decode(errors="replace").strip()
    if not token:
        raise AddServerError(f"{path} on {target} is empty")
    if any(c.isspace() for c in token) or not token.isprintable():
        raise AddServerError(f"{path} on {target} does not look like a token file")
    return token


# ---------------------------------------------------------------- config text


def _scalar(value: str) -> str:
    """Render a string as a YAML scalar that loads back as exactly that string."""
    if _PLAIN_RE.fullmatch(value):
        try:
            if yaml.safe_load(value) == value:
                return value
        except yaml.YAMLError:
            pass
    return json.dumps(value, ensure_ascii=False)  # a JSON string is a valid YAML double-quoted scalar


def _entry_lines(server: NewServer, indent: str) -> list[str]:
    inner = indent * 2
    lines = [f"{indent}{_scalar(server.name)}:", f"{inner}host: {_scalar(server.host)}"]
    if server.port != DEFAULT_PORT:
        lines.append(f"{inner}port: {server.port}")
    lines.append(f"{inner}token_file: {_scalar(server.token_file)}")
    if server.description:
        lines.append(f"{inner}description: {_scalar(server.description)}")
    return lines


def _is_top_level(line: str) -> bool:
    return bool(line) and not line[0].isspace() and not line.lstrip().startswith("#")


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def edit_config_text(text: str, server: NewServer, replace: bool) -> str:
    """Return ``text`` with ``server`` added under ``servers:`` (replacing an entry if ``replace``)."""
    lines = text.splitlines()
    if any(line.strip() in ("---", "...") or line.startswith("%") for line in lines):
        raise AddServerError("multi-document YAML configs are not supported; edit the file manually")

    start = None  # index of the top-level `servers:` line
    for i, line in enumerate(lines):
        if _is_top_level(line):
            m = _TOP_KEY_RE.match(line)
            if m and m.group("key").strip().strip("'\"") == "servers":
                start = i
                value = (m.group("value") or "").strip()
                if value in ("{}", "null", "~"):
                    lines[i] = "servers:"
                elif value:
                    raise AddServerError("'servers:' is written in flow style; edit the file manually")
                break

    if start is None:
        while lines and not lines[-1].strip():
            lines.pop()
        if lines:
            lines.append("")
        return "\n".join(lines + ["servers:", *_entry_lines(server, "  ")]) + "\n"

    end = len(lines)  # first line after the servers block
    for j in range(start + 1, len(lines)):
        if _is_top_level(lines[j]):
            end = j
            break
    block = range(start + 1, end)
    children = [j for j in block if _is_content(lines[j])]
    child_indent = min((_indent_of(lines[j]) for j in children), default=2) or 2
    indent = " " * child_indent

    if replace:
        for j in children:
            if _indent_of(lines[j]) != child_indent:
                continue
            m = _TOP_KEY_RE.match(lines[j].strip())
            if not (m and m.group("key").strip().strip("'\"") == server.name):
                continue
            if (m.group("value") or "").strip():
                raise AddServerError(f"server {server.name!r} is written in flow style; edit the file manually")
            stop = j + 1
            while stop < end and (not _is_content(lines[stop]) or _indent_of(lines[stop]) > child_indent):
                stop += 1
            while stop > j + 1 and not _is_content(lines[stop - 1]):  # keep trailing blanks/comments
                stop -= 1
            lines[j:stop] = _entry_lines(server, indent)
            return "\n".join(lines) + "\n"

    insert_at = max(children, default=start) + 1
    lines[insert_at:insert_at] = _entry_lines(server, indent)
    return "\n".join(lines) + "\n"


def _write_config(path: Path, text: str) -> None:
    """Atomically replace ``path`` (following symlinks), keeping its permissions."""
    if not path.exists():
        write_private_file(path, text, what="config")
        return
    real = path.resolve()
    mode = real.stat().st_mode & 0o7777
    fd, tmp = tempfile.mkstemp(dir=real.parent, prefix=f".{real.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, real)
    except BaseException:
        os.unlink(tmp)
        raise


def _home_relative(path: Path) -> str:
    home = Path.home()
    try:
        return "~/" + str(path.relative_to(home))
    except ValueError:
        return str(path)


# ---------------------------------------------------------------- main entry


def add_server(
    config_path: Path,
    name: str,
    ssh_target: str,
    *,
    address: str | None = None,
    description: str = "",
    remote_token_file: str | None = None,
    force: bool = False,
) -> NewServer:
    """Fetch the token over SSH, store it and add/replace ``name`` in the config."""
    if not NAME_RE.fullmatch(name):
        raise AddServerError(f"invalid server name {name!r}: use letters, digits, '.', '_' and '-'")
    config_path = Path(config_path).expanduser().absolute()
    config = load_client_config(config_path) if config_path.exists() else None
    if config and name in config.servers and not force:
        raise AddServerError(f"server {name!r} already exists in {config_path}; use --force to replace it")

    if address:
        host, port = split_host_port(address)
    else:
        host, port = ssh_hostname(ssh_target), DEFAULT_PORT
    if not host:
        raise AddServerError("cannot determine the server's host name; pass --address HOST[:PORT]")

    # Check the edit is possible before touching the server or any file.
    token_path = config_path.parent / "tokens" / f"{name}.token"
    server = NewServer(name=name, host=host, port=port, token_file=_home_relative(token_path),
                       description=description)
    original = config_path.read_text() if config_path.exists() else ""
    new_text = edit_config_text(original, server, replace=bool(config and name in config.servers))

    token = fetch_token_via_ssh(ssh_target, remote_token_file)

    # Validate the edited config before writing anything.
    fd, tmp = tempfile.mkstemp(suffix=".yaml")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(new_text)
        check = load_client_config(tmp)
    except ConfigError as exc:
        raise AddServerError(f"could not update {config_path} safely ({exc}); edit it manually") from exc
    finally:
        os.unlink(tmp)
    ep = check.servers.get(name)
    if (ep is None or ep.host != host or ep.port != port or ep.description != description
            or Path(ep.token_file or "") != token_path):
        raise AddServerError(f"could not update {config_path} safely; edit it manually")

    config_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private_file(token_path, token + "\n", what="token file")
    _write_config(config_path, new_text)
    return server
