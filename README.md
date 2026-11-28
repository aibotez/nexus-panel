# NEXUS · 服务器算力控制台

面向双路 EPYC + 多 RTX 4090 节点的实时遥测、账户管理与进程控制面板。后端仅使用 Python 3 标准库，无 Node.js、Flask、psutil 等外部依赖；前端为原生 HTML / CSS / JavaScript。

## 功能

- **系统总览**：自动识别 CPU 型号、Socket 数、物理核与逻辑核；展示在线/离线核心、逐核热力图、每个 Socket 负载、内存占用、CPU/GPU 温度、磁盘容量、网络吞吐。
- **GPU 监控**：由 `nvidia-smi` 自动识别 GPU 型号与数量，实时读取利用率、显存、温度、功率、风扇、频率及计算进程。
- **实时进程**：按 CPU/内存/PID 排序与搜索，展示用户、RSS、GPU 显存；支持 SIGTERM/SIGKILL，并在界面上二次确认。
- **用户与权限**：列出用户、用户组、在线会话；显示每用户 CPU、内存、进程数与 Home/Scratch 磁盘用量；支持创建用户、创建用户组、重新扫描磁盘。
- **安全**：scrypt 密码哈希、HttpOnly/SameSite=Strict 会话、CSRF 校验、登录限流、请求体大小限制、CSP 与安全响应头、审计日志。
- **界面主题**：内置黑色与白色两套主题，可在登录页和控制台右上角手动切换；选择保存在浏览器 `localStorage`，刷新或重新登录后保持。
- **密码恢复**：可在服务器本地运行恢复命令重置管理员密码并强制所有网页会话失效。

## 访问

默认监听 `0.0.0.0:8088`：

```text
http://<服务器IP>:8088
```

初始管理员账号：

```text
admin / admin
```

**首次登录后请立即在“安全设置”中修改密码。** 默认密码仅用于首次初始化。

## 已部署服务

本机已安装 systemd 单元：

```bash
sudo systemctl status nexus-panel
sudo systemctl restart nexus-panel
sudo journalctl -u nexus-panel -f
```

开机自启已启用。服务文件位于 [`deploy/nexus-panel.service`](deploy/nexus-panel.service)，安装命令：

```bash
sudo cp /root/web_maner/deploy/nexus-panel.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now nexus-panel
```

服务以 root 运行，因为创建用户、修改目录属主、写审计日志和向任意用户进程发送信号都需要相应权限。监听端口、防火墙和反向代理需由管理员自行控制。

手动运行（先停止 systemd 服务，避免端口占用）：

```bash
sudo systemctl stop nexus-panel
cd /root/web_maner
python3 server.py
```

## 忘记密码

在服务器终端执行：

```bash
sudo python3 /root/web_maner/manage.py reset-password
```

按提示输入两次新密码。恢复命令要求新密码至少 8 个字符；成功后所有已登录网页会话立即失效，服务无需重启。也可查看凭据状态：

```bash
python3 /root/web_maner/manage.py status
```

> 初始默认密码 `admin` 仅为初始化入口；忘记密码后的新密码必须符合至少 8 位的策略。

## 创建用户时执行的操作

界面创建用户时，后端使用参数数组调用系统命令，不经过 shell，避免命令注入。默认流程：

```text
useradd -m -U -s /bin/bash -G <group> [-c <fullName>] <username>
chpasswd                       # 密码通过标准输入传入，不出现在命令行和审计中
mkdir -p /data/scratch/<username>
chown <username>:<group> /data/scratch/<username>
chmod 2775 /data/scratch/<username>
chmod -R a+rX /data/scratch/<username>
usermod -aG <group> <username>
```

说明：

- 默认用户组为 `usergroup`，可在添加用户时选择其他已有用户组。
- 未填写密码时，后端生成 20 位随机强密码，只在创建成功后的弹窗中显示一次，不会写入日志。
- 若账户创建后目录配置部分失败，用户仍会保留，但界面会明确显示警告，便于人工修复。
- **路径说明**：需求中的命令使用了 `/home/<username>/data/scratch/<username>`，而实际共享目录是 `/data/scratch/<username>`。因此程序对真实路径 `/data/scratch/<username>` 执行 `chmod -R a+rX`；如果 Home 下的兼容路径确实存在，也会额外对其执行一次，绝不会创建这个错误的兼容路径。
- 如果系统尚未创建默认组，需先执行：

```bash
sudo groupadd usergroup
```

创建用户前请确认 `/data/scratch` 存在且 root 可写：

```bash
sudo mkdir -p /data/scratch
```

## 进程终止保护

以下进程不能被网页终止：

- PID 1；
- NEXUS 服务自身进程及其祖先进程；
- 内核线程；
- 僵尸进程；
- 不存在或已结束的进程。

