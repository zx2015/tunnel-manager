# SSH Tunnel Manager

根据配置文件自动化管理多个 SSH 隧道的生命周期的 Python 应用：启动、监控、异常重连、优雅退出，并提供配置校验与单实例防护等运维支持。

## 功能

- **基于配置**: 通过 `config.yaml` 灵活定义所有主机和隧道。
- **多种隧道类型**: 支持本地 (`-L`)、远程 (`-R`) 和动态 (`-D`) 端口转发。
- **主机合并转发**: 同一主机的多条隧道合并到单个 SSH 进程（`方案 A`），减少认证开销。
- **自动重连**: 当隧道意外断开或健康检查失败时，自动尝试重新连接。
- **退避策略**: 重连失败时按指数退避延迟（5/15/30/60/120/180s）重试，避免对服务器造成压力。
- **主机故障转移**: 支持为单个主机配置多个 IP/域名，在连接失败时自动轮询尝试。
- **真实连通性检测**: 每 30 秒对本地绑定端口做 TCP 探测，识别"进程存活但隧道僵死"的情况并强制重启。
- **优雅退出**: 捕获 `Ctrl+C` / `SIGTERM`，确保关闭所有已建立的隧道后再退出，防止产生孤儿进程。
- **单实例保护**: 通过 advisory file lock 防止重复运行；第二个实例启动时立即退出码 2。
- **配置校验子命令**: `--check-config` 不启动 SSH、不获取运行锁，便于在普通用户下预检配置。
- **日志记录**: 记录详细的运行日志到 `tunnel_manager.log` 文件（按天轮转）。

## 安装

1.  克隆或下载本仓库。
2.  安装所需的 Python 依赖包:

    ```bash
    pip install -r requirements.txt
    ```
3.  复制脱敏的 `config.example.yaml` 为 `config.yaml`，并按需修改（占位符 `example.com` / `your_ssh_user` / `/path/to/your/private/key` 替换为真实值）。**`config.yaml` 已加入 `.gitignore`，不会被提交。**
3.  复制脱敏的 `config.example.yaml` 为 `config.yaml`，并按需修改（占位符 `example.com` / `your_ssh_user` / `/path/to/your/private/key` 替换为真实值）。**`config.yaml` 已加入 `.gitignore`，不会被提交。**

## 配置文件

`config.yaml` 结构：

| 字段 | 说明 |
|------|------|
| `ssh_options` | 全局默认 SSH 参数（如 `ServerAliveInterval`、`ConnectTimeout`、`IdentityFile` 等）。 |
| `hosts_config` | 主机定义。`hostname` 支持数组，用于故障转移；`user`/`port`/`IdentityFile` 按主机覆盖全局。 |
| `tunnels_config` | 隧道列表，每条引用 `hosts_config` 中的 `host` 别名，并指定 `type` / `local_bind` / `remote_bind`。 |
| `logging` | `log_file_path`（相对路径会自动以脚本目录为基准）和 `backup_count`。 |
| `reconnect`（可选） | 健康检测与重连退避的可调参数，见下。缺省时使用内置默认值。 |

`reconnect` 段落（全部可选，缺省则用内置默认值）：

| 字段 | 说明 | 默认值 |
|------|------|--------|
| `health_check_interval` | 每隔多少秒对本地绑定端口做一次 TCP 连通性探测。 | `30` |
| `retry_reset_after_seconds` | 重连成功后需要持续健康多久才清零退避计数（避免刚重连成功就重置导致的重连风暴）。 | `60` |
| `backoff_schedule` | 第 N 次连续失败对应的等待秒数列表；超出表长后固定使用最后一个值。 | `[5, 15, 30, 60, 120, 180]` |

```yaml
reconnect:
  health_check_interval: 30
  retry_reset_after_seconds: 60
  backoff_schedule: [5, 15, 30, 60, 120, 180]
```

### 配置校验规则

`--check-config` 和正常启动共用同一套严格校验逻辑。以下情况会被拒绝并返回退出码 `1`：

- `ssh_options` 不是非空字典，或缺少 `ssh_command_path`。
- `hosts_config` 不是非空字典。
- `hosts_config` 中任一主机缺少非空 `hostname` 列表或 `user`。
- `tunnels_config` 不是列表。
- `tunnels_config` 中任一隧道缺少 `host`、`type` 或 `local_bind`。
- `type` 不是 `local`、`remote` 或 `dynamic`。
- `type` 为 `local` 或 `remote` 时缺少 `remote_bind`。
- 隧道引用的 `host` 未在 `hosts_config` 中定义。
- `local` / `dynamic` 隧道使用了重复的 `local_bind`（本地监听端口冲突）。
- 同一 `host` 下的 `remote` 隧道使用了重复的 `remote_bind`（远端监听端口冲突）。
- `reconnect`（若存在）不是字典；或 `health_check_interval` 不是正数；或
  `retry_reset_after_seconds` 是负数；或 `backoff_schedule` 不是非空的数字列表。

