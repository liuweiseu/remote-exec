# remote-exec

[English](README.md) | 中文

通过 gRPC 在远程 Linux 服务器上执行命令，实时回传 stdout/stderr，并返回远程退出码，
用法类似 `ssh host cmd`。它的初衷是让 AI 编码 Agent（Claude Code、Codex 等）能使用只存在于
特定服务器上的工具（FPGA 工具链、GPU、需要 license 的软件），对脚本和人工使用同样适用。

## 安装

```bash
uv tool install remote-exec-grpc     # 提供 remote-exec-server 和 remote-exec-client 两个命令
```

## 快速上手

**1. 在远程服务器上**启动 server。首次启动时会在 `~/.config/remote-exec/token` 生成随机 token，
client 必须提供它才能连接。

```bash
remote-exec-server --host 0.0.0.0 -D      # -D：在后台运行
remote-exec-server --status               # 查看是否在运行；--stop 停止
```

**2. 在本地机器上**注册这台 server。它会通过 SSH 取回 token，并自动写好
`~/.config/remote-exec/config.yaml`：

```bash
remote-exec-client --add gpu01 --ssh user@gpu01.example.local -d "GPU computation (CUDA, Python)"
```

**3. 执行命令：**

```bash
remote-exec-client --list                                # 列出已配置的 server
remote-exec-client gpu01 "nvidia-smi"
remote-exec-client gpu01 --cwd ~/project --timeout 600 -e PYTHONUNBUFFERED=1 "python train.py"
echo $?                                                  # 远程命令的退出码
```

## 配合 Claude Code 使用

```bash
remote-exec-client --install-skill
```

之后 Claude 能通过 `remote-exec-client --list` 发现已配置的 server，并在上面执行命令。

## 更多

`--add` 的更多选项、手动编写 client 配置、server 选项、安全（TLS/mTLS、每台 server 独立 token、
`tools.yaml` 允许/禁止规则）、命令日志、退出码、systemd 部署和开发说明，请参阅[使用指南](docs/guide_CN.md)。配置示例见 [examples/](examples/)。
