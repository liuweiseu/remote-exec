# remote-exec

[English](README.md) | 中文

通过 gRPC 在远程 Linux 服务器上执行命令，实时回传 stdout/stderr，并返回远程退出码，
用法类似 `ssh host cmd`。它的初衷是让 AI 编码 Agent（Claude Code、Codex 等）能使用只存在于
特定服务器上的工具（FPGA 工具链、GPU、需要 license 的软件），对脚本和人工使用同样适用。

## 安装

server 和本地机器上都需要安装（需要先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)）：

```bash
uv tool install --python 3.12 remote-exec-grpc                                   # 从 PyPI 安装
uv tool install --python 3.12 git+https://github.com/liuweiseu/remote-exec.git   # 从 GitHub 安装最新版
```

`--python` 指定工具运行所用的 Python 版本（要求 3.11 或更高）；机器上没有该版本时，uv 会自动下载。
安装后提供 `remote-exec-server` 和 `remote-exec-client` 两个命令。

## 快速上手

**1. 在远程服务器上**启动 server。它在后台运行，监听 `0.0.0.0:50051`；首次启动时会在
`~/.config/remote-exec/token` 生成随机 token，client 必须提供它才能连接。

```bash
remote-exec-server start          # 可选：--host、--port、--foreground、--log-file 等
remote-exec-server status         # 查看是否在运行
remote-exec-server stop
```

**2. 在本地机器上**注册这台 server。它会通过 SSH 取回 token（因此需要能 SSH 登录这台 server），
并自动写好 `~/.config/remote-exec/config.yaml`：

```bash
remote-exec-client add gpu01 --ssh user@gpu01.example.local -d "GPU computation (CUDA, Python)"
```

添加后会自动检查连接；之后可以随时用 `remote-exec-client ping gpu01` 再次检查。

**3. 执行命令：**

```bash
remote-exec-client list                                      # 列出已配置的 server
remote-exec-client run gpu01 "nvidia-smi"
remote-exec-client run gpu01 --cwd '~/project' --timeout 600 -e PYTHONUNBUFFERED=1 "python train.py"
echo $?                                                        # 远程命令的退出码
```

`'~/...'` 要加引号，这样 `~` 才会在 server 上展开，而不是在本地展开。

未启用 TLS 时 token 以明文传输：请在可信网络或 VPN（如 WireGuard/Tailscale）中使用，
或者启用 TLS（见使用指南）。

## 命令一览

| 命令 | 作用 |
|---|---|
| `remote-exec-server start` | 启动 server（后台运行，`0.0.0.0:50051`） |
| `remote-exec-server stop` / `status` | 停止 / 查看是否在运行 |
| `remote-exec-server generate-token --force` | 更换 token；之后需重启 server，并在 client 上重新执行 `add --force` |
| `remote-exec-client add NAME --ssh HOST` | 注册 server（通过 SSH 获取 token） |
| `remote-exec-client list` | 列出已配置的 server |
| `remote-exec-client ping NAME` | 检查连接和认证 |
| `remote-exec-client run NAME "COMMAND"` | 执行命令，实时输出 |
| `remote-exec-client install-skill` | 安装 Claude Code skill |

`remote-exec-server COMMAND --help` 和 `remote-exec-client COMMAND --help` 会列出全部选项。

**Tab 自动补全**（bash、zsh、fish、PowerShell）：执行一次，然后打开一个新的终端。

```bash
remote-exec-client --install-completion
remote-exec-server --install-completion
```

可以补全子命令和选项；`run`/`ping` 补全配置文件里的 server 名称，`add` 补全 `~/.ssh/config` 里的 `Host` 别名。

## 配合 Claude Code 使用

```bash
remote-exec-client install-skill
```

之后 Claude 能通过 `remote-exec-client list` 发现已配置的 server，并在上面执行命令。
升级 remote-exec 后，运行 `remote-exec-client install-skill --force` 更新 skill。

## 更多

`add` 的全部选项、手动编写 client 配置、server 选项和后台运行、安全（TLS/mTLS、每台 server
独立 token、`tools.yaml` 允许/禁止规则）、命令日志、退出码、systemd 部署（`start --foreground`）
和开发说明，请参阅[使用指南](docs/guide_CN.md)。配置示例见 [examples/](examples/)。

## 许可证

[MIT](LICENSE)
