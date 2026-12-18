# NEXUS 分布式参数扫描使用说明

`distributed_sweep.py` 用于把一个参数扫描任务拆分到本机与多个远端 NEXUS 节点上执行，并自动完成用例分配、远端提交、进度跟踪、结果回收和离线接管。

- 脚本位置（共享副本，普通用户可执行）：`/data/scratch/zhouzhen/web_maner/distributed_sweep.py`
- 源码位置（管理员维护）：`/root/web_maner/distributed_sweep.py`
- 共享配置：`/etc/nexus/remotes.json`
- 依赖：Python 3 标准库，无需安装额外包；远端需部署 `remote_agent.py`

## 目录

1. 前置条件
2. 最快上手
3. 核心参数
4. 本机 / 远端分配：`--local-slots`
5. 远端离线与网络等待
6. 远端提交与结果回收
7. 运行目录与日志
8. 完整参数表
9. 常用示例
10. 常见问题
11. 安全说明

---

## 1. 前置条件

### 1.1 管理员在面板中配置远端节点

打开 NEXUS 面板的“远端节点”页面：

1. 添加远端节点：填写名称、地址（只填协议、IP、端口）、代理令牌和并发数。
2. 确认节点状态为“在线”。
3. 打开“远端计算参与”开关。

远端节点必须运行 `remote_agent.py`，并使用与面板中相同的令牌：

```bash
python3 remote_agent.py --host 0.0.0.0 --port 8791 --token "<与面板一致的令牌>"
```

只有同时满足以下条件的节点会参与计算：

- 节点配置为启用；
- 面板中的“远端计算参与”开关已打开；
- 节点当前可访问。

### 1.2 共享配置

面板与所有用户共用同一份配置：

```text
/etc/nexus/remotes.json
```

该文件由管理员通过面板维护，普通用户只读。脚本默认读取这个路径，因此提交命令不需要再带 `--config`。

注意：为了满足“所有用户无需额外参数即可运行”的要求，该配置文件对**本机所有用户可读**，其中包含远端代理令牌。请只在受信任的多用户环境中使用；如需收紧权限，请让管理员改为受控组可读，并相应调整部署方式。

### 1.3 运行目录权限

在当前目录下启动脚本即可，用户需要：

- 读取共享配置的权限；
- 在当前目录创建 `distributed-results/` 的写权限；
- 若使用 `--template` 指定模板目录，需要读取该目录。

---

## 2. 最快上手

在包含求解器模板的目录中执行：

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --input-file input.dat \
  --values 6,8,10,12 \
  --outputs "result.dat,post/*.txt" \
  --command "mpirun -np 2 ffw2d-antlength"
```

这条命令会：

1. 读取 `/etc/nexus/remotes.json`；
2. 探测所有已启用的远端节点；
3. 按并发权重把 4 个用例分配给本机和远端；
4. 在本机与远端同时执行；
5. 下载远端输出，汇总结果；
6. 写入运行日志和 `summary.json`。

默认行为：

- `--template` 省略时为当前目录；
- 本机以 1 个并发参与计算；
- 所有在线远端节点一起参与，用例按节点数平均分配；
- 默认把模板目录内的全部文件上传到远端（可用 `--send-file` 只传部分文件）；
- 远端离线时，本机份额结束后默认等待 5 分钟再接管；
- 运行目录自动创建为 `./distributed-results/run-<时间戳>-<pid>/`；
- 运行结束后输出各服务器耗时和总耗时。

---

## 3. 核心参数

### 3.1 任务与模板

| 参数 | 说明 | 默认值 |
| --- | --- | --- |
| `--template` | 模板目录。省略时为当前目录 | `.` |
| `--input-file` | 需要按参数重写的输入文件，相对 `--template` | 空 |
| `--send-file` | 只把这些文件/目录/glob 上传到远端；省略则上传全部模板文件 | 全部 |
| `--key` | 输入文件中要替换的参数名 | `turb_m_mode` |
| `--values` | 参数值列表，逗号或空白分隔 | 空 |
| `--values-file` | 参数值文件，支持逗号和换行，`#` 后为注释 | 空 |
| `--outputs` | 每个用例需要回收的输出文件 glob，逗号分隔，必须是相对路径 | 必填 |
| `--command` | 计算命令 | `mpirun -np 2 ffw2d-antlength` |
| `--env` | 额外的环境变量，格式 `KEY=VALUE`，可重复 | 空 |
| `--case-timeout` | 单个用例超时时间（秒），`0` 表示不限制 | `0` |

