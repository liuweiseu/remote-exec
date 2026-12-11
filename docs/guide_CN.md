# remote-exec 使用指南

[English](guide.md) | 中文

基于 gRPC 的轻量级远程命令执行工具：在另一台 Linux 服务器上运行命令，**实时流式**获取其
**stdout / stderr** 以及**退出码**，使用体验类似 `ssh host cmd`。

## 1. 项目目的

AI Coding Agent（Claude Code、Codex 等）运行在本地机器上，但有些工作需要的工具或硬件只存在于
特定服务器上：FPGA 服务器上的 Vivado 和 Questa、CUDA GPU、需要 license 的工具、大型数据集等。
`remote-exec` 把 Agent 的*工具执行能力*扩展到这些服务器：

```bash
remote-exec-client run fpga01 --cwd /home/user/project "vivado -mode batch -source build.tcl"
echo $?    # 远程 vivado 运行的退出码
```

远程执行层是**与 Agent 无关**的。它不包含任何 AI/LLM 逻辑，对 Agent、Shell 脚本、CI 和人类用户
的行为完全一致。Claude Code 只是其中一个使用者（`remote-exec-client install-skill`，参见 [Claude Code 集成](#14-claude-code-集成)）。

## 2. 架构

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

一个 Python package 同时提供**两个**命令。任何安装了它的机器都会获得 `remote-exec-server` 和
`remote-exec-client`；一台机器可以运行其中之一，也可以同时运行两者（服务器 A 可以调用服务器 B）。

```
proto/remote_exec/v1/remote_exec.proto   API 定义
src/remote_exec/
    v1/                 生成的 protobuf/gRPC 代码（已提交到仓库）
    executor.py         子进程管理（不依赖 gRPC）
    server.py           gRPC servicer、参数校验、审计日志、生命周期管理
    server_cli.py       remote-exec-server 入口（typer）
    daemon.py           后台启动 / 停止 / 状态（pid 文件、脱离终端）
    ui.py               两个命令共用的 rich 终端输出
    client.py           异步 client 库
    client_cli.py       remote-exec-client 入口（typer）
    add_server.py       add 的实现：通过 SSH 获取 token，把 server 写入配置
    config.py           client/server 配置加载
    security.py         token 认证拦截器、TLS 凭据
    policy.py           tools.yaml 的 allow/deny 策略与命令解析
    cmdlog.py           命令日志（命令与输出），以及两种日志文件的按大小轮转
    skill.py            install-skill 的实现
    claude_skill.md     Claude Code skill 文本（由 install-skill 安装）
tests/                  单元测试 + localhost 集成测试
examples/               config.yaml、server.yaml、systemd unit
scripts/gen_proto.sh    protobuf 代码生成
```

### API（`remote_exec.v1.RemoteExecutor`）

```proto
rpc Execute(ExecuteRequest) returns (stream ExecuteEvent);
rpc GetServerInfo(GetServerInfoRequest) returns (ServerInfo);

ExecuteRequest { command, working_directory, map environment, timeout_seconds }
ExecuteEvent   { oneof: started | stdout | stderr | finished }
Finished       { status: EXITED|TIMEOUT|ERROR, exit_code, signal,
                 start_time, end_time, message, execution_id }
```

关键设计选择：

- **`oneof` 事件**：`Started` → 任意数量的 `stdout`/`stderr` 数据块 → 恰好一个 `Finished`，
  且总是最后一个。类型系统保证每种事件只携带对它有意义的字段。
- **原始字节而非文本行**：没有换行符的进度条会立即显示，非 UTF-8 输出也能原样保留。
- **两种错误通道**：*请求*本身的问题（空命令、非法环境变量名、认证失败、服务器繁忙）以 gRPC
  状态码返回。请求被接受*之后*发生的情况（启动失败、超时、退出状态）在 `Finished` 中报告。
- **Shell 风格的 `exit_code`**：被信号 N 终止时为 `128 + N`，同时提供原始的 `signal` 字段。
- **带版本号的 package**（`remote_exec.v1`），以后可以把 `Submit/GetStatus/GetResult/Cancel`
  或 `Upload/Download/Stat/List` 作为新的 RPC 或 service 加入，而不影响已有 client。

## 3. 安装 uv

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

## 4. 安装工具（`uv tool install`）

```bash
uv tool install --python 3.12 remote-exec-grpc                                   # 从 PyPI 安装
uv tool install --python 3.12 .                                                  # 从本地源码目录安装
uv tool install --python 3.12 git+https://github.com/liuweiseu/remote-exec.git   # 从 GitHub 安装
uv tool install --python 3.12 --force .                                          # 升级 / 重新安装
```

安装后 `remote-exec-server` 和 `remote-exec-client` 位于 `~/.local/bin`。
`--python` 指定工具运行所用的 Python 版本，要求 3.11 或更高；没有安装该版本时，uv 会自动下载。
PyPI 上的发布名是 `remote-exec-grpc`（`remote-exec` 已被一个无关项目占用）；import 包名和命令名
仍是 `remote_exec` / `remote-exec-*`。

```bash
remote-exec-server start                                  # 在远程服务器上
remote-exec-client add fpga01 --ssh user@fpga01.example.local   # 在本地机器上
remote-exec-client run fpga01 "hostname"
remote-exec-client install-skill                          # 可选：让 Claude Code 使用该工具（见 §14）
```

`fpga01` 是在 client 配置文件（`~/.config/remote-exec/config.yaml`）中定义的 server 名称，
由配置文件将它映射到具体的 host 和 port，详见 [§9 Client 配置](#9-client-配置)。
`remote-exec-client list` 可以列出所有已配置的名称及其地址。

### Tab 自动补全

两个命令都支持 bash、zsh、fish 和 PowerShell 的自动补全。每种 shell 执行一次安装，然后打开新的终端：

```bash
remote-exec-client --install-completion
remote-exec-server --install-completion
```

安装时会写入补全脚本，并在 shell 的启动文件（如 `~/.bashrc`、`~/.zshrc`）里加载它。
想查看脚本内容或自己安装，可以用 `--show-completion` 打印出来。

可以补全的内容：

- 两个命令的子命令和选项；
- `run`、`ping` 的 `SERVER`：client 配置文件里的 server 名称（会遵循 `--config` 和
  `$REMOTE_EXEC_CONFIG`），zsh/fish 下还会显示其描述或地址；
- `add` 的 `NAME` 和 `--ssh`：`~/.ssh/config` 及其 `Include` 的文件中的 `Host` 别名（跳过通配符）；
- `--config`、`--log-file` 等文件参数回退到文件名补全（bash、zsh）。

补全时会实际运行命令；如果配置文件有错误，只是不给出建议，不会报错。

## 5. 开发环境

```bash
uv sync                 # 根据 uv.lock 创建包含运行时 + 开发依赖的 .venv
uv run pytest           # 运行测试
uv run remote-exec-server --help
```

运行时依赖：`grpcio`、`protobuf`、`pyyaml`。开发依赖：`grpcio-tools`、`pytest`、`pytest-asyncio`。

## 6. Protobuf 代码生成

生成的代码位于 `src/remote_exec/v1/` 并已提交到仓库，因此安装时不需要 `protoc`。修改 `.proto`
之后，用以下命令重新生成：

```bash
make proto      # 或 ./scripts/gen_proto.sh，它执行的是：
uv run python -m grpc_tools.protoc -I proto --python_out=src --pyi_out=src \
    --grpc_python_out=src proto/remote_exec/v1/remote_exec.proto
```

proto 文件放在 `proto/remote_exec/v1/`（而不是 `proto/remote_exec.proto`），这样生成代码中的
`import` 语句才能正确解析到 `remote_exec.v1` package。如果升级了 `grpcio-tools`，请确保
`pyproject.toml` 中 `grpcio`/`protobuf` 的最低版本不低于代码生成器的版本。

## 7. 启动 Server

`remote-exec-server` 有四个子命令；`remote-exec-server COMMAND --help` 会列出全部选项。

| 命令 | 作用 |
|---|---|
| `start` | 启动 server，**默认在后台运行**（加 `--foreground` / `-f` 则在前台运行） |
| `stop` | 停止后台 server；正在执行的命令会被终止 |
| `status` | 查看后台 server 是否在运行（运行中退出码 0，未运行 3） |
| `generate-token` | 生成新的 token 文件，例如加 `--force` 更换 token |

```bash
remote-exec-server start                          # 0.0.0.0:50051，在后台运行
remote-exec-server start --host 127.0.0.1         # 仅本机可访问
remote-exec-server start --port 50052 --log-file ~/server.log
remote-exec-server start --config /etc/remote-exec/server.yaml
remote-exec-server start --foreground             # 在前台运行（systemd、调试）
remote-exec-server status
remote-exec-server stop
remote-exec-server generate-token --force         # 更换 token（使用旧 token 的 client 会被拒绝）
```

server 启动成功后，`start` 会打印一份摘要：监听地址、PID、是否加密、token 文件、日志文件，
以及连接 client 和停止 server 的命令。原始日志行写入 server 日志，不显示在终端上。

启动时强制执行的安全规则：

- **默认监听地址为 `0.0.0.0`**（所有网络接口），其他机器可以直接访问。只给本机使用时加
  `--host 127.0.0.1`；也可以指定私有网络接口（Tailscale/WireGuard）的地址来缩小暴露范围。
- **始终要求 bearer token**，监听 loopback 时也一样。token 文件由 `--token-file` 指定
  （默认 `~/.config/remote-exec/token`）；文件不存在时，server 会用 256 位随机 token 创建它
  （权限 600），日志中只记录路径。client 用 `remote-exec-client add` 获取它（见 §9）。
  认证无法关闭；可以在此基础上再加 mTLS。
- **拒绝以 root 身份运行**，除非传入 `--allow-root`。
- 在非 loopback 地址上未启用 TLS 时会输出警告（摘要中显示 "Encryption: off"）。

`start` 的其他选项：`--shell`（默认 `/bin/bash`）、`--max-concurrent`（32）、`--max-timeout`、
`--kill-grace`（5 秒）、`--log-level`、`--log-file`。详见 `remote-exec-server start --help` 和
[examples/server.yaml](../examples/server.yaml)。

### 后台运行

`start` 默认让 server 在后台运行，除非加 `--foreground`（systemd 需要前台运行，见 §12）。

```bash
remote-exec-server start               # server 开始监听后才返回
remote-exec-server status              # 退出码 0 = 正在运行，3 = 未运行
remote-exec-server stop                # 发送 SIGTERM；正在执行的命令会被终止
```

- `start` 先在前台检查配置（token、`tools.yaml`、命令日志），然后脱离终端（新会话、无控制终端）。
  它要等 server 真正开始监听后才返回，所以端口被占用之类的错误仍会打印出来，并以非零退出码退出。
- 后台 server 的所有文件都在 `~/.local/state/remote-exec/` 下（目录权限 700，文件权限 600；
  支持 `$XDG_STATE_HOME`）：

  | 文件 | 内容 | 改用其他位置 |
  |---|---|---|
  | `server-PORT.pid` | PID | `--pid-file` / `pid_file:` |
  | `server-PORT.log` | server 日志（含审计记录），也包括转入后台前记录的信息（如新生成的 token 文件） | `--log-file` / `log_file:` |
  | `commands-PORT.log` | 命令日志：每条命令及其输出（见下文） | `--command-log` / `command_log:` |

  可以用 `tail -f ~/.local/state/remote-exec/server-50051.log` 实时查看 server 日志。
  两种日志都按大小轮转，规则见下文"命令日志"。
- `stop` 和 `status` 通过 pid 文件找到 server，因此要传入与启动时相同的
  `--port`/`--listen`/`--config`/`--pid-file`。不同端口上的多个 server 可以同时运行。
- `stop` 会等待 server 真正退出（最多 `--kill-grace` + 15 秒）。崩溃后残留的 pid 文件会被忽略，
  被无关进程复用的 PID 不会收到信号。
- 不会切换工作目录：没有指定 `--cwd` 的命令，在启动 server 时所在的目录中执行。
- 后台 server 在重启后不会自动恢复，需要开机自启请使用 systemd（§12）。

### 允许运行的程序（`tools.yaml`）

server 上的 `~/.config/remote-exec/tools.yaml` 定义了命令允许和不允许运行的程序。也可以用
`--tools FILE` 或 server 配置中的 `tools:` 指定其他路径。示例见 [examples/tools.yaml](../examples/tools.yaml)。

```yaml
allow: ["*"]        # "*" 表示所有程序；支持 "python*" 这类通配符
deny: [ssh]         # 同一程序在两个列表中都匹配时，deny 优先
```

- **默认值：** 没有该文件，或缺少某个键时，server 使用 `allow: ["*"]`、`deny: ["ssh"]`，
  即允许除 `ssh` 以外的所有程序。写 `deny: []` 表示不禁止任何程序。
- **检查范围：** 命令行会启动的每一个程序，包括 `|`、`&&`、`;` 和换行分隔的每一部分、
  `$(...)` 和反引号、`sudo`/`env`/`timeout`/`nohup` 等包装命令，以及传给 `bash -c` / `eval`
  的脚本。因此 `ssh h`、`/usr/bin/ssh h`、`make && ssh h`、`echo $(ssh h)`、`bash -c "ssh h"`
  都会被拒绝；`echo ssh`、`grep ssh log` 不会，因为其中的 `ssh` 只是参数。
- **匹配规则：** 不含 `/` 的模式匹配程序的文件名，含 `/` 的模式匹配命令中写出的路径。
  shell 内置命令（`cd`、`echo`、`export`、`test` 等）不需要出现在 `allow` 中。
- **被拒绝时：** 命令不会被执行。client 以 **126** 退出并打印原因，审计日志也会记录。
  `remote-exec-client ping SERVER` 可以查看当前生效的规则。
- **修改生效：** 修改文件后对下一条命令立即生效，不需要重启。启动时文件无效会直接报错；
  运行中改坏了文件时，继续使用上一份有效的规则，并记录错误日志。
- **局限：** 这是防止误操作的护栏（例如防止 Agent 跳到其他机器上），**不是沙箱**。
  间接启动的程序（脚本内部、`python -c`、`X=ssh; $X`）无法被识别。需要硬性限制时，
  请使用操作系统层面的手段（服务用户的权限、防火墙规则等）。

### 命令日志

server 会把执行的每条命令及其输出写入命令日志。默认是**启动 server 时所在目录**下的
`remote-exec-commands.log`（用 systemd 运行时就是 unit 中 `WorkingDirectory=` 指定的目录）；
在后台运行（默认）时则是 `~/.local/state/remote-exec/commands-PORT.log`。每行都带执行 ID，
并发执行的命令可以区分开：

```
2026-10-04 10:00:00.120 [3f2a9c1d0b7e] START client=ipv4:10.0.0.7:51234 cwd="/proj" timeout=0 env_keys="" command="make"
2026-10-04 10:00:00.250 [3f2a9c1d0b7e] OUT| gcc -c main.c
2026-10-04 10:00:00.260 [3f2a9c1d0b7e] ERR| warning: unused variable
2026-10-04 10:00:01.900 [3f2a9c1d0b7e] END status=exited exit_code=0 duration=1.780s
2026-10-04 10:00:02.010 [------------] REJECTED client=... reason="tools policy: ..." command="ssh other"
```

- **文件轮转：** 文件即将超过 **10 MB** 时，改名为 `remote-exec-commands.<YYYYmmdd-HHMMSS>.log`，
  然后新建文件继续写。server 日志文件（`--log-file`，或后台运行时的默认文件）也按同样的方式轮转，
  大小上限和保留数量相同。
- **保留策略：** 默认**保留所有**存档文件。工具输出可能很大，可以用 `--command-log-keep N`
  只保留最新的 N 个。
- **选项：** `--command-log FILE`（改位置）、`--command-log-max-mb MB` 和 `--command-log-keep N`
  （同样作用于 server 日志文件）、`--no-command-log`。
  对应的配置项为 `command_log`、`command_log_max_mb`、`command_log_keep`、`no_command_log`。
- **隐私：** 文件权限为 600。环境变量的值不会被记录，但命令输出会，请把这些文件当作敏感信息对待。
- **可靠性：** 磁盘满等写入错误只会在 server 日志中报告一次，不会中断命令执行。
- 它和审计日志（`remote_exec.audit`，输出到 stderr/journald 或 `--log-file`）是分开的，
  审计日志只记录命令的元数据。

## 8. Server 端口配置

默认端口为 **50051**。可以通过以下任意方式修改：

```bash
remote-exec-server start --port 50052
remote-exec-server start --host 0.0.0.0 --port 50052
remote-exec-server start --listen 0.0.0.0:50052        # 效果相同，只用一个选项
```

也可以在 server 配置文件中设置 `port:` / `listen:`。命令行选项优先于配置文件。

## 9. Client 配置

默认路径为 `~/.config/remote-exec/config.yaml`。支持 `$XDG_CONFIG_HOME`，并可通过
`$REMOTE_EXEC_CONFIG` 覆盖。也可以传入 `--config FILE`。

```yaml
defaults:                       # 合并到每台 server 的配置中
  token_file: ~/.config/remote-exec/token
servers:
  acme2:
    host: acme2.example.local
    port: 50051
  gpu01:
    host: gpu01.example.local   # 未指定 port -> 50051
    description: GPU computation
  fpga01:
    host: fpga01.example.local
    port: 50052
```

`remote-exec-client run fpga01 ...` 会连接 `fpga01.example.local:50052`，`gpu01` 会连接
`gpu01.example.local:50051`。配置中不存在的目标会被当作 `HOST[:PORT]` 处理，例如
`remote-exec-client run 10.0.0.5 hostname`。
每台 server 可用的键：`host`、`port`、`description`、`token`、`token_file`、`tls`、
`ca_cert`、`client_cert`、`client_key`、`tls_server_name`、`connect_timeout`。
未知的键会被拒绝，以免拼写错误导致某项设置被悄悄忽略。
未配置 token 时会使用 `$REMOTE_EXEC_TOKEN`。

`remote-exec-client list` 列出已配置的 server，`remote-exec-client ping fpga01` 检查连通性。

### 用 `add` 添加 server

不必手动复制 token、编辑 YAML，可以让 client 通过 SSH 自动完成：

```bash
remote-exec-client add gpu01 --ssh user@gpu01.example.local -d "GPU computation (CUDA, Python)"
```

它会：

1. 执行 `ssh user@gpu01.example.local cat ~/.config/remote-exec/token`（密码或主机密钥确认
   等提示会出现在终端里），把 token 保存为配置文件旁边的 `tokens/gpu01.token`，权限 600。
   token 不会被打印出来。
2. 在配置文件中添加 `gpu01` 条目，包含 `host`、`token_file` 和 `description`（配置文件不存在时
   以权限 600 创建）。文件按文本方式修改，原有的注释和格式都会保留；如果配置文件是符号链接，
   会更新链接指向的文件。
3. 像 `ping` 一样检查连接。检查失败时条目仍会保留，client 以 255 退出；修好 server 或地址后，
   再用 `remote-exec-client ping gpu01` 确认。

| 选项 | 含义 |
|---|---|
| `--ssh [USER@]HOST` | SSH 目标；默认为 server 名称，即 `add gpu01` 使用 `ssh gpu01`（适合配合 `~/.ssh/config` 中的别名） |
| `--address HOST[:PORT]` | `remote-exec-server` 监听的地址；默认为 SSH 解析出的主机名（`ssh -G`），端口 50051 |
| `-d, --description TEXT` | `list` 显示的说明，也是 Claude 选择 server 的依据 |
| `--remote-token-file PATH` | server 上的 token 文件；默认 `~/.config/remote-exec/token` |
| `--no-ping` | 跳过连接检查，例如 server 还没有启动时 |
| `--force` | 替换同名的已有条目（默认拒绝） |

server 必须至少启动过一次，这样它的 token 文件才存在。`add` 不配置 TLS：
对于 TLS/mTLS server，请在添加后手动为条目补上 `tls`、`ca_cert` 等键。

### 每台 server 使用独立的 token

每台 server 都有自己的 token（首次启动时生成）。
在 client 上为每台 server 保存一个 token 文件，并在各自的配置中用 `token_file` 指向它：

```yaml
servers:
  fpga01:
    host: fpga01.example.local
    token_file: ~/.config/remote-exec/tokens/fpga01.token
  gpu01:
    host: gpu01.example.local
    token_file: ~/.config/remote-exec/tokens/gpu01.token
```

这样 `remote-exec-client run fpga01 ...` 只会发送 `fpga01.token`，而且只发给 fpga01。
每台 server 用独立的 token，某个 token 泄露时影响范围有限：只需在那一台 server 上更换，
不影响其他 server。

把每台 server 的 token 分别取回到各自的文件中，然后逐台验证：

```bash
mkdir -p ~/.config/remote-exec/tokens && chmod 700 ~/.config/remote-exec/tokens
( umask 077   # 文件一创建就是 600 权限
  ssh fpga01 cat ~/.config/remote-exec/token > ~/.config/remote-exec/tokens/fpga01.token
  ssh gpu01  cat ~/.config/remote-exec/token > ~/.config/remote-exec/tokens/gpu01.token
)
remote-exec-client ping fpga01     # 报 "authentication failed" 表示 token 不一致
remote-exec-client ping gpu01
```

对每台 server，client 按以下顺序取 token，找到第一个即停止：

1. 该 server 配置中的 `token:`（直接写 token 字符串）
2. 该 server 配置中的 `token_file:`
3. `defaults:` 中的 `token` / `token_file`。server 自己的配置会覆盖 `defaults`。
4. 环境变量 `$REMOTE_EXEC_TOKEN`
5. 仅对本机地址（`127.0.0.1`、`localhost`、`::1`）：本机 server 的
   `~/.config/remote-exec/token`，因此同一台机器上的 server 无需任何 client 配置即可使用。
   该 token 绝不会发送给其他主机。

因此可以混合使用：`defaults` 中放一个共用的 token，个别 server 单独覆盖：

```yaml
defaults:
  token_file: ~/.config/remote-exec/tokens/shared.token   # gpu01 使用这个
servers:
  gpu01:
    host: gpu01.example.local
  fpga01:
    host: fpga01.example.local
    token_file: ~/.config/remote-exec/tokens/fpga01.token  # 覆盖 defaults
```

配置了 `token_file` 但文件不存在时，client 会以 255 退出。token 文件的权限应保持 600；
如果文件对同组或其他用户可读，client 会打印警告。

## 10. 命令执行

```bash
remote-exec-client run acme2 "hostname"
remote-exec-client run gpu01 "nvidia-smi"
remote-exec-client run acme2 --cwd /home/user/project "python test.py"
remote-exec-client run fpga01 --env FPGA_PART=xcvu37p --env BUILD_MODE=release "./build.sh"
remote-exec-client run gpu01 --timeout 60 -- ls -la /data   # 未加引号的多个单词像 ssh 一样拼接
```

- 命令在 server 上以 `bash -c "<command>"` 方式运行，stdin 为 `/dev/null`。它以 server 的用户身份
  运行，环境变量为 server 的环境加上 `--env` 指定的值。
- `--cwd` 必须是绝对路径或以 `~` 开头（在 server 端展开），等价于 `cd DIR && command`。
- `--timeout SECONDS` 在超时时终止整个远程进程树。

`remote-exec-client` 的**退出码**：

| 退出码 | 含义 |
|--------|------|
| N      | 远程命令的退出码（`false` → 1，命令不存在 → 127） |
| 128+N  | 远程命令被信号 N 终止 |
| 124    | 超时（与 coreutils `timeout` 一致） |
| 126    | 被 server 的 tools 策略（`tools.yaml`）拒绝 |
| 130 / 143 | client 被 SIGINT / SIGTERM 中断；远程命令已被取消 |
| 255    | remote-exec 自身错误（与 ssh 一致）：无法连接、认证失败、配置错误、cwd 无效 |

## 11. Streaming 行为

输出在**产生时即被转发**，每块最多 64 KiB，server 端不做行缓冲。远程 stdout 输出到本地 stdout，
远程 stderr 输出到本地 stderr。*每个流内部*的顺序得到保证；stdout 与 stderr *之间*的顺序是
尽力而为的，与 ssh 相同。

在非 TTY 环境下会自行缓冲输出的程序（例如 Python）可能需要 `python -u` 或
`PYTHONUNBUFFERED=1`（`-e PYTHONUNBUFFERED=1`）。

生命周期保证：

- 每条命令运行在独立的 session/进程组中。在**超时**、**client 断开**（Ctrl-C、SIGTERM、client
  被杀死、gRPC keepalive 检测到网络中断）或 **server 关闭**时，server 向*整个进程组*发送
  SIGTERM，`--kill-grace` 秒后再发送 SIGKILL。子进程（例如 Vivado 的 worker）不会残留。
- 主命令退出后，它遗留在进程组中的后台进程也会被终止，因此不会产生孤儿进程。
- 慢速 client 会产生背压：远程进程在管道写满时阻塞，而不是由 server 无限缓冲输出。
- Keepalive ping 让长时间无输出、运行数小时的任务能够穿过 NAT/防火墙保持连接。

## 12. systemd 配置

参见 [examples/remote-exec-server.service](../examples/remote-exec-server.service)。

```bash
sudo -u builder uv tool install --python 3.12 /path/to/remote-exec
sudo install -m 644 examples/remote-exec-server.service /etc/systemd/system/
sudo install -d -o builder -m 700 /etc/remote-exec
# 修改 unit 文件中的 User= / ExecStart= 路径；/etc/remote-exec/token 会在首次启动时自动创建
sudo systemctl daemon-reload
sudo systemctl enable remote-exec-server
sudo systemctl start remote-exec-server
journalctl -u remote-exec-server -f
```

该 unit 以非特权用户（`User=`）运行，并演示了如何指定 host、port、token、配置文件以及日志级别/
日志文件。停止服务时，基于 cgroup 的 `KillMode` 还会清理所有逃逸出进程组的进程。
`ExecStart=` 必须使用 `remote-exec-server start --foreground`：systemd 要求进程保持在前台（`Type=simple`）。

## 13. 安全注意事项

该服务从设计上**就是远程代码执行**。任何能通过认证的人都可以以服务用户身份运行任意命令。

- `start` 默认绑定所有网络接口（`0.0.0.0`）。优先用 `--host` 绑定到私有网络接口
  （Tailscale/WireGuard IP），只给本机使用时绑定 `127.0.0.1`。绝不要把端口暴露到公网；用防火墙加以限制。
- **即使在私有网络中也要启用认证**：
  - *Bearer token*（始终启用）：server 端使用 `--token-file`；client 配置中使用 `token_file`
    （`remote-exec-client add` 会自动配置）。token 采用常量时间比较。请将文件权限设为 600
    （否则 server 会发出警告）。token 文件不存在时，server 启动时会生成 256 位随机 token，
    文件权限为 600、所在目录为 700，token 本身不会打印出来。
    `remote-exec-server generate-token [FILE]` 只生成文件、不启动 server；已有文件只有加
    `--force` 才会被替换，因为替换后仍使用旧 token 的 client 都会被拒绝（需要在每台 client 上
    重新执行 `remote-exec-client add NAME --force`）。未启用 TLS 时 token 以明文传输，
    在 WireGuard/Tailscale 内部没问题，但不适用于共享的局域网。
  - *TLS*：server 端使用 `--tls-cert/--tls-key`；client 端使用 `tls: true` + `ca_cert`。
  - *mTLS*（局域网推荐）：server 端再加上 `--tls-client-ca`，client 端配置
    `client_cert`/`client_key`。client 证书的 CN 会出现在审计日志中。
- 使用专用的非特权用户运行；默认拒绝 root。限制该用户的访问权限（用户组、文件权限、sudo）。
- 用 `tools.yaml` 限制命令可以运行的程序（见 §7）。默认禁止 `ssh`，防止命令跳转到其他机器。
  它是护栏，不是沙箱。
- **命令日志**（`remote-exec-commands.log`，见 §7）包含完整的命令输出，文件权限为 600。
  请限制谁能读取 server 的工作目录。
- **审计日志**（`remote_exec.audit` logger）：每条命令记录一条 `start`（id、client、cwd、超时、
  环境变量*名称*、命令）和一条 `end`（状态、退出码、耗时）。**永远不会记录环境变量的值**。
  命令行会被记录，因此不要把密钥写在命令里。
- 输入校验：命令非空且不含 NUL 字节、大小限制、cwd 必须为绝对路径、环境变量名符合 POSIX 规范、
  超时为有限的非负数，以及可选的 server 级别 `--max-timeout` 和 `--max-concurrent` 限制。

## 14. Claude Code 集成

在运行 Claude Code 的机器上执行：

```bash
remote-exec-client install-skill          # -> ~/.claude/commands/remote-exec.md
remote-exec-client install-skill DIR      # -> DIR/remote-exec.md
remote-exec-client install-skill --force  # 覆盖本地已修改过的副本
```

该命令会安装 `remote-exec` skill（Claude Code 自定义命令；源文件：
[src/remote_exec/claude_skill.md](../src/remote_exec/claude_skill.md)）。它只涉及
`remote-exec-client`，因为假定各 server 已在运行。它告诉 Claude：

- 用 `remote-exec-client list` 发现 server 及其工具，用 `ping` 检查连通性
- 判断何时适合远程执行
- 传递 `--cwd` / `-e` / `--timeout`，理解退出码，处理长时间任务和大量输出
- 避免破坏性命令

请在 client 配置的 `description` 字段中写明每台 server 提供的工具，因为 `list` 正是把它展示给 Claude：

```yaml
servers:
  fpga01: {host: fpga01.example.local, description: "FPGA development: Vivado, Questa"}
  gpu01:  {host: gpu01.example.local,  description: "GPU computation: CUDA, nvidia-smi, Python"}
```

之后 Claude 会自主使用该 skill（或在你输入 `/remote-exec <任务>` 时使用），调用例如
`remote-exec-client run fpga01 --cwd /home/user/project --timeout 7200 "vivado -mode batch -source build.tcl"`，
并读取流式输出和退出码。升级 package 后运行 `remote-exec-client install-skill --force` 获取新版 skill
（不加 `--force` 时，内容不同的已有文件不会被覆盖）。

## 15. 测试

```bash
uv run pytest            # 约 20 秒
```

- `tests/test_executor.py`：子进程层（streaming、退出码、信号、cwd/env、超时 + SIGKILL 升级、
  进程组清理）。
- `tests/test_grpc.py`：进程内 server + client 库（成功执行、非零退出码、stdout、stderr、混合输出、
  cwd、env、超时、命令不存在、实时 streaming、并发、client 断开/取消、server 不可用、非法请求、
  最大并发数、token 认证、mTLS）。
- `tests/test_cli.py`：以子进程方式运行真实的命令行程序。覆盖**默认端口 50051**
  （`remote-exec-server start --foreground --host 127.0.0.1` + `remote-exec-client run local "echo hello"`）、
  **自定义端口 50052**、退出码、超时 → 124、不可用 → 255、client 被 SIGINT/SIGTERM/SIGKILL
  时远程进程树被终止、server 关闭，以及拒绝未认证的公网绑定。如果固定端口已被占用，相应测试会被跳过。
- `tests/test_config.py`：配置解析、默认/自定义端口、server 选项优先级、安全检查。
- `tests/test_skill.py`：`install-skill`（默认/自定义目录、更新、`--force`）。
- `tests/test_token.py`：`generate-token`（文件权限、随机性、`--force`、并发创建时不覆盖、
  生成的 token 可通过认证），以及 client 对本机地址的 token 回退。
- `tests/test_daemon.py`：后台 `start`、`stop`、`status`（脱离终端、pid 与日志文件、拒绝重复启动、
  报告绑定失败、残留或被复用的 PID、停止时终止正在执行的命令）。
- `tests/test_add_server.py`：`add`（保留注释的配置修改、替换条目、用假 ssh 跑通完整流程、文件权限、错误处理）。
- `tests/test_policy.py`：`tools.yaml`（命令解析、deny 优先、通配符、默认值、自动重新加载、拦截、退出码 126）。
- `tests/test_cmdlog.py`：命令日志（格式、不完整行和超长行、轮转、保留数量、文件权限、默认位置、关闭），
  以及 server 日志文件的轮转。
- `tests/test_completion.py`：Tab 自动补全（子命令、配置文件中的 server 名称、
  `~/.ssh/config` 中的 host（含 `Include`）、配置文件有错误的情况）。

## 16. 未来扩展

以下功能有意未放入 v1，但现有结构已经为它们做好准备：

- **异步任务**（`Submit`、`GetStatus`、`GetResult`、`Cancel`）：`Executor` 已经能产生与 gRPC 无关、
  带 `execution_id` 的事件流。一个小型的内存任务注册表可以在后台任务中消费它，新的 RPC 从中读取。
- **文件 RPC**（`Upload`、`Download`、`Stat`、`List`）作为 `remote_exec.v1` 中的同级 service，
  共用相同的认证/TLS 配置。
- 按 client 授权（将 mTLS CN 或 token 映射到允许的命令/目录）。
- 可选的 PTY 模式和 stdin 转发（双向 streaming）。
- Agent 之间的通信明确**不是**这一层的目标。