实际发信号优先使用 `pidfd_open` + `pidfd_send_signal`，避免 PID 复用导致误杀；不可用时回退到常规信号。支持 SIGTERM 与 SIGKILL，前端必须二次确认，所有操作写入审计日志。

## 配置

配置文件在首次启动时自动生成：`/root/web_maner/config.json`（权限 `600`）。修改后重启服务生效。

| 键 | 默认值 | 说明 |
|---|---|---|
| `host` | `0.0.0.0` | 监听地址 |
| `port` | `8088` | 监听端口 |
| `refresh_seconds` | `2` | 遥测采样与 SSE 推送间隔 |
| `session_hours` | `12` | 网页会话有效期 |
| `scratch_root` | `/data/scratch` | 共享目录根路径 |
| `default_group` | `usergroup` | 创建用户时默认组 |
| `top_processes` | `80` | 进程表候选数量 |
| `user_usage_refresh_seconds` | `300` | `du` 磁盘扫描间隔 |
| `cookie_secure` | `false` | 仅在 HTTPS 部署时设为 `true` |
| `trust_proxy` | `false` | 置于可信反向代理后设为 `true`，使用 `X-Forwarded-For` 识别客户端 IP |

数据目录：

```text
/root/web_maner/data/auth.json      # scrypt 凭据，0600
/root/web_maner/data/audit.log     # JSON Lines 审计日志，5 MB 轮转
/root/web_maner/data/user_usage.json
```

## 安全须知

- 当前默认是 **HTTP + 0.0.0.0 + 弱初始密码**，仅适合可信内网。请立即修改密码，并建议配置防火墙只允许管理网段访问 8088。
- 公网或跨网段使用时，请置于 Nginx/Caddy 等 TLS 反向代理之后，并在 `config.json` 中设置 `cookie_secure: true`；若代理可信，再设置 `trust_proxy: true`。
- 不要将服务以非 root 用户运行并同时授予范围过大的免密 sudo；本项目的 systemd 单元直接以 root 运行。
- 登录失败限制为每个来源 IP 15 分钟内 8 次。
- 修改或重置管理员密码会使所有会话失效。
- 创建用户、创建组、终止进程均写入审计日志；密码和密码哈希不会写入审计。
- `config.json` 与 `data/` 不纳入任何公共备份或代码仓库。

## 项目结构

```text
/root/web_maner
├── server.py                  # HTTP 服务、路由、SSE、安全头
├── manage.py                  # 本地密码恢复与状态 CLI
├── config.json                # 运行配置（自动生成）
├── core/
│   ├── auth.py                # scrypt 凭据、会话、CSRF、登录限流
│   ├── collector.py           # /proc、/sys、nvidia-smi 遥测采集
│   ├── settings.py            # 配置加载与校验
│   └── sysadmin.py            # 用户/组管理、du 扫描、进程信号、审计
├── static/
│   ├── index.html             # 双页控制台
│   ├── login.html             # 登录页
│   ├── css/app.css            # 深色/白色双主题视觉系统
│   └── js/{app,login,theme}.js # 前端逻辑与主题切换
├── deploy/nexus-panel.service
└── data/                      # 运行时状态（受限权限）
```

## HTTP 接口

公开：`/api/health`、`/api/auth/session`、`/api/auth/login`。

登录后：`/api/auth/logout`、`/api/auth/password`、`/api/metrics`、`/api/stream` (SSE)、`/api/users`、`/api/users/refresh-usage`、`/api/processes`、`/api/processes/kill`、`/api/groups`、`/api/audit`。

所有写请求需携带会话对应的 `X-CSRF-Token`。

## 运行环境验证

当前服务器验证结果：

- Ubuntu 22.04.5，内核 6.8.0-40；
- 2 × AMD EPYC 7763，硬件 128 物理核 / 256 逻辑核；当前 255 在线，CPU 255 因内核未激活显示为离线；
- 251 GiB 内存；
- 2 × NVIDIA GeForce RTX 4090（48 GB），`nvidia-smi` 自动识别；
- 磁盘 `/` 与 `/data` 容量读取正常；
- 登录、修改密码、CLI 恢复、用户/组创建、Scratch 权限、SSE、进程 SIGTERM、PID 1 保护、审计与移动端布局均已完成端到端测试。

### 当前 CPU 255 离线原因

启动日志显示 `x2apic enabled by BIOS`，随后因 `IRQ remapping doesn't support X2APIC mode` 回退到 xAPIC，最后只激活了 255 个处理器。xAPIC 的 APIC ID 255 是保留广播地址，因此最后一个逻辑核心无法上线。面板会如实显示 `255 / 256`，并将 CPU 255 标为离线。

如要恢复完整 256 逻辑核心，需要进入 BIOS 开启 AMD IOMMU / SR-IOV 与 x2APIC，并确认内核启用中断重映射（通常需启用 IOMMU 后再重启验证）。这是固件/中断重映射层面的调整，不能由面板热修复。修改前建议先备份并确认业务允许重启。