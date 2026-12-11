# remote-exec

English | [中文](README_CN.md)

Run a command on a remote Linux server over gRPC, with stdout/stderr streamed
back in real time and the remote exit code returned — like `ssh host cmd`.
Built so AI coding agents (Claude Code, Codex, ...) can use tools that only
exist on specific servers (FPGA toolchains, GPUs, licensed software), but works
the same for scripts and humans.

## Install

Install on both the server and your local machine (needs
[uv](https://docs.astral.sh/uv/getting-started/installation/)):

```bash
uv tool install --python 3.12 remote-exec-grpc                                   # from PyPI
uv tool install --python 3.12 git+https://github.com/liuweiseu/remote-exec.git   # latest from GitHub
```

`--python` picks the Python the tool runs on (3.11 or newer is required); uv
downloads it if the machine does not have it. This provides two commands,
`remote-exec-server` and `remote-exec-client`.

## Quick start

**1. On the remote server**, start the server. It runs in the background on
`0.0.0.0:50051`; on first start it creates a random token in
`~/.config/remote-exec/token`, which clients must present.

```bash
remote-exec-server start          # options: --host, --port, --foreground, --log-file, ...
remote-exec-server status         # is it running?
remote-exec-server stop
```

**2. On your local machine**, register the server. This fetches its token over
SSH (so you need SSH access to the server) and writes
`~/.config/remote-exec/config.yaml` for you:

```bash
remote-exec-client add gpu01 --ssh user@gpu01.example.local -d "GPU computation (CUDA, Python)"
```

It then checks the connection; run `remote-exec-client ping gpu01` to check
again later.

**3. Run commands:**

```bash
remote-exec-client list                                      # configured servers
remote-exec-client run gpu01 "nvidia-smi"
remote-exec-client run gpu01 --cwd '~/project' --timeout 600 -e PYTHONUNBUFFERED=1 "python train.py"
echo $?                                                        # remote exit code
```

Quote `'~/...'` so that `~` expands on the server, not locally.

Without TLS the token is sent unencrypted: use this on a trusted network or
VPN (e.g. WireGuard/Tailscale), or enable TLS (see the guide).

## Commands

| command | what it does |
|---|---|
| `remote-exec-server start` | start the server (background, `0.0.0.0:50051`) |
| `remote-exec-server stop` / `status` | stop it / show whether it is running |
| `remote-exec-server generate-token --force` | replace the token; then restart the server and re-run `add --force` on clients |
| `remote-exec-client add NAME --ssh HOST` | register a server (fetches its token over SSH) |
| `remote-exec-client list` | list configured servers |
| `remote-exec-client ping NAME` | check connection and authentication |
| `remote-exec-client run NAME "COMMAND"` | run a command, streaming its output |
| `remote-exec-client install-skill` | install the Claude Code skill |

`remote-exec-server COMMAND --help` and `remote-exec-client COMMAND --help`
list all options.

**Tab completion** (bash, zsh, fish, PowerShell): run once, then open a new shell.

```bash
remote-exec-client --install-completion
remote-exec-server --install-completion
```

It completes subcommands and options, server names from your config for `run`/`ping`,
and `Host` aliases from `~/.ssh/config` for `add`.

## Use with Claude Code

```bash
remote-exec-client install-skill
```

Claude can then discover your servers (`remote-exec-client list`) and run
commands on them. After upgrading remote-exec, run
`remote-exec-client install-skill --force` to update the skill.

## More

See the [User Guide](docs/guide.md) for all options of `add` and manual client
configuration, server options and background mode, security (TLS/mTLS,
per-server tokens, `tools.yaml` allow/deny rules), command logs, exit codes,
systemd setup (`start --foreground`), and development. Example configs are in
[examples/](examples/).

## License

[MIT](LICENSE)
