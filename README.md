# remote-exec

English | [中文](README_CN.md)

Run a command on a remote Linux server over gRPC, with stdout/stderr streamed
back in real time and the remote exit code returned — like `ssh host cmd`.
Built so AI coding agents (Claude Code, Codex, ...) can use tools that only
exist on specific servers (FPGA toolchains, GPUs, licensed software), but works
the same for scripts and humans.

## Install

```bash
uv tool install remote-exec-grpc     # provides remote-exec-server and remote-exec-client
```

## Quick start

**1. On the remote server**, create a token and start the server:

```bash
remote-exec-server --generate-token                      # writes ~/.config/remote-exec/token
remote-exec-server --host 0.0.0.0 --token-file ~/.config/remote-exec/token
```

**2. On your local machine**, register the server. This fetches its token over
SSH and writes `~/.config/remote-exec/config.yaml` for you:

```bash
remote-exec-client --add gpu01 --ssh user@gpu01.example.local -d "GPU computation (CUDA, Python)"
```

**3. Run commands:**

```bash
remote-exec-client --list                                # configured servers
remote-exec-client gpu01 "nvidia-smi"
remote-exec-client gpu01 --cwd ~/project --timeout 600 -e PYTHONUNBUFFERED=1 "python train.py"
echo $?                                                  # remote exit code
```

## Use with Claude Code

```bash
remote-exec-client --install-skill
```

Claude can then discover your servers (`remote-exec-client --list`) and run
commands on them.

## More

See the [User Guide](docs/guide.md) for `--add` options and manual client
configuration, server options, security (TLS/mTLS, per-server tokens,
`tools.yaml` allow/deny rules), command logs, exit codes, systemd setup, and
development. Example configs are in [examples/](examples/).
