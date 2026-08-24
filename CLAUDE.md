# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概览

`tunnel-manager.py` 是一个**单文件** Python CLI 应用，根据 `config.yaml` 自动化管理多个 SSH 隧道的生命周期：启动、监控、异常重连、优雅退出，并提供配置校验与单实例防护等运维支持。

代码全部在 `tunnel-manager.py` 一个文件中，没有 package/build 步骤。测试在 `tests/` 目录下。

## 常用命令

```bash
# 安装依赖（仅 PyYAML）
pip install -r requirements.txt

# 运行完整测试套件
python3 -m unittest discover -v -s tests

# 运行单个测试文件 / 类 / 方法
python3 -m unittest tests.test_start_tunnel -v
python3 -m unittest tests.test_start_tunnel.StartTunnelOutputHandlingTests -v
python3 -m unittest tests.test_start_tunnel.StartTunnelOutputHandlingTests.test_uses_devnull_for_stdout_and_stderr -v

# 校验配置（不启动 SSH、不获取运行锁，普通用户也能跑）
python3 tunnel-manager.py --check-config [/path/to/config.yaml]

# 启动隧道管理器
python3 tunnel-manager.py [/path/to/config.yaml]
```

**注意**：本仓库没有配置 linter。

## 核心架构（`tunnel-manager.py`）

### 初始化顺序
`TunnelManager.__init__` 中各步骤**顺序敏感**：
load+validate config → setup logging → acquire singleton lock → group tunnels by host。**不要调整顺序**。

### "方案 A" 隧道合并（核心设计）
`_group_tunnels_by_host` 把 `tunnels_config` 中引用同一 `host` 的所有隧道合并到同一个 SSH 进程（通过多条 `-L`/`-R`/`-D` 标志），**而不是**每条隧道一个进程。目的是减少认证开销。

这导致 `managed_tunnels` 按 **host** 维度管理（不是按单条隧道），所有监控/重连逻辑以 host 为单位。

### `build_ssh_command`
- 合并全局 `ssh_options` 与 per-host 覆盖（**host 覆盖全局**）
- 强制设置 `ControlMaster=no`（脚本自行管理进程生命周期）
- 通过 `hostname_index % len(hostnames)` 在 `hosts_config[host]['hostname']` 列表中轮换 IP，用于故障转移
- 其他 host 级 key（如 `ProxyCommand`/`IdentityFile`）会原样转为 `-o key=value` 参数

### `start_tunnel`
使用 `stdout=stderr=DEVNULL` 启动 SSH。**严禁改成 `PIPE`**——如果管道不被持续消费，~64KB 后子进程会阻塞，进程"存在但已僵死"，健康检查会误判。这一回归由 `tests/test_start_tunnel.py` 专门守护。

### `run()` 主循环
1 秒一轮询所有 host。每轮对每个 host：
1. `process.poll()` 检查进程是否还在
2. 每 `HEALTH_CHECK_INTERVAL`（30s）做一次真实 TCP 探测（`check_port_health` 始终连 `127.0.0.1`，**绝不连 `0.0.0.0`**）
3. **关键：健康检查跳过 `remote` 类型的 tunnel**——因为 `remote` 的 `local_bind` 是本地目标服务地址（转发终点），不是隧道自身监听的端口，探测它语义不匹配
4. 进程死亡或健康检查失败：杀掉进程，调度非阻塞重连（per-host `next_retry_at` 时间戳）

**非阻塞退避**是另一关键点：失败 host 只记一个 `next_retry_at`，主循环继续轮询其他 host，**任何 host 的退避等待都不阻塞对其他 host 的监控**。退避序列：`calculate_backoff_delay` 返回 0/5/15/30/60/...，封顶 180s。

**`retry_count` 延迟清零**：重连成功不会立即清零 `retry_count`，需要持续健康 `RETRY_RESET_AFTER_SECONDS`（60s）后才在健康检查中清零，避免对不稳定远端的重连风暴。每次重连尝试都会让 `current_hostname_index += 1` 做 IP 故障转移。

### 信号处理
`_setup_signal_handlers` 只置位 `self.running = False`，**所有清理工作**（终止子进程、释放锁、`sys.exit(0)`）在 `run()` 主循环退出后由 `shutdown()` **统一执行一次**。**严禁在信号处理器内做完整清理**——清理过程中收到第二个信号会导致在遍历 `managed_tunnels` 或释放锁时重入，造成状态损坏或重复释放。