`--command` 默认值只适用于本项目的 `ffw2d-antlength` 求解器。使用其他程序时务必覆盖。

#### 只上传部分文件：`--send-file`

默认会把 `--template` 目录中的全部文件上传到每个远端。若模板里包含只有本机才需要的大文件或无关文件，可以用 `--send-file` 限制上传内容：

```bash
--send-file input.dat
--send-file "mesh/*.dat,post/process.sh"
--send-file mesh --send-file common
```

规则：

- 路径相对于 `--template`，可使用文件、目录或 glob；
- 可重复多次，也可用逗号分隔；
- 目录表示该目录下的全部文件（如 `mesh` 等价于 `mesh/**`）；
- `--input-file` 即使没有匹配到也会自动加入；
- 只影响上传到远端的文件，本机用例仍然使用完整模板；
- 某个模式没有匹配到任何文件时会直接报错，避免静默漏传；
- 不能使用绝对路径或 `..`。

模板加载时仍会跳过 `.git`、`.hg`、`.svn`、`__pycache__`、`.venv`、`venv`、`distributed-results` 以及 `--exclude` 指定的内容。

### 3.2 参数值写法

`--values` 支持逗号或空白分隔：

```bash
--values 6,8,10,12
--values "6 8 10 12"
```

支持整数或浮点范围，三段式格式为 `起点:步长:终点`：

```bash
--values 6:12        # 起点:终点，默认步长 1 -> 6,7,8,9,10,11,12
--values 6:2:14      # 起点:步长:终点 -> 6,8,10,12,14
--values 0.0:0.25:1.0
--values 128:6:256   # 128,134,...,254
--values 128:-6:6    # 递减：128,122,...,8
```

也可以从文件读取：

```bash
--values-file values.txt
```

`values.txt` 示例：

```text
# 以 # 开头的内容会被忽略
6,8,10
12 14 16
```

### 3.3 输入文件重写

提供 `--input-file` 时，每个用例会复制一份模板，并把输入文件中 `--key` 对应的值替换为当前参数值。

支持的写法：

```text
turb_m_mode = 6
turb_m_mode: 6
turb_m_mode 6
```

行尾的 `#` 或 `!` 注释会保留。例如：

```text
turb_m_mode = 6   # baseline
```

会被改写为：

```text
turb_m_mode = 8   # baseline
```

如果输入文件中找不到 `--key`，脚本会在启动阶段直接报错，不会提交任何任务。

不提供 `--input-file` 时，模板文件原样复制，不修改任何内容；脚本会通过环境变量把参数传给计算命令：

```text
NEXUS_CASE_ID      用例编号，例如 case-0003
NEXUS_CASE_KEY     参数名
NEXUS_CASE_VALUE   当前参数值
NEXUS_CASE_DIR     当前用例目录
```

计算命令需要自行读取这些环境变量。例如 `run.sh`：

```bash
#!/usr/bin/env bash
echo "running ${NEXUS_CASE_ID}, ${NEXUS_CASE_KEY}=${NEXUS_CASE_VALUE}"
./solver --mode "${NEXUS_CASE_VALUE}"
```

然后使用：

```bash
--command "bash run.sh"
```

注意：`--command` 不经过 shell，`$NEXUS_CASE_VALUE` 这类写法不会被展开，必须由被调用的脚本或程序读取环境变量。

`--value-separator` 是预留参数，当前版本重写输入时直接写入参数值，不会改变参数内部的空格。

---

## 4. 本机 / 远端分配：`--local-slots`

| 写法 | 含义 |
| --- | --- |
| 省略 | 本机参与，默认 1 个并发；所有已启用远端一起参与；用例按节点数平均分配（本机算一个节点） |
| `--local-slots N`（N > 0） | 本机以 N 个并发参与；所有已启用远端一起参与；用例按并发权重分配 |
| `--local-slots 0` | 本机不参与初始分配，所有用例按并发权重分配给远端 |
| `--local-slots -1` | 全部在本机执行，忽略所有远端 |
| `--local-only` | 同 `-1`，忽略所有远端 |
| `--local-only --local-slots N` | 全部在本机执行，本机并发为 N |

省略 `--local-slots` 时是**平均分**。例如 22 个用例、本机 + 1 个远端，则本机和远端各 11 个；本机仍按 1 个并发逐个执行。

明确指定 `--local-slots N` 时才按并发权重分配。例如本机 2 并发、远端 A 4 并发、远端 B 8 并发，则大致按 2:4:8 的比例拆分。