注意：`remote` 隧道的 `local_bind` 是本地目标服务地址，不是本地监听端口；不同远端主机可以反向转发到同一个本地服务，例如多台远端机器都转发到本机 `127.0.0.1:8080`。

示例：

```yaml
ssh_options:
  ssh_command_path: /usr/bin/ssh
  ServerAliveInterval: 20
  ExitOnForwardFailure: yes

hosts_config:
  public-server:
    hostname: [example.com]
    user: your_ssh_user
    port: 22
    IdentityFile: /path/to/your/private/key

tunnels_config:
  - host: public-server
    type: local
    local_bind: 127.0.0.1:3131
    remote_bind: 127.0.0.1:3128
```

## 使用方法

### 1. 校验配置（推荐先跑）

启动隧道前先预检配置：只解析 YAML 与必要字段，不启动 SSH 进程，也不获取运行锁（普通用户也能跑）：

```bash
python3 tunnel-manager.py --check-config
python3 tunnel-manager.py --check-config /path/to/config.yaml
```

退出码：`0` 表示合法；非零表示配置有误，错误信息会打印到终端。

### 2. 运行应用

```bash
# 使用默认 config.yaml（脚本所在目录）
python3 tunnel-manager.py

# 指定配置
python3 tunnel-manager.py /path/to/config.yaml
```

启动后会立即建立所有隧道，并持续监控。日志写到 `tunnel_manager.log`（按天轮转，保留最近 3 份）。

### 3. 停止应用

在前台终端按 `Ctrl+C`，或向进程发送 `SIGTERM`。应用会终止所有 SSH 子进程、释放运行锁后退出。

## 退出码约定

| 退出码 | 含义 |
|--------|------|
| 0 | 正常运行结束（关闭时所有主机均处于健康 `running` 状态），或 `--check-config` 校验通过 |
| 1 | 配置文件加载失败（YAML 错误、缺少必需字段、文件不存在）；或收到关闭信号时仍有主机处于非健康（持续重连中）状态 |
| 2 | 已有 tunnel-manager 实例在运行（锁冲突） |
| 3 | 锁文件无法创建（通常是因为 `/var/run` 无写权限） |

## 运行锁

应用启动时会在 `/var/run/tunnel-manager.lock` 放置一个 advisory file lock，并写入当前 PID。该机制防止同一台机器上误启多份 tunnel-manager 造成端口争用与重连风暴。

- 正常退出（`Ctrl+C` / `SIGTERM`）会自动释放锁。
- 异常崩溃（`SIGKILL`）时，操作系统会在进程退出后自动释放锁；锁文件本身可能保留，仅作为下次启动显示"已有 PID"的诊断信息。

## 故障排查

**启动报"已有实例在运行 (PID=...)"**

1. 用 `ps -p <PID>` 确认该进程是否真的存在。
2. 若进程已死、但锁仍在，说明上一次异常崩溃。可手动删除 `/var/run/tunnel-manager.lock` 后重启。

**启动报"无法创建锁文件 ... 权限错误"**

`/var/run` 通常只有 root 可写。以 root 启动即可；如确需以非 root 用户运行，请让管理员在 systemd unit 中通过 `RuntimeDirectory=tunnel-manager` 自动创建目录，或使用 `lock_path` 注入（见源码）。

**隧道频繁重连，但日志里 SSH 退出码非 0**

当前实现已将 SSH 子进程的 stdout/stderr 重定向到 `DEVNULL`（防止管道未消费导致阻塞）。如需更详细的 SSH 诊断，建议临时改用 `ssh -v` 手动复现：

```bash
ssh -v -N -T -L 127.0.0.1:3131:127.0.0.1:3128 user@host
```

**`--check-config` 通过但启动失败**

`--check-config` 仅校验配置文件结构，不会建立实际 SSH 连接。完整启动还需要：

- 当前用户对 `/var/run` 有写权限（运行锁）
- 当前用户对 `IdentityFile` 有读权限
- 网络可达 `hosts_config` 中的 `hostname`

## 开发

### 运行测试

```bash
python3 -m unittest discover -v -s tests
```

测试覆盖：单实例锁、SSH 子进程输出处理、`--check-config` 子命令。

### 添加新主机或隧道

只需修改 `config.yaml`，无需重启——但本程序不在运行时热加载，修改后需要：

```bash
# 1. 校验新配置
python3 tunnel-manager.py --check-config

# 2. 重启进程
systemctl restart tunnel-manager   # 若以 systemd 部署
# 或在前台终端按 Ctrl+C 后再次启动
```