### 单实例锁
`_acquire_lock`/`_release_lock` 使用 advisory `fcntl.flock` 锁 `/var/run/tunnel-manager.lock`（可通过 `lock_path` 注入覆盖，用于测试），写入当前 PID。第二个实例退出码 `2`；无法创建锁文件退出码 `3`。

### `--check-config` 子命令
通过 `TunnelManager.__new__`（**跳过 `__init__`**）构造实例，然后调用 `_check_config`，确保配置校验**不触发**日志初始化、锁获取、SSH 启动——普通用户也能跑。

## 配置校验（`_validate_config`）

启动和 `--check-config` 共用同一份严格校验逻辑。任何错误抛 `ValueError`，`load_config` 捕获后退出码 `1`。

**容易踩坑的语义差异**（修改时必须保留）：
- `local`/`dynamic` 类型的 `local_bind` 是**本地监听端口**，必须**全局唯一**
- `remote` 类型的 `local_bind` 是**本地目标服务地址**（可跨 host 重复），`remote_bind` 才是远端监听端口，必须**同 host 内唯一**（不同 host 的 SSH 各自监听，不冲突）
- host 配置中除 `hostname`/`user`/`port` 之外的任何 key 都会被原样转成 `-o key=value` ssh 参数，因此必须校验为标量（`str`/`int`/`float`/`bool`）——避免 list/dict 拼写错误生成非法命令行

详细规则见 README "配置校验规则" 表格。

## 退出码

| 码 | 含义 |
|----|------|
| 0 | 正常退出 / `--check-config` 校验通过 |
| 1 | 配置文件加载失败（YAML 错误、缺字段、文件不存在） |
| 2 | 已有实例在运行（锁冲突） |
| 3 | 锁文件无法创建（典型：`/var/run` 无写权限） |

## 测试约定

- 源文件名是 `tunnel-manager.py`（**带连字符**，不能直接 `import`）。所有测试通过 `importlib.util.spec_from_file_location` 加载到 `sys.modules["tunnel_manager"]`——**新测试文件必须沿用这个模式**。
- 测试通过 `lock_path` 与 `config_path` 注入，避免触碰真实 `/var/run` 和仓库 `config.yaml`。
- 修补 `subprocess.Popen` 时必须 patch `tunnel_manager.subprocess.Popen`（不是 stdlib 的），且**不要**在 patch 上下文里用真实的 `Popen` 类作为 mock 的 `spec`（会触发 `InvalidSpecError`）。
- `tests/test_run_loop.py` 验证 `run()` 的关键行为：非阻塞退避、`retry_count` 延迟清零、跳过 `remote` tunnel 健康检查。它通过 patch `tunnel_manager.time.time`/`time.sleep` 并**每个测试只调用 `run()` 一次**——`run()` 每次调用都会从 `grouped_configs` 重新初始化 `managed_tunnels`，重复调用会**静默覆盖**前次状态而不是恢复。

## 项目记忆 / 运维文档

- `.learnings/` 含历史调查笔记（`knowledge/`、`experience/`、`best_practice/`）。例如 `experience/systemd-service-setup.md` 记录了 `Restart=always` 的 systemd unit 配置。**部署/运维相关问题先查这里**。
- 仓库根的 `README.md` 是用户文档主入口。
- `.github/copilot-instructions.md` 含与本文件互补的开发细节（与本文件冲突时，以仓库实际行为为准）。

## 关键约束速查

| 不能做 | 原因 |
|--------|------|
| 把 `start_tunnel` 的 `DEVNULL` 改成 `PIPE` | 未消费管道会填满并阻塞 SSH 进程，表现为"僵死" |
| 在信号处理器内做清理 | 二次信号会重入，导致状态损坏 |
| 让 `remote` tunnel 参与 TCP 健康检查 | 探测的是本地目标服务存活，不是隧道本身 |
| 在 `run()` 里 `time.sleep(delay)` 阻塞等退避 | 会冻结对其他 host 的监控/重启 |
| 把 `--check-config` 走完整的 `__init__` | 会触发日志初始化和锁获取，普通用户就跑不了 |
| 调整 `__init__` 中 load→logging→lock→group 的顺序 | 顺序敏感，违反会引入死锁或重复初始化 |
| 测试里直接 `import tunnel_manager` | 文件名带连字符，必须用 `importlib` 加载 |
| 测试里对 `subprocess.Popen` 用真实 `Popen` 作 mock `spec` | 触发 `InvalidSpecError` |