远端的实际并发取以下两者的较小值：

- 面板中该节点配置的并发数；
- 远端代理启动时声明的可用并发数。

### 常用组合

全部远端执行：

```bash
--local-slots 0
```

全部本地执行：

```bash
--local-slots -1
```

本机 8 并发 + 所有远端：

```bash
--local-slots 8
```

---

## 5. 远端离线与网络等待

### 5.1 发生场景

远端在以下情况会被视为不可用：

- 启动时探测不到；
- 运行过程中连续失败达到 `--offline-retries`；
- 远端作业长时间无进度（需要配置 `--stall-seconds`）。

远端启动时离线仍会保留它的份额。如果本机计算期间远端恢复，脚本会自动提交该份额；如果一直没有恢复，则进入离线接管流程。

### 5.2 默认等待时间

默认等待时间来自共享配置：

```json
{
  "net_wait_minutes": 5
}
```

管理员可以在面板“远端节点”页面的“离线接管等待”中修改，保存后会写入 `/etc/nexus/remotes.json`。

等待规则：

1. 本机份额结束后，检查远端状态；
2. 离线远端进入等待期；
3. 等待期内继续探测远端；
4. 远端恢复：提交或继续远端任务，取消本机接管；
5. 等待超时：把远端未完成用例转回本机执行。

使用 `--local-slots 0` 时没有本机初始份额，等待期从启动后立即开始。

### 5.3 命令行覆盖：`--netdelay`

`--netdelay` 的优先级最高，单位为分钟，可以是小数，也可以是 `0`：

```bash
--netdelay 10    # 本次等待 10 分钟
--netdelay 0     # 立即本地接管，不等待
```

示例：

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --values 6,8,10 \
  --outputs result.dat \
  --command "mpirun -np 2 ffw2d-antlength" \
  --netdelay 0
```

### 5.4 远端在接管后又恢复

如果本机已经开始接续，而远端随后恢复：

- 远端已经完成的结果会被回收；
- 本机正在运行的重复用例会被取消；
- 远端剩余任务会被终止。

---

## 6. 远端提交与结果回收

### 6.1 远端执行过程

每个远端会收到一个作业包，其中包含：

- 需要上传的模板文件（默认全部；用 `--send-file` 可筛选）；
- 每个用例的输入文件（已按参数重写，始终包含）；
- 计算命令；
- 输出 glob；
- 环境变量；
- 可选的单用例超时。

远端代理会按自己的并发数执行用例，并返回进度。脚本定期轮询，日志中会显示类似：

```text
[12:30:01] 远端在线：reflGPUser2（http://10.0.0.8:8791） · ... · 并发 32
[12:30:02] 提交 reflGPUser2：8 个用例，上传约 1.2 MB，job=sweep-...
[12:30:20] reflGPUser2 进度 3/8（运行 2，待运行 3，失败 0）
```

### 6.2 输出文件

`--outputs` 使用相对于每个用例目录的 glob：

```bash
--outputs "result.dat,post/*.txt,logs/*.log"
```

匹配到的文件会：

1. 从远端打包下载并解压到本用例目录；
2. 全部运行结束后，再复制到启动脚本时所在的目录。

完整结果始终保存在运行目录中：

```text
<workdir>/cases/case-0000/
<workdir>/cases/case-0001/
...
```

注意：最后复制到启动目录时，不同用例的同名输出会互相覆盖，日志会提示：

```text
输出同名覆盖：result.dat（case-0000 -> case-0003）
```

本地已有同名文件时，会先删除本地文件，再写入新结果；远端结果解压到用例目录时也按同样规则处理。如果需要保留每个用例的结果，请从 `<workdir>/cases/` 中读取，或在输出文件名中包含参数值。

### 6.3 本机失败后的处理

本机用例失败后，如果存在在线远端，脚本会把本机尚未完成的用例整体转交给一个在线远端重试。没有在线远端时，相关用例会被标记为失败，并在 `summary.json` 中记录原因。

### 6.4 时间统计

脚本会记录每个用例的开始时间、结束时间和实际耗时，并按最终执行服务器汇总：

- 本机；
- 每个远端（同一远端的重试合并统计）；
- 整个运行的总墙钟时间（包含准备、提交、等待和结果回收）。

运行结束时，终端和 `coordinator.log` 会输出类似：

```text
总耗时：2m 05s
  本机：2 用例（完成 2，失败 0），实际耗时 31s，单用例平均 31s，并行度 2.0×
  reflGPUser2：4 用例（完成 3，失败 1），实际耗时 1m 50s，单用例平均 27s，并行度 1.0×
