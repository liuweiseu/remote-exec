"""Shell tab completion: subcommands, configured server names and ~/.ssh/config hosts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from test_cli import CLIENT, SERVER

from remote_exec.add_server import ssh_config_hosts


def complete(binary: str, words: str, **env) -> list[str]:
    """Ask the CLI for bash completions of ``words`` (the cursor is after the last word)."""
    var = "_" + Path(binary).name.upper().replace("-", "_") + "_COMPLETE"
    parts = words.split(" ")
    r = subprocess.run(
        [binary], capture_output=True, text=True, timeout=60,
        env={**os.environ, var: "complete_bash", "COMP_WORDS": words, "COMP_CWORD": str(len(parts) - 1), **env},
    )
    assert r.returncode == 0, r.stderr
    return r.stdout.split()


@pytest.fixture
def home() -> Path:
    home = Path(os.environ["HOME"])
    (home / ".config/remote-exec").mkdir(parents=True, exist_ok=True)
    (home / ".ssh/conf.d").mkdir(parents=True, exist_ok=True)
    return home


def test_subcommands():
    assert complete(CLIENT, "remote-exec-client ") == ["run", "list", "ping", "add", "install-skill"]
    assert complete(SERVER, "remote-exec-server st") == ["start", "stop", "status"]


def test_server_names(home, tmp_path):
    cfg = home / ".config/remote-exec/config.yaml"
    cfg.write_text("servers:\n  gpu01:\n    host: 10.0.0.5\n  fpga:\n    host: fpga.lan\n")
    try:
        assert complete(CLIENT, "remote-exec-client run ") == ["fpga", "gpu01"]
        assert complete(CLIENT, "remote-exec-client ping g") == ["gpu01"]
        other = tmp_path / "other.yaml"
        other.write_text("servers:\n  other:\n    host: h\n")
        assert complete(CLIENT, f"remote-exec-client --config {other} run ") == ["other"]
        # A broken or missing config must not break the shell: just no suggestions.
        assert complete(CLIENT, "remote-exec-client --config /nonexistent run ") == []
    finally:
        cfg.unlink()


def test_ssh_hosts(home):
    (home / ".ssh/config").write_text(
        "Host gpu01 gpu02\n  HostName gpu01.lan\nHost *\n  User me\nHost !bad lab-*\n"
        "Include conf.d/*\n# Host commented\n"
    )
    (home / ".ssh/conf.d/lab").write_text("Host=lab-router\n")
    try:
        assert ssh_config_hosts() == ["gpu01", "gpu02", "lab-router"]
        assert complete(CLIENT, "remote-exec-client add ") == ["gpu01", "gpu02", "lab-router"]
        assert complete(CLIENT, "remote-exec-client add x --ssh l") == ["lab-router"]
    finally:
        (home / ".ssh/config").unlink()
        (home / ".ssh/conf.d/lab").unlink()


def test_ssh_hosts_without_config(tmp_path):
    assert ssh_config_hosts(tmp_path / "missing") == []
