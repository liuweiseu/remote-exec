"""remote-exec-client --add: config editing and the end-to-end flow with a fake ssh."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml
from conftest import free_port
from test_cli import CLIENT, client, running_server  # noqa: F401  (fixture)

from remote_exec.add_server import AddServerError, NewServer, _remote_path_arg, edit_config_text
from remote_exec.config import load_client_config
from remote_exec.security import generate_token_file

NEW = NewServer(name="gpu01", host="gpu01.example.com", token_file="~/.config/remote-exec/tokens/gpu01.token",
                description="GPU computation (CUDA, Python)")


def servers_of(text: str) -> dict:
    return yaml.safe_load(text)["servers"]


# ---------------------------------------------------------------- edit_config_text


def test_new_config():
    text = edit_config_text("", NEW, replace=False)
    assert servers_of(text) == {"gpu01": {
        "host": "gpu01.example.com",
        "token_file": "~/.config/remote-exec/tokens/gpu01.token",
        "description": "GPU computation (CUDA, Python)",
    }}


def test_non_default_port_is_written():
    text = edit_config_text("", NewServer(name="a", host="h", port=50052, token_file="/t"), replace=False)
    assert servers_of(text)["a"]["port"] == 50052
    assert "port" not in servers_of(edit_config_text("", NewServer(name="a", host="h", token_file="/t"), False))["a"]


def test_appends_to_servers_block_and_keeps_comments():
    original = """\
# my config
defaults:
  token_file: ~/.config/remote-exec/token   # shared

servers:
  fpga01:
    host: fpga01.example.com   # FPGA box
    port: 50052

# trailing comment
"""
    text = edit_config_text(original, NEW, replace=False)
    assert text.startswith(original.split("\n# trailing")[0].rstrip("\n"))
    assert "# my config" in text and "# FPGA box" in text and "# trailing comment" in text
    servers = servers_of(text)
    assert list(servers) == ["fpga01", "gpu01"]
    assert servers["fpga01"] == {"host": "fpga01.example.com", "port": 50052}


def test_inserts_before_following_top_level_key():
    original = "servers:\n  a:\n    host: a\ndefaults:\n  connect_timeout: 5\n"
    data = yaml.safe_load(edit_config_text(original, NEW, replace=False))
    assert list(data["servers"]) == ["a", "gpu01"]
    assert data["defaults"] == {"connect_timeout": 5}


def test_detects_indentation():
    original = "servers:\n    a:\n        host: a\n"
    text = edit_config_text(original, NEW, replace=False)
    assert "\n    gpu01:\n        host: gpu01.example.com\n" in text
    assert list(servers_of(text)) == ["a", "gpu01"]


def test_adds_servers_key_when_missing():
    text = edit_config_text("defaults:\n  connect_timeout: 5\n", NEW, replace=False)
    data = yaml.safe_load(text)
    assert data["defaults"] == {"connect_timeout": 5} and list(data["servers"]) == ["gpu01"]


@pytest.mark.parametrize("value", ["{}", "null", ""])
def test_empty_servers_value(value):
    text = edit_config_text(f"servers: {value}\n", NEW, replace=False)
    assert list(servers_of(text)) == ["gpu01"]


def test_replace_keeps_siblings_and_comments():
    original = """\
servers:
  a:
    host: a
  gpu01:
    host: old.example.com
    port: 1234
    description: old
  # comment about b
  b:
    host: b
"""
    text = edit_config_text(original, NEW, replace=True)
    servers = servers_of(text)
    assert list(servers) == ["a", "gpu01", "b"]
    assert servers["gpu01"]["host"] == "gpu01.example.com" and "port" not in servers["gpu01"]
    assert servers["b"] == {"host": "b"} and "# comment about b" in text


def test_flow_style_is_refused():
    with pytest.raises(AddServerError, match="flow style"):
        edit_config_text("servers: {a: {host: a}}\n", NEW, replace=False)
    with pytest.raises(AddServerError, match="flow style"):
        edit_config_text("servers:\n  gpu01: {host: a}\n", NEW, replace=True)


@pytest.mark.parametrize("desc", ["GPU: CUDA, Python", "yes", "123", "#hash", 'quote " and \\ backslash', "中文描述"])
def test_description_round_trips(desc):
    server = NewServer(name="a", host="h", token_file="/t", description=desc)
    assert servers_of(edit_config_text("", server, replace=False))["a"]["description"] == desc


def test_remote_path_quoting():
    assert _remote_path_arg("~/.config/remote-exec/token") == "~/.config/remote-exec/token"
    assert _remote_path_arg("~/my dir/token") == "~/'my dir/token'"
    assert _remote_path_arg("/etc/remote-exec/token") == "/etc/remote-exec/token"


# ---------------------------------------------------------------- end to end

FAKE_SSH = """\
#!/bin/sh
# Fake ssh: `-G DEST` prints a resolved config, `DEST CMD` runs CMD locally.
if [ "$1" = "-G" ]; then
    h="${2#*@}"
    [ "$h" = "alias" ] && h=127.0.0.1
    echo "user someone"
    echo "hostname $h"
    exit 0