```

字段含义：

| 字段 | 含义 |
| --- | --- |
| `cases` | 最终分配到该服务器的用例数 |
| `done` / `failed` | 完成 / 失败用例数 |
| `wall_seconds` | 服务器实际耗时：首个用例开始到最后一个用例结束 |
| `case_seconds` | 该服务器所有用例耗时之和；并行执行时会大于 `wall_seconds` |
| `avg_case_seconds` | 单用例平均耗时，等于 `case_seconds / timed_cases` |
| `parallelism` | 平均并行度，等于 `case_seconds / wall_seconds` |

并行执行时 `case_seconds` 大于 `wall_seconds` 是正常的：例如 2 个用例各跑 10 分钟、并行执行，实际只占 10 分钟，但用例耗时合计是 20 分钟。比较服务器耗时或与总耗时对照时，请使用 `wall_seconds`。

`summary.json` 中的 `server_timings` 保存同样的数据，`total_seconds` 保存总墙钟时间，每个用例也带有 `server`、`started_at`、`finished_at` 和 `duration_seconds`。

---

## 7. 运行目录与日志

### 7.1 文件都在哪里

默认运行目录（相对于执行命令时的当前目录）：

```text
./distributed-results/run-<YYYYmmdd-HHMMSS>-<pid>/
```

如果指定了 `--workdir`，则使用指定目录。目录结构：

```text
<workdir>/
├── coordinator.log       协调器完整日志（含每服务器耗时、总耗时）
├── summary.json          运行汇总（含时间统计）
└── cases/
    ├── case-0000/
    │   ├── input.dat     模板输入（已按参数重写）
    │   ├── mesh/...      完整模板副本
    │   ├── solver.log    本机计算日志（仅本机执行的用例）
    │   └── result.dat    输出（本机直接生成，或从远端下载）
    └── case-0001/
```

此外：

- 运行结束后，`--outputs` 匹配到的文件会从各用例目录复制到**执行命令时所在的目录**；同名文件按用例顺序覆盖，日志会提示。
- 远端节点上的作业目录由远端代理自行管理（通常在其 agent 根目录下），本脚本只负责上传作业包和下载指定输出，不在本机保留远端临时目录。
- 每个用例的完整结果始终保留在 `<workdir>/cases/case-XXXX/`，不会因为最终复制覆盖而丢失。

### 7.2 summary.json

`summary.json` 包含：

- 总用例数、完成数、失败数；
- 开始/结束时间、`total_seconds` 总墙钟时间；
- `server_timings`：本机和每个远端的用例数、完成/失败数、实际耗时、用例耗时合计、单用例平均耗时、并行度；
- `send_filter` / `send_files`：本次远端上传筛选规则和实际文件列表；
- 每个用例的参数值、状态、执行来源（`server`）、开始/结束时间、耗时、错误信息；
- 工作目录、输出目录、计算命令等。

运行结束后，终端和 `coordinator.log` 会输出：

```text
汇总已写入 .../summary.json
总耗时：2m 05s
  本机：2 用例（完成 2，失败 0），实际耗时 31s，单用例平均 31s，并行度 2.0×
  reflGPUser2：4 用例（完成 3，失败 1），实际耗时 1m 50s，单用例平均 27s，并行度 1.0×
完成 5/6，失败 1
```

### 7.3 后台运行、查询与终止

#### 后台运行

脚本本身不做守护化。直接运行时，终端断开（SIGHUP）会导致控制器退出；请用 `nohup`、`setsid` 或 `tmux`。

```bash
cd /data/scratch/zhouzhen/ffw2d_runs/mutsertest

nohup python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --template . \
  --input-file input.dat \
  --values 6:12 \
  --outputs result.dat \
  --command "mpirun -np 2 ffw2d-antlength" \
  > sweep.out 2>&1 < /dev/null &

echo $!          # 控制器 PID
disown
```

也可以在 `tmux` 中运行，之后重新登录还能接回：

```bash
tmux new -s sweep
# 在 tmux 里执行扫描命令，然后按 Ctrl-b d 脱离
tmux attach -t sweep
```

`nohup` 只忽略 SIGHUP；`setsid` 会创建新会话。完整日志仍写在 `<workdir>/coordinator.log`，`sweep.out` 是终端输出的副本。

#### 查询当前任务

```bash
# 控制器进程
pgrep -af distributed_sweep.py

