# remote-exec User Guide

English | [中文](guide_CN.md)

Lightweight remote command execution over gRPC: run a command on another Linux
server and get its **stdout / stderr streamed in real time** plus its **exit
code**, with an `ssh host cmd`-like experience.

## 1. Purpose

AI coding agents (Claude Code, Codex, ...) run on a local machine, but some
work needs tools or hardware that only exist on specific servers: Vivado and
Questa on an FPGA box, CUDA GPUs, licensed tools, large datasets.
`remote-exec` extends the agent's *tool execution* to those servers:

```bash
remote-exec-client run fpga01 --cwd /home/user/project "vivado -mode batch -source build.tcl"
echo $?    # exit code of the remote vivado run
```

The remote execution layer is **agent-independent**. It contains no AI/LLM logic
and works the same for agents, shell scripts, CI and humans. Claude Code is just
one consumer (`remote-exec-client install-skill`, see [Claude Code integration](#14-claude-code-integration)).

## 2. Architecture

```
Claude Code / script / human
        │  (Skill → Bash)
        ▼
remote-exec-client  ── client_cli.py → client.py (grpc.aio)
        │  gRPC server-streaming, optional TLS/mTLS + bearer token
        ▼
remote-exec-server  ── server_cli.py → server.py (grpc.aio servicer)
        │                                 │
        │                           executor.py (asyncio subprocess,
        ▼                            process groups, timeouts)
  bash -c "<command>"  (own session / process group)
        ├── vivado ── child processes
        ├── python / nvcc / git ...
```

One Python package provides **both** commands. Every machine that installs it
gets `remote-exec-server` and `remote-exec-client`; a machine can run either or
both (server A can call server B).

```
proto/remote_exec/v1/remote_exec.proto   API definition
src/remote_exec/
    v1/                 generated protobuf/gRPC code (committed)
    executor.py         subprocess management (no gRPC dependency)
    server.py           gRPC servicer, validation, audit log, lifecycle
    server_cli.py       remote-exec-server entry point (typer)
    daemon.py           background start / stop / status (pid file, detaching)
    ui.py               rich terminal output shared by both commands
    client.py           async client library
    client_cli.py       remote-exec-client entry point (typer)
    add_server.py       add: fetch a token over SSH, add a server to the config
    config.py           client/server config loading
    security.py         token auth interceptor, TLS credentials
    policy.py           tools.yaml allow/deny policy and command analysis
    cmdlog.py           command log (commands + output), size-based rotation of both log files
    skill.py            install-skill implementation
    claude_skill.md     Claude Code skill text (installed by install-skill)
tests/                  unit + localhost integration tests
examples/               config.yaml, server.yaml, systemd unit
scripts/gen_proto.sh    protobuf code generation
```

### API (`remote_exec.v1.RemoteExecutor`)

```proto
rpc Execute(ExecuteRequest) returns (stream ExecuteEvent);
rpc GetServerInfo(GetServerInfoRequest) returns (ServerInfo);

ExecuteRequest { command, working_directory, map environment, timeout_seconds }
ExecuteEvent   { oneof: started | stdout | stderr | finished }
Finished       { status: EXITED|TIMEOUT|ERROR, exit_code, signal,
                 start_time, end_time, message, execution_id }
```

Key design choices:

- **`oneof` events**: `Started` → any number of `stdout`/`stderr` chunks →
  exactly one `Finished`, always last. The type system enforces that each event
  carries only the fields that make sense for it.
- **Raw bytes, not lines**: progress bars without newlines appear immediately
  and non-UTF-8 output survives unchanged.
- **Two error channels**: problems with the *request* (empty command, invalid
  env name, auth, server busy) are gRPC status codes. What happens *after* the
  request is accepted (spawn failure, timeout, exit status) is reported in
  `Finished`.
- **Shell-style `exit_code`**: `128 + N` when killed by signal N, plus the raw
  `signal` field.
- **Versioned package** (`remote_exec.v1`), so `Submit/GetStatus/GetResult/
  Cancel` or `Upload/Download/Stat/List` can be added later as new RPCs or
  services without breaking existing clients.

## 3. Installing uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## 4. Installing the tools (`uv tool install`)

```bash
uv tool install --python 3.12 remote-exec-grpc                                   # from PyPI
uv tool install --python 3.12 .                                                  # from a checkout
uv tool install --python 3.12 git+https://github.com/liuweiseu/remote-exec.git   # from GitHub
uv tool install --python 3.12 --force .                                          # upgrade / reinstall
```

This puts `remote-exec-server` and `remote-exec-client` in `~/.local/bin`.
`--python` selects the interpreter the tool runs on; Python 3.11 or newer is
required, and uv downloads it if it is not installed.
The PyPI distribution is named `remote-exec-grpc` (`remote-exec` is taken by an
unrelated project); the import package and command names stay `remote_exec` /
`remote-exec-*`.

```bash
remote-exec-server start                                  # on the remote server
remote-exec-client add fpga01 --ssh user@fpga01.example.local   # on the local machine
remote-exec-client run fpga01 "hostname"
remote-exec-client install-skill                          # optional: let Claude Code use it (see §14)
```

`fpga01` is a server name defined in the client config file
(`~/.config/remote-exec/config.yaml`), which maps it to a host and port; see
[§9 Client configuration](#9-client-configuration). `remote-exec-client list`
shows all configured names and their addresses.

### Tab completion

Both commands support shell completion for bash, zsh, fish and PowerShell.
Install it once per shell, then open a new terminal:

```bash
remote-exec-client --install-completion
remote-exec-server --install-completion
```

This writes a completion script and sources it from your shell's startup file
(e.g. `~/.bashrc` or `~/.zshrc`). To inspect or install the script yourself,
print it with `--show-completion`.

What is completed:

- subcommands and options of both commands;
- `SERVER` in `run` and `ping`: the server names in the client config (honouring
  `--config` and `$REMOTE_EXEC_CONFIG`), with their description or address in zsh/fish;
- `NAME` and `--ssh` in `add`: the `Host` aliases in `~/.ssh/config` and the files
  it `Include`s (wildcard patterns are skipped);
- file-name options such as `--config` or `--log-file` fall back to file completion
  (bash, zsh).

Completion runs the command, so a config with errors simply yields no suggestions.

## 5. Development environment

```bash
uv sync                 # creates .venv with runtime + dev deps (from uv.lock)
uv run pytest           # run tests
uv run remote-exec-server --help
```

Runtime dependencies: `grpcio`, `protobuf`, `pyyaml`. Dev: `grpcio-tools`,
`pytest`, `pytest-asyncio`.

## 6. Protobuf generation

The generated code in `src/remote_exec/v1/` is committed, so installing never
needs `protoc`. After editing the `.proto`, regenerate it with:

```bash
make proto      # or ./scripts/gen_proto.sh, which runs:
uv run python -m grpc_tools.protoc -I proto --python_out=src --pyi_out=src \
    --grpc_python_out=src proto/remote_exec/v1/remote_exec.proto
```

The proto lives at `proto/remote_exec/v1/` (rather than `proto/remote_exec.proto`)
so the generated `import` statements resolve to the `remote_exec.v1` package.
If you upgrade `grpcio-tools`, keep the `grpcio`/`protobuf` lower bounds in
`pyproject.toml` at least at the generator versions.

## 7. Server startup

`remote-exec-server` has four commands; `remote-exec-server COMMAND --help`
lists all options.

| command | what it does |
|---|---|
| `start` | start the server, **in the background** by default (`--foreground` / `-f` to stay attached) |
| `stop` | stop the background server; running commands are terminated |
| `status` | show whether the background server is running (exit 0) or not (exit 3) |
| `generate-token` | create a new token file, e.g. to rotate the token with `--force` |

```bash
remote-exec-server start                          # 0.0.0.0:50051, in the background
remote-exec-server start --host 127.0.0.1         # this machine only
remote-exec-server start --port 50052 --log-file ~/server.log
remote-exec-server start --config /etc/remote-exec/server.yaml
remote-exec-server start --foreground             # stay attached (systemd, debugging)
remote-exec-server status
remote-exec-server stop
remote-exec-server generate-token --force         # rotate the token (old clients are locked out)
```

When the server is up, `start` prints a summary: listening address, PID, whether
traffic is encrypted, the token file, the log files, and the commands to connect
a client and to stop the server. Raw log lines go to the server log, not the
terminal.

Safety rules enforced at startup:

- **Default bind address is `0.0.0.0`** (all interfaces), so the server is
  reachable from other machines. Use `--host 127.0.0.1` for this machine only,
  or the address of a private interface (Tailscale/WireGuard) to limit exposure.
- **A bearer token is always required**, on loopback too. The token file is
  `--token-file` (default `~/.config/remote-exec/token`); if it does not exist,
  the server creates it with a random 256-bit token (mode 600) and logs only
  the path. Clients fetch it with `remote-exec-client add` (§9). There is no
  way to turn authentication off; mTLS can be added on top.
- **Refuses to run as root** unless you pass `--allow-root`.
- Warns when TLS is off on a non-loopback address (the summary shows
  "Encryption: off").

Other options of `start`: `--shell` (default `/bin/bash`), `--max-concurrent`
(32), `--max-timeout`, `--kill-grace` (5s), `--log-level`, `--log-file`. See
`remote-exec-server start --help` and [examples/server.yaml](../examples/server.yaml).

### Background mode

`start` runs the server in the background unless you pass `--foreground`
(which is what systemd needs, see §12).

```bash
remote-exec-server start               # returns once the server is listening
remote-exec-server status              # exit 0 = running, 3 = not running
remote-exec-server stop                # SIGTERM; running commands are terminated
```

- `start` checks the configuration (token, `tools.yaml`, command log) in the
  foreground, then detaches (new session, no terminal). It returns only once
  the server is listening, so errors such as a port already in use are still
  printed and give a non-zero exit status.
- All files of a background server live in `~/.local/state/remote-exec/`
  (directory mode 700, files mode 600; honours `$XDG_STATE_HOME`):

  | file | content | other location |
  |---|---|---|
  | `server-PORT.pid` | PID | `--pid-file` / `pid_file:` |
  | `server-PORT.log` | server log incl. audit records, starting with the messages logged before detaching (e.g. a newly generated token file) | `--log-file` / `log_file:` |
  | `commands-PORT.log` | command log: every command and its output (see below) | `--command-log` / `command_log:` |

  Follow the server with `tail -f ~/.local/state/remote-exec/server-50051.log`.
  Both logs are rotated by size as described under "Command log" below.
- `stop` and `status` find the server through its pid file, so pass the same
  `--port`/`--listen`/`--config`/`--pid-file` you started it with. Several
  servers on different ports can run side by side.
- `stop` waits until the server has exited (up to `--kill-grace` + 15 s).
  A pid file left by a crashed server is ignored, and a PID reused by an
  unrelated process is never signalled.
- The working directory is not changed: commands sent without `--cwd` run
  in the directory the server was started from.
- A background server does not survive a reboot. Use systemd (§12) for that.

### Allowed programs (`tools.yaml`)

`~/.config/remote-exec/tools.yaml` on the server lists the programs that
commands may and may not run. Use `--tools FILE` or `tools:` in the server
config to load it from elsewhere. See [examples/tools.yaml](../examples/tools.yaml).

```yaml
allow: ["*"]        # "*" = every program; globs like "python*" work
deny: [ssh]         # deny wins if a program matches both lists
```

- **Default:** without the file, or for a missing key, the server uses
  `allow: ["*"]` and `deny: ["ssh"]`, so everything except `ssh` is allowed.
  `deny: []` denies nothing.
- **What is checked:** every program a command line would start. That covers
  each part of `|`, `&&`, `;` and newlines, `$(...)` and backticks, wrappers
  such as `sudo`, `env`, `timeout` and `nohup`, and scripts given to
  `bash -c` / `eval`. So `ssh h`, `/usr/bin/ssh h`, `make && ssh h`,
  `echo $(ssh h)` and `bash -c "ssh h"` are all rejected. `echo ssh` and
  `grep ssh log` are not, because there `ssh` is only an argument.
- **How patterns match:** a pattern without `/` matches the program's base
  name; a pattern with `/` matches the path as written. Shell builtins (`cd`,
  `echo`, `export`, `test`, ...) never need to be in `allow`.
- **Rejections:** a rejected command is not started. The client exits with
  **126** and prints the reason, and the audit log records it.
  `remote-exec-client ping SERVER` shows the active lists.
- **Reloading:** edits take effect on the next command, with no restart. An
  invalid file is rejected at startup; if a later edit breaks the file, the
  previous policy stays active and an error is logged.
- **Limits:** this is a guardrail against mistakes (e.g. an agent hopping to
  other machines), **not a sandbox**. Programs started indirectly, such as by
  a script, `python -c`, or `X=ssh; $X`, are invisible to it. Use OS-level
  controls (the service user's permissions, firewall rules) for hard limits.

### Command log

The server writes every command it runs, together with its output, to a
command log. By default that is `remote-exec-commands.log` in **the directory
the server was started from** (under systemd, the unit's `WorkingDirectory=`),
or `~/.local/state/remote-exec/commands-PORT.log` in the background (default). Each line
carries the execution id, so concurrent commands can be told apart:

```
2026-10-04 10:00:00.120 [3f2a9c1d0b7e] START client=ipv4:10.0.0.7:51234 cwd="/proj" timeout=0 env_keys="" command="make"
2026-10-04 10:00:00.250 [3f2a9c1d0b7e] OUT| gcc -c main.c
2026-10-04 10:00:00.260 [3f2a9c1d0b7e] ERR| warning: unused variable
2026-10-04 10:00:01.900 [3f2a9c1d0b7e] END status=exited exit_code=0 duration=1.780s
2026-10-04 10:00:02.010 [------------] REJECTED client=... reason="tools policy: ..." command="ssh other"
```

- **Rotation:** when the file would exceed **10 MB**, it is renamed to
  `remote-exec-commands.<YYYYmmdd-HHMMSS>.log` and a new file is started.
  The server log file (`--log-file`, or the default file in the background) is
  rotated the same way, with the same size limit and retention.
- **Retention:** rotated files are **all kept** by default; use
  `--command-log-keep N` to keep only the newest N, since long tool output can
  add up quickly.
- **Options:** `--command-log FILE` (another location), `--command-log-max-mb MB`
  and `--command-log-keep N` (also used for the server log file), and
  `--no-command-log`. The config keys are `command_log`,
  `command_log_max_mb`, `command_log_keep` and `no_command_log`.
- **Privacy:** files are created with mode 600. Environment variable values
  are not logged, but command output is, so treat the files as sensitive.
- **Reliability:** a full disk or other write error is reported once in the
  server log and never interrupts commands.
- This is separate from the audit log (`remote_exec.audit`, stderr/journald
  or `--log-file`), which records only command metadata.

## 8. Server port configuration

The default port is **50051**. Change it with any of:

```bash
remote-exec-server start --port 50052
remote-exec-server start --host 0.0.0.0 --port 50052
remote-exec-server start --listen 0.0.0.0:50052        # same thing, one option
```

or `port:` / `listen:` in the server config file. CLI options override the file.

## 9. Client configuration

The default path is `~/.config/remote-exec/config.yaml`. It honours
`$XDG_CONFIG_HOME`, and `$REMOTE_EXEC_CONFIG` overrides it. You can also pass
`--config FILE`.

```yaml
defaults:                       # merged into every server
  token_file: ~/.config/remote-exec/token
servers:
  acme2:
    host: acme2.example.local
    port: 50051
  gpu01:
    host: gpu01.example.local   # no port -> 50051
    description: GPU computation
  fpga01:
    host: fpga01.example.local
    port: 50052
```

`remote-exec-client run fpga01 ...` connects to `fpga01.example.local:50052` and
`gpu01` to `gpu01.example.local:50051`. A target that is not in the config is
treated as `HOST[:PORT]`, for example `remote-exec-client run 10.0.0.5 hostname`.
Per-server keys: `host`, `port`, `description`, `token`, `token_file`, `tls`,
`ca_cert`, `client_cert`, `client_key`, `tls_server_name`, `connect_timeout`.
Unknown keys are rejected so a typo can't silently disable a setting.
`$REMOTE_EXEC_TOKEN` is used when no token is configured.

`remote-exec-client list` shows the configured servers and
`remote-exec-client ping fpga01` checks connectivity.

### Adding a server with `add`

Instead of copying tokens and editing YAML by hand, let the client do it over
SSH:

```bash
remote-exec-client add gpu01 --ssh user@gpu01.example.local -d "GPU computation (CUDA, Python)"
```

This:

1. runs `ssh user@gpu01.example.local cat ~/.config/remote-exec/token` (any
   password or host-key prompt appears in your terminal) and saves the token as
   `tokens/gpu01.token` next to the config, mode 600. The token is never
   printed.
2. adds a `gpu01` entry with `host`, `token_file` and `description` to the
   config (created with mode 600 if missing). The file is edited as text, so
   existing comments and formatting are kept; a symlinked config is updated in
   place.
3. checks the connection like `ping`. If that fails the entry is kept and the
   client exits with 255; fix the server or address, then run
   `remote-exec-client ping gpu01`.

| option | meaning |
|---|---|
| `--ssh [USER@]HOST` | SSH destination; default: the server name, so `add gpu01` uses `ssh gpu01` (handy with `~/.ssh/config` aliases) |
| `--address HOST[:PORT]` | where `remote-exec-server` listens; default: the host SSH resolves the destination to (`ssh -G`), port 50051 |
| `-d, --description TEXT` | shown by `list`, and what Claude reads to pick a server |
| `--remote-token-file PATH` | token file on the server; default `~/.config/remote-exec/token` |
| `--no-ping` | skip the connection check, e.g. when the server is not started yet |
| `--force` | replace an existing entry with the same name (default: refuse) |

The server must have been started once, so that its token file exists.
`add` does not configure TLS: for TLS/mTLS servers add `tls`, `ca_cert`, etc.
to the entry afterwards.

### One token per server

Each server has its own token (created on first start).
On the client, keep one token file per server and point each server entry at
its own file with `token_file`:

```yaml
servers:
  fpga01:
    host: fpga01.example.local
    token_file: ~/.config/remote-exec/tokens/fpga01.token
  gpu01:
    host: gpu01.example.local
    token_file: ~/.config/remote-exec/tokens/gpu01.token
```

`remote-exec-client run fpga01 ...` then sends only `fpga01.token`, and only to
fpga01. Separate tokens limit the damage if one leaks: it can be rotated on
that server without touching the others.

Fetch each server's token into its own file, then check every server:

```bash
mkdir -p ~/.config/remote-exec/tokens && chmod 700 ~/.config/remote-exec/tokens
( umask 077   # files are created with mode 600
  ssh fpga01 cat ~/.config/remote-exec/token > ~/.config/remote-exec/tokens/fpga01.token
  ssh gpu01  cat ~/.config/remote-exec/token > ~/.config/remote-exec/tokens/gpu01.token
)
remote-exec-client ping fpga01     # "authentication failed" = token mismatch
remote-exec-client ping gpu01
```

For each server the client takes the first token it finds, in this order:

1. `token:` in that server's entry (the token string itself)
2. `token_file:` in that server's entry
3. `token` / `token_file` from `defaults:`. A server's own keys override
   `defaults`.
4. the `$REMOTE_EXEC_TOKEN` environment variable
5. only for loopback hosts (`127.0.0.1`, `localhost`, `::1`): the local server's
   `~/.config/remote-exec/token`, so a server on the same machine works
   without any client config. It is never sent to other hosts.

So a shared token in `defaults` and per-server exceptions can be mixed:

```yaml
defaults:
  token_file: ~/.config/remote-exec/tokens/shared.token   # used by gpu01
servers:
  gpu01:
    host: gpu01.example.local
  fpga01:
    host: fpga01.example.local
    token_file: ~/.config/remote-exec/tokens/fpga01.token  # overrides defaults
```

A configured `token_file` that does not exist makes the client exit with 255.
Keep token files at mode 600; the client warns about group/world-readable
token files.

## 10. Command execution

```bash
remote-exec-client run acme2 "hostname"
remote-exec-client run gpu01 "nvidia-smi"
remote-exec-client run acme2 --cwd /home/user/project "python test.py"
remote-exec-client run fpga01 --env FPGA_PART=xcvu37p --env BUILD_MODE=release "./build.sh"
remote-exec-client run gpu01 --timeout 60 -- ls -la /data   # unquoted words joined like ssh
```

- The command runs as `bash -c "<command>"` on the server, with stdin set to
  `/dev/null`. It runs as the server's user, with the server's environment plus
  the `--env` values.
- `--cwd` must be absolute or start with `~` (expanded on the server). It is
  equivalent to `cd DIR && command`.
- `--timeout SECONDS` kills the whole remote process tree when it expires.

**Exit status** of `remote-exec-client`:

| status | meaning |
|--------|---------|
| N      | the remote command's exit status (`false` → 1, command not found → 127) |
| 128+N  | remote command killed by signal N |
| 124    | timeout (like coreutils `timeout`) |
| 126    | rejected by the server's tools policy (`tools.yaml`) |
| 130 / 143 | client interrupted by SIGINT / SIGTERM; remote command was cancelled |
| 255    | remote-exec error (like ssh): unreachable, auth, config, invalid cwd |

## 11. Streaming behaviour

Output is forwarded **as it is produced**, in chunks of up to 64 KiB, with no
line buffering on the server side. Remote stdout goes to local stdout and
remote stderr goes to local stderr. The relative order *within* each stream is
preserved; ordering *between* stdout and stderr is best-effort, as with ssh.

Programs that buffer their own output when not on a TTY (e.g. Python) may need
`python -u` or `PYTHONUNBUFFERED=1` (`-e PYTHONUNBUFFERED=1`).

Lifecycle guarantees:

- Each command runs in its own session/process group. On **timeout**, **client
  disconnect** (Ctrl-C, SIGTERM, killed client, lost network detected by gRPC
  keepalive) or **server shutdown**, the server sends SIGTERM to the *whole
  group*, then SIGKILL after `--kill-grace` seconds. Child processes (e.g.
  Vivado workers) are not left behind.
- Background processes the command leaves in its group are also terminated
  once the main command exits, so nothing is orphaned.
- A slow client applies back-pressure: the remote process blocks on a full
  pipe instead of the server buffering unbounded output.
- Keepalive pings keep silent multi-hour jobs alive through NAT/firewalls.

## 12. systemd setup

See [examples/remote-exec-server.service](../examples/remote-exec-server.service).

```bash
sudo -u builder uv tool install --python 3.12 /path/to/remote-exec
sudo install -m 644 examples/remote-exec-server.service /etc/systemd/system/
sudo install -d -o builder -m 700 /etc/remote-exec
# edit User=/ExecStart= paths in the unit; /etc/remote-exec/token is created on first start
sudo systemctl daemon-reload
sudo systemctl enable remote-exec-server
sudo systemctl start remote-exec-server
journalctl -u remote-exec-server -f
```

The unit runs as an unprivileged user (`User=`). It shows how to set host,
port, token, config file and log level/file. On stop, the cgroup-based
`KillMode` also removes any process that escaped its process group.
`ExecStart=` must use `remote-exec-server start --foreground`: systemd expects
the process to stay in the foreground (`Type=simple`).

## 13. Security considerations

This service **is remote code execution** by design. Anyone who can
authenticate can run any command as the service user.

- `start` binds to all interfaces (`0.0.0.0`) by default. Prefer binding to a
  private interface (`--host` with a Tailscale/WireGuard IP), or to
  `127.0.0.1` when only this machine needs it. Never expose the port to the
  internet; firewall it.
- **Authenticate even on private networks**:
  - *Bearer token* (always on): `--token-file` on the server; `token_file` in
    the client config (`remote-exec-client add` sets this up). The token is
    compared in constant time. Keep the file at mode 600 (the server warns
    otherwise). A missing token file is created on startup with a random
    256-bit token; the file gets mode 600 and its directory 700, and the token
    itself is never printed. `remote-exec-server generate-token [FILE]` does
    the same without starting the server; an existing file is only replaced
    with `--force`, because that locks out clients still using the old token
    (re-run `remote-exec-client add NAME --force` on each client).
    Without TLS the token travels in clear text, which is fine inside
    WireGuard/Tailscale but not on a shared LAN.
  - *TLS*: `--tls-cert/--tls-key` on the server; `tls: true` + `ca_cert` on the
    client.
  - *mTLS* (recommended for LANs): add `--tls-client-ca` on the server, and
    `client_cert`/`client_key` on the client. The client certificate's CN
    appears in the audit log.
- Run as a dedicated unprivileged user; root is refused by default. Restrict
  what that user can access (groups, file permissions, sudo).
- Limit which programs commands may run with `tools.yaml` (see §7). By
  default `ssh` is denied so commands cannot hop to other machines. It is a
  guardrail, not a sandbox.
- **Command log** (`remote-exec-commands.log`, see §7) contains full command
  output. It is created with mode 600; restrict who can read the server's
  working directory.
- **Audit log** (`remote_exec.audit` logger): one `start` record (id, client,
  cwd, timeout, env variable *names*, command) and one `end` record (status,
  exit code, duration) per command. Environment variable **values are never
  logged**. Command lines are logged, so don't put secrets in them.
- Input validation: non-empty command without NUL bytes, size limits, absolute
  cwd, POSIX env names, finite non-negative timeout, optional server-wide
  `--max-timeout` and `--max-concurrent` limits.

## 14. Claude Code integration

On the machine where Claude Code runs:

```bash
remote-exec-client install-skill          # -> ~/.claude/commands/remote-exec.md
remote-exec-client install-skill DIR      # -> DIR/remote-exec.md
remote-exec-client install-skill --force  # overwrite a locally modified copy
```

This installs the `remote-exec` skill (a Claude Code custom command; source:
[src/remote_exec/claude_skill.md](../src/remote_exec/claude_skill.md)). It covers
`remote-exec-client` only, since the servers are assumed to be running. It tells
Claude to:

- discover servers and their tools with `remote-exec-client list`, and check
  them with `ping`
- decide when remote execution is appropriate
- pass `--cwd` / `-e` / `--timeout`, interpret exit codes, and handle long jobs
  and large output
- avoid destructive commands

Describe each server's tools in the client config's `description` field, because
that is what `list` shows Claude:

```yaml
servers:
  fpga01: {host: fpga01.example.local, description: "FPGA development: Vivado, Questa"}
  gpu01:  {host: gpu01.example.local,  description: "GPU computation: CUDA, nvidia-smi, Python"}
```

Claude then uses the skill on its own (or when you type `/remote-exec <task>`) and calls, e.g.,
`remote-exec-client run fpga01 --cwd /home/user/project --timeout 7200 "vivado -mode batch -source build.tcl"`.
It reads the streamed output and the exit code. After upgrading the package,
run `remote-exec-client install-skill --force` to pick up the new version of the
skill (without `--force` an existing copy that differs is left alone).

## 15. Testing

```bash
uv run pytest            # ~20 s
```

- `tests/test_executor.py`: subprocess layer (streaming, exit codes, signals,
  cwd/env, timeout + SIGKILL escalation, process-group cleanup).
- `tests/test_grpc.py`: in-process server + client library (success,
  non-zero exit, stdout, stderr, mixed, cwd, env, timeout, command not found,
  real-time streaming, concurrency, client disconnect/cancel, server
  unavailable, invalid requests, max concurrency, token auth, mTLS).
- `tests/test_cli.py`: the actual console scripts as subprocesses. Covers the
  **default port 50051** (`remote-exec-server start --foreground --host 127.0.0.1` +
  `remote-exec-client run local "echo hello"`), the **custom port 50052**, exit
  codes, timeout → 124, unavailable → 255, SIGINT/SIGTERM/SIGKILL of the client
  killing the remote process tree, server shutdown, and refusal of
  unauthenticated public binds. The fixed-port tests are skipped if the port is
  already in use.
- `tests/test_config.py`: config parsing, default/custom ports, server option
  precedence, safety checks.
- `tests/test_skill.py`: `install-skill` (default/custom dir, update, `--force`).
- `tests/test_token.py`: `generate-token` (permissions, randomness, `--force`,
  no overwrite on concurrent creation, generated token authenticates) and the
  client's loopback token fallback.
- `tests/test_daemon.py`: background `start`, `stop`, `status` (detaching, pid and
  log files, second start refused, bind errors reported, stale or reused
  PIDs, running commands terminated on stop).
- `tests/test_add_server.py`: `add` (comment-preserving config edits,
  replacing entries, end-to-end flow with a fake `ssh`, file modes, errors).
- `tests/test_policy.py`: `tools.yaml` (command analysis, deny-wins, globs,
  defaults, reload, enforcement, exit 126).
- `tests/test_cmdlog.py`: command log (format, partial/long lines, rotation,
  retention, permissions, default location, disabling) and rotation of the
  server log file.
- `tests/test_completion.py`: tab completion (subcommands, server names from
  the config, `~/.ssh/config` hosts including `Include`, broken configs).

## 16. Future extensions

Kept out of v1 on purpose, but the structure is ready for them:

- **Asynchronous jobs** (`Submit`, `GetStatus`, `GetResult`, `Cancel`): the
  `Executor` already produces a gRPC-independent event stream with an
  `execution_id`. A small in-memory task registry could consume it in a
  background task, and the new RPCs could read from it.
- **File RPCs** (`Upload`, `Download`, `Stat`, `List`) as a sibling service in
  `remote_exec.v1`, sharing the same auth/TLS setup.
- Per-client authorization (map mTLS CN or token → allowed commands/dirs).
- Optional PTY mode and stdin forwarding (bidirectional streaming).
- Agent-to-agent communication is explicitly **not** a goal of this layer.