fi
echo "$1" >> "$FAKE_SSH_LOG"
shift
exec sh -c "$*"
"""


@pytest.fixture
def fake_ssh(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text(FAKE_SSH)
    ssh.chmod(0o755)
    log = tmp_path / "ssh.log"
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "FAKE_SSH_LOG": str(log)}
    return env, log


@pytest.fixture
def token_server(running_server, tmp_path):
    token_file = generate_token_file(tmp_path / "server-token")
    port = free_port()
    running_server("--listen", f"127.0.0.1:{port}", "--token-file", str(token_file), port=port)
    return port, token_file


def test_add_end_to_end(fake_ssh, token_server, tmp_path):
    env, log = fake_ssh
    port, server_token = token_server
    cfg = tmp_path / "conf" / "config.yaml"
    r = client("add", "box", "--ssh", "me@alias", "--address", f"127.0.0.1:{port}",
               "-d", "test box: echo", "--remote-token-file", str(server_token), config=cfg, env=env)
    assert r.returncode == 0, r.stderr
    assert b"Added box" in r.stdout and b"box: reachable" in r.stdout
    assert log.read_text().split() == ["me@alias"]

    token_file = cfg.parent / "tokens" / "box.token"
    assert token_file.read_text() == server_token.read_text()
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600

    r = client("run", "box", "echo hi", config=cfg)
    assert r.returncode == 0 and r.stdout == b"hi\n", r.stderr
    r = client("list", config=cfg)
    assert b"box" in r.stdout and b"test box: echo" in r.stdout


def test_add_uses_ssh_hostname_and_name_as_default_target(fake_ssh, tmp_path):
    env, log = fake_ssh
    token = generate_token_file(tmp_path / "t")
    cfg = tmp_path / "config.yaml"
    r = client("add", "alias", "--remote-token-file", str(token), "--no-ping", config=cfg, env=env)
    assert r.returncode == 0, r.stderr
    assert log.read_text().split() == ["alias"]
    ep = load_client_config(cfg).servers["alias"]
    assert (ep.host, ep.port) == ("127.0.0.1", 50051)


def test_add_existing_requires_force(fake_ssh, tmp_path):
    env, _ = fake_ssh
    token = generate_token_file(tmp_path / "t")
    cfg = tmp_path / "config.yaml"
    original = "# keep me\nservers:\n  box:\n    host: old.example.com\n"
    cfg.write_text(original)
    common = ("add", "box", "--ssh", "x", "--address", "new.example.com:50052",
              "--remote-token-file", str(token), "--no-ping")
    r = client(*common, config=cfg, env=env)
    assert r.returncode == 255 and b"already exists" in r.stderr
    assert cfg.read_text() == original

    r = client(*common, "--force", config=cfg, env=env)
    assert r.returncode == 0, r.stderr
    ep = load_client_config(cfg).servers["box"]
    assert (ep.host, ep.port) == ("new.example.com", 50052)
    assert cfg.read_text().startswith("# keep me\n")


def test_add_missing_remote_token(fake_ssh, tmp_path):
    env, _ = fake_ssh
    cfg = tmp_path / "config.yaml"
    r = client("add", "box", "--remote-token-file", str(tmp_path / "nope"), "--no-ping", config=cfg, env=env)
    assert r.returncode == 255
    assert b"remote-exec-server start" in r.stderr
    assert not cfg.exists() and not (tmp_path / "tokens").exists()


def test_add_ping_failure_keeps_entry(fake_ssh, tmp_path):
    env, _ = fake_ssh
    token = generate_token_file(tmp_path / "t")
    cfg = tmp_path / "config.yaml"
    r = client("add", "box", "--address", f"127.0.0.1:{free_port()}", "--remote-token-file", str(token),
               "--connect-timeout", "2", config=cfg, env=env)
    assert r.returncode == 255
    assert b"was added" in r.stderr and b"ping box" in r.stderr
    assert "box" in load_client_config(cfg).servers


def test_add_rejects_bad_name_and_extra_args(fake_ssh, tmp_path):
    env, _ = fake_ssh
    cfg = tmp_path / "config.yaml"
    r = client("add", "../evil", "--no-ping", config=cfg, env=env)
    assert r.returncode == 255 and b"invalid server name" in r.stderr
    r = subprocess.run([CLIENT, "--config", str(cfg), "add", "box", "box", "hostname"],
                       capture_output=True, env=env, timeout=30)
    assert r.returncode == 2 and b"unexpected extra argument" in r.stderr
    assert not cfg.exists()


def test_add_follows_config_symlink(fake_ssh, tmp_path):
    env, _ = fake_ssh
    token = generate_token_file(tmp_path / "t")
    real = tmp_path / "dotfiles" / "config.yaml"
    real.parent.mkdir()
    real.write_text("servers:\n  a:\n    host: a\n")
    real.chmod(0o644)
    link = tmp_path / "config.yaml"
    link.symlink_to(real)
    r = client("add", "box", "--remote-token-file", str(token), "--no-ping", config=link, env=env)
    assert r.returncode == 0, r.stderr
    assert link.is_symlink()
    assert list(load_client_config(real).servers) == ["a", "box"]
    assert stat.S_IMODE(real.stat().st_mode) == 0o644
    assert Path(load_client_config(link).servers["box"].token_file) == tmp_path / "tokens" / "box.token"