# 最近的运行目录
ls -td distributed-results/run-* | head

# 实时进度（每 30 秒输出总进度、本机/远端运行数和已用时）
tail -f <workdir>/coordinator.log

# 某个控制器启动的本机子进程
ps --ppid <控制器PID> -o pid,etime,cmd
```

远端任务可同时从面板“远端节点”页面查看，或查看 `coordinator.log` 中的远端进度行。`summary.json` 在运行结束后生成最终汇总。

当前没有内置的 `--status` 子命令，以上是系统自带命令。

#### 终止

```bash
kill -TERM <控制器PID>
```

推荐只对**控制器 PID** 发送 `SIGTERM`：

- 停止本机计算进程；
- 请求远端代理取消剩余任务；
- 回收已完成结果并写入 `summary.json`；
- 以退出码 `130` 结束。

不要用 `kill -9` 终止控制器，除非进程完全卡死；强制终止不会取消远端任务，也不会写最终汇总。若有多个扫描在运行，先用 `pgrep -af distributed_sweep.py` 确认命令行和 PID。

### 退出码

| 退出码 | 含义 |
| --- | --- |
| `0` | 全部完成，输出复制成功 |
| `1` | 有失败用例，或输出复制失败 |
| `2` | 参数、配置或模板错误 |
| `130` | 被 Ctrl-C / SIGTERM 中断 |

中断时，脚本会终止本机进程、请求远端取消剩余任务、回收已有输出并写入汇总。

---

## 8. 完整参数表

| 参数 | 说明 | 默认 |
| --- | --- | --- |
| `--template` | 模板目录 | 当前目录 |
| `--input-file` | 需要重写的输入文件，相对模板目录 | 空 |
| `--send-file` | 只上传匹配的文件/目录/glob 到远端，可重复或逗号分隔 | 全部模板文件 |
| `--key` | 参数名 | `turb_m_mode` |
| `--values` | 参数值列表 | 空 |
| `--values-file` | 参数值文件 | 空 |
| `--value-separator` | 预留参数 | 空格 |
| `--outputs` | 输出 glob，逗号分隔，必填 | 无 |
| `--command` | 计算命令 | `mpirun -np 2 ffw2d-antlength` |
| `--local-slots` | 本机并发/分配模式，见第 4 节 | 省略 = 本机 1 并发 |
| `--case-timeout` | 单用例超时秒数，`0` = 不限 | `0` |
| `--config` | 配置路径 | `/etc/nexus/remotes.json` |
| `--netdelay` | 离线接管等待分钟数，覆盖配置 | 使用配置值 |
| `--workdir` | 运行目录，必须为空或不存在 | 自动生成 |
| `--local-only` | 忽略所有远端 | 关闭 |
| `--exclude` | 额外排除的模板 glob，可重复 | 无 |
| `--env` | 额外环境变量，可重复 | 无 |
| `--poll` | 远端轮询间隔（秒） | `3.0` |
| `--probe-timeout` | 代理请求超时（秒） | `4.0` |
| `--offline-retries` | 连续失败多少次判定离线 | `2` |
| `--stall-seconds` | 远端无进度多少秒后取消并接管，`0` = 关闭 | `0` |
| `--upload-limit-mb` | 单次作业上传大小上限（MB） | `48` |
| `--download-limit-mb` | 单用例输出包大小上限（MB） | `4096` |
| `--dry-run` | 只打印分配计划并退出，不提交任务 | 关闭 |

`--dry-run` 仍会探测远端节点并创建运行目录，但不会提交任何计算任务。

---

## 9. 常用示例

### 9.1 本机 + 所有远端（默认）

```bash
cd ~/projects/case
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --input-file input.dat \
  --values 6:12 \
  --outputs "result.dat,post/*.txt" \
  --command "mpirun -np 2 ffw2d-antlength"
```

### 9.2 只使用远端

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --input-file input.dat \
  --values 6,8,10,12 \
  --outputs result.dat \
  --command "mpirun -np 2 ffw2d-antlength" \
  --local-slots 0
```

### 9.3 只使用本机

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --input-file input.dat \
  --values 6,8,10,12 \
  --outputs result.dat \
  --command "mpirun -np 2 ffw2d-antlength" \
  --local-slots -1
```

### 9.4 不重写输入文件，通过环境变量传参

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --values 0.1,0.2,0.3 \
  --outputs result.dat \
  --command "bash run.sh"
```

### 9.5 自定义模板目录和运行目录

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --template /data/templates/case-A \
  --input-file input.dat \
  --values-file values.txt \
  --outputs "result.dat,post/*.txt" \
  --command "mpirun -np 4 ffw2d-antlength" \
  --workdir /data/scratch/$USER/sweep-run-01 \
  --env OMP_NUM_THREADS=1
```

`--workdir` 必须不存在或为空，否则脚本会拒绝启动。

### 9.6 离线立即接管

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --values 6:12 \
  --outputs result.dat \
  --command "mpirun -np 2 ffw2d-antlength" \
  --netdelay 0
```

### 9.7 先检查分配计划

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --values 6:12 \
  --outputs result.dat \
  --command "mpirun -np 2 ffw2d-antlength" \
  --dry-run
```

### 9.8 只把部分文件上传到远端

```bash
python3 /data/scratch/zhouzhen/web_maner/distributed_sweep.py \
  --template /data/templates/case-A \
  --input-file input.dat \
  --send-file input.dat \
  --send-file "mesh/*.dat" \
  --send-file post \
  --values 6:12 \
  --outputs result.dat \
  --command "mpirun -np 2 ffw2d-antlength"
```

本机用例仍会拿到完整模板；远端只会收到 `input.dat`、`mesh/` 下的 `.dat` 和 `post/` 目录内容。

### 9.9 查看各服务器耗时

运行结束后查看：

```bash
tail -n 20 <workdir>/coordinator.log
python3 -m json.tool <workdir>/summary.json | grep -A 30 server_timings
```

---

## 10. 常见问题

### 10.1 远端没有参与，全部在本机跑

依次检查：

1. 面板“远端计算参与”开关是否打开；
2. 节点是否启用、是否在线；
3. 远端 `remote_agent.py` 是否运行，令牌是否一致；
4. 是否使用了 `--local-slots -1` 或 `--local-only`；
5. 配置文件是否可读：

```bash
python3 -c "from pathlib import Path; p=Path('/etc/nexus/remotes.json'); print(p.is_file(), oct(p.stat().st_mode & 0o777))"
```

### 10.2 提示“没有可运行的参数值”

需要提供 `--values` 或 `--values-file`，例如：

```bash
--values 6,8,10
```

范围格式是 `起点:步长:终点`。例如从 128 到 256、步长 6：

```bash
--values 128:6:256
```

从 128 递减到 6、步长 6（步长用负数）：

```bash
--values 128:-6:6
```

### 10.3 远端离线后多久转回本机

默认使用配置中的 `net_wait_minutes`（默认 5 分钟）。本次运行可覆盖：

```bash
--netdelay 10
--netdelay 0
```

### 10.4 最终目录只看到最后一个用例的输出

启动目录中的同名输出会互相覆盖。完整结果在：

```text
<workdir>/cases/case-XXXX/
```

需要保留全部结果时，请从运行目录读取，或在输出文件名中带上参数值。

### 10.5 远端提示上传包过大

先用 `--send-file` 只上传求解器真正需要的文件，或提高上限：

```bash
--send-file "input.dat,mesh,post"
--upload-limit-mb 96
```

### 10.6 远端提示可执行文件无法运行

远端上传不会保留文件可执行位。请让 `--command` 调用已安装的程序，或通过 `bash script.sh` 执行模板中的脚本。

### 10.7 运行目录已存在且不为空

更换 `--workdir`，或清理旧目录后重试。脚本不会覆盖已有运行目录。

### 10.8 如何只上传部分文件

使用 `--send-file`，详见 3.1 节：

```bash
--send-file "input.dat,mesh/*.dat,post"
```

`--input-file` 会自动加入，不需要重复写。本机用例不受影响，仍使用完整模板。

### 10.9 如何修改共享配置

由管理员在面板“远端节点”页面修改并保存。普通用户不需要、也不应该直接编辑 `/etc/nexus/remotes.json`。

---

## 11. 安全说明

- `/etc/nexus/remotes.json` 目前为 `0644`，本机所有用户可读，其中包含远端节点令牌。
- 浏览器端不会显示明文令牌，但本机用户可以通过文件系统读取。
- 仅将本机共享给可信任用户使用。
- 如需更严格的权限，可改为受控组可读，并只把需要运行分布计算的用户加入该组；此时共享配置的读取方式和部署说明需要同步调整。
- 不要在多人共用的目录中放置包含敏感数据的模板或输出。
