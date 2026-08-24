#!/usr/bin/env python3

import argparse
import fcntl
import yaml
import subprocess
import signal
import sys
import time
import logging
import os
import socket
from logging.handlers import TimedRotatingFileHandler
from typing import Dict, List, Optional
from pathlib import Path

DEFAULT_LOCK_PATH = Path('/var/run/tunnel-manager.lock')

# 以下均为默认值，可在 config.yaml 的可选 `reconnect` 段落中覆盖，详见
# `_validate_config` 中对 `reconnect` 的校验规则以及 README。

# 健康检测间隔（秒）
HEALTH_CHECK_INTERVAL = 30
# 隧道持续健康多久后才清零退避计数（避免刚重连成功就重置，导致真正不稳定的
# 连接在短时间内反复以 0 延迟重试，形成对远端服务器的重连风暴）
RETRY_RESET_AFTER_SECONDS = 60
# 重连退避时间表：第 N 次失败对应的等待秒数（超出表长后固定用最后一个值）
DEFAULT_BACKOFF_SCHEDULE = (5, 15, 30, 60, 120, 180)


def setup_logging(config: dict) -> None:
    """根据配置设置日志记录"""
    log_config = config.get('logging', {})
    log_file_path = log_config.get('log_file_path', 'tunnel_manager.log')
    backup_count = log_config.get('backup_count', 3)

    # 确保日志路径是基于脚本目录的绝对路径，防止写到根目录
    if not os.path.isabs(log_file_path):
        script_dir = Path(__file__).resolve().parent
        log_file_path = str(script_dir / log_file_path)

    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    file_handler = TimedRotatingFileHandler(
        log_file_path,
        when='midnight',
        interval=1,
        backupCount=backup_count
    )
    file_handler.setFormatter(formatter)

    # force=True 会先移除并 close() 根 logger 上所有既存 handler，再装上新的一组
    # （Python 3.8+），比手动 removeHandler+close() 更不容易在未来新增 handler
    # 类型时漏掉清理，从而避免 fd 泄漏 / ResourceWarning。
    logging.basicConfig(
        level=logging.INFO,
        handlers=[stream_handler, file_handler],
        force=True,
    )


class TunnelManager:
    # 类级默认值：即便实例未经过 __init__（例如测试里用 __new__ 构造），
    # self.health_check_interval 等属性也总能取到合理默认值，不会 AttributeError。
    health_check_interval = HEALTH_CHECK_INTERVAL
    retry_reset_after_seconds = RETRY_RESET_AFTER_SECONDS
    backoff_schedule = DEFAULT_BACKOFF_SCHEDULE

    def __init__(self, config_path: Optional[str] = None, lock_path: Optional[str] = None):
        if config_path is None:
            # 默认在脚本所在目录下查找 config.yaml
            script_dir = Path(__file__).resolve().parent
            self.config_path = script_dir / 'config.yaml'
        else:
            self.config_path = Path(config_path).resolve()
        self.lock_path = Path(lock_path).resolve() if lock_path else DEFAULT_LOCK_PATH
        self._lock_file = None

        self.managed_tunnels: Dict[str, dict] = {}
        self.running = True
        self.config = self.load_config()
        self._apply_reconnect_tuning(self.config.get('reconnect') or {})
        setup_logging(self.config)
        self._acquire_lock()

        try:
            # 将隧道配置按主机分组（方案 A：合并 SSH 隧道）
            self.grouped_configs = self._group_tunnels_by_host()
            self._setup_signal_handlers()
            logging.info(f'成功加载配置文件: {self.config_path}')
        except Exception:
            # 锁已经拿到手了：这之后任何一步失败都要先释放锁再把异常抛出去，
            # 不能让锁一直占用到进程退出才被动释放（虽然 OS 会在 fd 关闭时自动
            # 释放 flock，但显式释放更明确，也不依赖"进程必然很快退出"这个假设，
            # 例如未来这里加了会 catch 异常继续跑的代码）。
            self._release_lock()
            raise

    def _apply_reconnect_tuning(self, reconnect_cfg: dict) -> None:
        """用 config.yaml 中可选的 `reconnect` 段落覆盖健康检测/退避相关参数，
        缺省时保留类级默认值（HEALTH_CHECK_INTERVAL/RETRY_RESET_AFTER_SECONDS/
        DEFAULT_BACKOFF_SCHEDULE）。字段合法性已在 _validate_config 中校验过。"""
        if 'health_check_interval' in reconnect_cfg:
            self.health_check_interval = reconnect_cfg['health_check_interval']
        if 'retry_reset_after_seconds' in reconnect_cfg:
            self.retry_reset_after_seconds = reconnect_cfg['retry_reset_after_seconds']
        if 'backoff_schedule' in reconnect_cfg:
            self.backoff_schedule = tuple(reconnect_cfg['backoff_schedule'])

    def _acquire_lock(self) -> None:
        """获取单实例 advisory lock，防止重复运行。"""
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._lock_file = open(self.lock_path, 'a+')
        except OSError as e:
            print(
                f'无法创建锁文件 {self.lock_path}: {e}。'
                f'请确认当前用户对父目录有写权限，或通过 lock_path 注入可写路径。'
            )
            sys.exit(3)
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_file.seek(0)
            existing_pid = self._lock_file.read().strip() or '未知'
            self._lock_file.close()
            self._lock_file = None
            print(
                f'已有 tunnel-manager 实例在运行 '
                f'(PID={existing_pid}, lock={self.lock_path})'
            )
            sys.exit(2)

        self._lock_file.seek(0)
        self._lock_file.truncate()
        self._lock_file.write(f'{os.getpid()}\n')
        self._lock_file.flush()

    def _release_lock(self) -> None:
        """释放单实例 advisory lock。"""
        if self._lock_file is None:
            return
        try:
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            self._lock_file.close()
            self._lock_file = None

    def _group_tunnels_by_host(self) -> Dict[str, List[dict]]:
        """根据 host 键对 tunnels_config 进行分组"""
        groups = {}
        for config in self.config.get('tunnels_config', []):
            host = config['host']
            if host not in groups:
                groups[host] = []
            groups[host].append(config)
        return groups

    def load_config(self) -> dict:
        """加载并验证配置文件"""
        try:
            if not self.config_path.exists():
                raise FileNotFoundError(f"配置文件不存在: {self.config_path}")

            with open(self.config_path, 'r') as f:
                config = yaml.safe_load(f)

            # 顶层 key 存在性
            required_sections = ['ssh_options', 'hosts_config', 'tunnels_config']
            for section in required_sections:
                if section not in config:
                    raise ValueError(f'配置文件缺少必需的 {section} 部分')

            # 严格结构校验
            self._validate_config(config)

            self.ssh_options = config['ssh_options']
            self.hosts_config = config['hosts_config']
            self.tunnels_config = config['tunnels_config']

            return config
        except Exception as e:
            print(f'加载配置文件失败: {str(e)}')
            sys.exit(1)

    @staticmethod
    def _validate_config(config: dict) -> None:
        """对配置结构做严格校验，任何错误抛出 ValueError。

        注意：这是一个不依赖任何实例状态（self）的纯校验函数，只是为了调用方便
        挂在类上；--check-config 等只需要校验、不需要完整 TunnelManager 实例的
        场景可以放心直接调用 `TunnelManager._validate_config(config)`。

        校验项：
        - ssh_options 是非空 dict 且必须含 ssh_command_path
        - hosts_config 是 dict；每条 host 必须含非空 hostname 与 user
        - tunnels_config 是 list；每条必含 host/type/local_bind；
          type 必须是 local/remote/dynamic；local/remote 还需 remote_bind
        - tunnel 的 host 必须引用已定义的 host
        - 不同 tunnel 的 local_bind 不可重复
        - 可选的 reconnect 段落（health_check_interval/retry_reset_after_seconds/
          backoff_schedule）若存在，类型和取值范围必须合法
        """
        def _is_valid_ssh_option_scalar(v):
            """host/ssh_options 里最终会被拼成 `-o key=value` 的字段值必须是
            非空标量：bool 按 yes/no 处理都合法；int 允许 0（很多 ssh 选项用 0
            表示"禁用"，比如 ServerAliveInterval=0 是合法值，不应该被拒绝）；
            但空字符串几乎不可能是任何 ssh 选项的合法取值，直接拒绝。

            注意：故意不接受 float。OpenSSH 的整数类选项（ServerAliveInterval、
            ConnectTimeout 等）期望的是整数字面量，`-o Key=0.0` 这种浮点数
            字面量会被部分 ssh 版本拒绝，且报错只体现为 start_tunnel 里笼统的
            "SSH 退出码: 255"（stderr 已重定向到 DEVNULL），运维很难定位到具体
            是哪个 -o 参数的浮点值导致。与其运行时才暴露，不如在配置校验阶段
            直接拒绝 float，逼用户写成整数。"""
            if isinstance(v, bool):
                return True
            if isinstance(v, int):
                return True
            if isinstance(v, str):
                return v != ''
            return False

        ssh_options = config['ssh_options']
        if not isinstance(ssh_options, dict) or not ssh_options:
            raise ValueError('ssh_options 必须是非空字典')
        if 'ssh_command_path' not in ssh_options:
            raise ValueError('ssh_options 必须包含 ssh_command_path')
        ssh_command_path = ssh_options['ssh_command_path']
        if not isinstance(ssh_command_path, str) or not ssh_command_path:
            raise ValueError('ssh_options.ssh_command_path 必须是非空字符串')

        # ssh_command_path 是可执行文件路径，不会被拼进 -o key=value，单独处理；
        # 其余字段都会被 build_ssh_command 合并为 -o key=value，必须是非空标量。
        for opt_key, opt_value in ssh_options.items():
            if opt_key == 'ssh_command_path':
                continue
            if not _is_valid_ssh_option_scalar(opt_value):
                raise ValueError(
                    f'ssh_options 的 {opt_key} 选项值必须是非空标量 '
                    f'(str/int/bool，不接受 float)，得到 {opt_value!r}；'
                    f'该值会被合并为 ssh -o {opt_key}=value 参数'
                )

        hosts_config = config['hosts_config']
        if not isinstance(hosts_config, dict) or not hosts_config:
            raise ValueError('hosts_config 必须是非空字典')

        for host_key, host_cfg in hosts_config.items():
            if not isinstance(host_cfg, dict):
                raise ValueError(f'host [{host_key}] 配置必须是字典')
            hostnames = host_cfg.get('hostname')
            if not isinstance(hostnames, list) or not hostnames:
                raise ValueError(f'host [{host_key}] 的 hostname 必须是非空列表')
            if not host_cfg.get('user'):
                raise ValueError(f'host [{host_key}] 缺少 user')

            # hostname/user/port 之外的字段会在 build_ssh_command 中原样合并为
            # `-o key=value` 的 ssh 参数，必须是非空标量，否则会生成非法命令或
            # 掩盖拼写错误。
            for opt_key, opt_value in host_cfg.items():
                if opt_key in ('hostname', 'user', 'port'):
                    continue
                if not _is_valid_ssh_option_scalar(opt_value):
                    raise ValueError(
                        f'host [{host_key}] 的 {opt_key} 选项值必须是非空标量 '
                        f'(str/int/bool，不接受 float)，得到 {opt_value!r}；'
                        f'该值会被合并为 ssh -o {opt_key}=value 参数'
                    )

        tunnels_config = config['tunnels_config']
        if not isinstance(tunnels_config, list):
            raise ValueError('tunnels_config 必须是列表')

        seen_local_binds: Dict[str, int] = {}
        seen_remote_binds_per_host: Dict[str, Dict[str, int]] = {}
        for idx, tunnel in enumerate(tunnels_config):
            prefix = f'tunnels_config[{idx}]'
            if not isinstance(tunnel, dict):
                raise ValueError(f'{prefix} 必须是字典')

            for field in ('host', 'type', 'local_bind'):
                if field not in tunnel:
                    raise ValueError(f'{prefix} 缺少必需字段 {field}')

            t_type = tunnel['type']
            if t_type not in ('local', 'remote', 'dynamic'):
                raise ValueError(
                    f'{prefix} 的 type 必须是 local/remote/dynamic，得到 {t_type!r}'
                )
            if t_type in ('local', 'remote') and 'remote_bind' not in tunnel:
                raise ValueError(f'{prefix} 的 type={t_type} 必须包含 remote_bind')

            host_ref = tunnel['host']
            if host_ref not in hosts_config:
                raise ValueError(
                    f'{prefix} 引用了未定义的 host [{host_ref}]'
                )

            local_bind = str(tunnel['local_bind'])

            # local / dynamic：local_bind 是本地监听端口，必须全局唯一。
            # remote：local_bind 是本地目标服务地址，不同远端主机可复用同一本地服务。
            if t_type in ('local', 'dynamic'):
                if local_bind in seen_local_binds:
                    raise ValueError(
                        f'{prefix} 的 local_bind={local_bind} 与 '
                        f'tunnels_config[{seen_local_binds[local_bind]}] 冲突'
                    )
                seen_local_binds[local_bind] = idx

            # remote：remote_bind 是远端监听端口，必须在同一 host 内唯一。
            # 不同 host 的 SSH 服务各自独立监听，端口重复没问题。
            if t_type == 'remote':
                remote_bind = str(tunnel['remote_bind'])
                seen_for_host = seen_remote_binds_per_host.setdefault(host_ref, {})
                if remote_bind in seen_for_host:
                    raise ValueError(
                        f'{prefix} 的 host [{host_ref}] 上 remote_bind={remote_bind} '
                        f'与 tunnels_config[{seen_for_host[remote_bind]}] 冲突'
                    )
                seen_for_host[remote_bind] = idx

        # 可选的 reconnect 段落：覆盖健康检测/退避相关的运行参数
        # （health_check_interval / retry_reset_after_seconds / backoff_schedule）。
        # 缺省时使用模块级默认值，不强制要求配置。
        if 'reconnect' in config and config['reconnect'] is not None:
            reconnect_cfg = config['reconnect']
            if not isinstance(reconnect_cfg, dict):
                raise ValueError('reconnect 必须是字典')

            def _is_positive_number(v):
                return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0

            def _is_nonnegative_number(v):
                return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0

            def _is_nonnegative_int(v):
                # backoff_schedule 的每个元素最终会原样赋给 calculate_backoff_delay
                # 的返回值，其类型注解是 int；health_check_interval/
                # retry_reset_after_seconds 只在 Python 侧做数值比较，允许 float
                # 无妨，但 backoff_schedule 里混入 float 会让"标注是 int，实际
                # 可能是 float"这类签名与行为不一致的问题从这里传导出去
                # （mypy/pyright 等静态检查、或依赖返回类型是 int 的调用方都会被
                # 误导）。因此这里单独要求必须是 int，逼用户写整数秒数。
                return isinstance(v, int) and not isinstance(v, bool) and v >= 0

            if 'health_check_interval' in reconnect_cfg:
                if not _is_positive_number(reconnect_cfg['health_check_interval']):
                    raise ValueError('reconnect.health_check_interval 必须是正数（秒）')
            if 'retry_reset_after_seconds' in reconnect_cfg:
                if not _is_nonnegative_number(reconnect_cfg['retry_reset_after_seconds']):
                    raise ValueError('reconnect.retry_reset_after_seconds 必须是非负数（秒）')
            if 'backoff_schedule' in reconnect_cfg:
                schedule = reconnect_cfg['backoff_schedule']
                if not isinstance(schedule, list) or not schedule:
                    raise ValueError('reconnect.backoff_schedule 必须是非空列表')
                if not all(_is_nonnegative_int(v) for v in schedule):
                    raise ValueError('reconnect.backoff_schedule 的每个元素必须是非负整数（秒）')

    def _check_config(self, config_path: Optional[str] = None) -> int:
        """仅加载并验证配置文件，供 --check-config 子命令使用。

        调用方（main()）会用 `TunnelManager.__new__(TunnelManager)` 跳过
        `__init__` 来构造实例，因此这个方法只能依赖 `self.config_path` 和
        `self.load_config()`（进而是 `self.ssh_options` 等由 load_config 设置的
        属性），不能假设 `__init__` 中的其它初始化（如 `self.lock_path`、
        `self.managed_tunnels`、`self._lock_file`）已经存在。日后若在 `__init__`
        中新增状态，只要不被这里用到就不影响 --check-config；但如果这里要用到
        新状态，必须显式初始化，不能指望 `__init__` 帮忙。

        同样地，这里主动补做了 `_apply_reconnect_tuning`：即便当前 --check-config
        不需要它，也保证 `self.health_check_interval`/`backoff_schedule` 等在这
        条路径上始终反映用户配置而不是类级默认值，避免以后有人在这里加读取这
        些属性的代码时被类级默认值悄悄误导。
        """
        if config_path is not None:
            self.config_path = Path(config_path).resolve()
        try:
            config = self.load_config()
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
            return code

        self._apply_reconnect_tuning(config.get('reconnect') or {})
        print(f'配置文件校验成功: {self.config_path}')
        return 0

    def check_port_health(self, bind_str: str) -> bool:
        """真实连通性检测：尝试连接本地绑定的端口。

        始终返回 bool（永不向上抛异常），调用方可以放心把返回值当作"健康与否"
        使用；但为了不让"配置写错端口格式"和"远端服务真的没起来"这两类完全
        不同的根因都变成日志里同一句"连通性检测失败"，端口解析失败、以及
        connect 时遇到的非常规异常（不是常见的 refused/timeout）会额外记一条
        ERROR 日志，方便区分。
        """
        # 解析 bind_str 如 "0.0.0.0:33130" 或 "127.0.0.1:1180" 或 "1080"。
        # 用 rpartition 只在最后一个冒号处切分，端口始终是最后一段；目前
        # local_bind/remote_bind 只支持 "host:port" 或裸端口（IPv4），不支持裸
        # IPv6 地址（如 "::1"，缺少端口会在这里被当作格式错误直接拒绝）。
        bind_str = str(bind_str)
        if ':' in bind_str:
            host_part, _, port_str = bind_str.rpartition(':')
        else:
            host_part, port_str = '', bind_str
        try:
            port = int(port_str)
        except ValueError:
            logging.error(
                f'local_bind/remote_bind 格式无法解析出端口号: {bind_str!r}，'
                f'请检查配置（探测视为不健康）'
            )
            return False

        # 确定实际探测的目标地址：
        # - 裸端口 / "0.0.0.0"（IPv4 通配地址）：ssh 监听所有网卡（含回环），
        #   用 127.0.0.1 探测即可，这是绝大多数配置（包括本项目 config.yaml
        #   示例）实际使用的场景。
        # - "::"（IPv6 通配地址）：对应用 ::1 探测，避免在纯 IPv6 或双栈被
        #   禁用的环境下，硬编码 IPv4 的 127.0.0.1 探测不到 IPv6-only 的监听。
        # - 其它具体地址（如 127.0.0.1、192.168.x.x）：直接探测配置里写的
        #   那个地址，不再一律强制改探 127.0.0.1——避免在受限网络命名空间
        #   等场景下，"实际能连通但探测硬编码地址连不通"导致的误杀重启。
        if host_part in ('', '0.0.0.0'):
            probe_host = '127.0.0.1'
        elif host_part == '::':
            probe_host = '::1'
        else:
            probe_host = host_part

        try:
            # 超时设置得较短：真正监听的端口通常瞬间响应，未监听的端口会立即
            # 收到 RST（ECONNREFUSED），1 秒的超时只在极少数异常场景下才会真正
            # 等满，缩短它可以降低单个巡检周期被拖慢的上限。
            with socket.create_connection((probe_host, port), timeout=1):
                return True
        except OSError:
            # 最常见、预期内的情形：端口未监听 / 连接被拒绝 / 超时，
            # 上层调用方（_probe_tunnel_health）已经会记录"连通性检测失败"，
            # 这里不用重复记录。
            return False
        except Exception:
            # 真正意外的异常（例如文件描述符耗尽等资源类错误），单独记录完整
            # 堆栈，避免和上面"服务未就绪"这种预期内的情况混在一起，难以区分
            # 根因；与 _probe_after_connect 保持一致的风格（那里也是
            # logging.exception 而不是只记 repr(e)），否则这两处日志一个有
            # 堆栈一个没有，看起来像是不同严重程度，实际只是风格不一致。
            logging.exception(f'探测 {probe_host}:{port} 时出现未预期异常')
            return False

    def _probe_tunnel_health(self, host_key: str, configs: List[dict]) -> bool:
        """对一个主机下所有非 remote 类型隧道的 local_bind 做 TCP 探测。

        一旦发现某个端口探测失败就立即返回 False（不再继续探测该主机下
        剩余的隧道），从而把单次探测对主循环的最坏阻塞时间限制在
        "一次探测超时"，而不是"该主机隧道数 × 超时"。
        """
        for cfg in configs:
            # remote 类型的 local_bind 是本地目标服务地址（转发的终点），
            # 不是隧道自身监听的端口；探测它测的是本地目标服务是否存活，
            # 而不是 SSH 远程转发是否正常，语义不匹配，因此跳过。
            if cfg['type'] == 'remote':
                continue
            if not self.check_port_health(cfg['local_bind']):
                logging.warning(f'主机 [{host_key}] 的端口 {cfg["local_bind"]} 连通性检测失败')
                return False
        return True

    def build_ssh_command(self, host_key: str, configs: List[dict], hostname_index: int = 0,
                           redact: bool = False) -> List[str]:
        """为特定主机的所有隧道构建合并后的 SSH 命令。

        `redact=True` 时，`-o` 选项值和 `-i` 身份文件路径会被替换成 '***'，
        用于生成可安全写进 INFO 级别日志的版本。这里选择在构造命令的同时直接
        替换敏感值，而不是先构造出完整命令、再事后扫描 argv 猜测哪些 token 是
        敏感值（后者曾经是实现方式，但如果 `port`/`IdentityFile`
        这类未经强类型校验的字段恰好取值为 '-i'/'-o' 这样的字符串，
        会让基于"看到 -i/-o 就打码下一个 token"的状态机被这些看起来像
        参数的普通值误触发，导致真正的敏感值反而没被打码、或者打码了错误的
        token）。在构造时就知道每个值的身份（是 -o 的值？是 -i 的值？还是
        端口/转发地址这类本就不敏感的值？），可以彻底避免这类基于位置推断的
        歧义，无论用户在配置里写了什么奇怪的字符串都不受影响。
        """
        host_config = self.hosts_config[host_key]

        # 合并 SSH 选项，主机配置优先级高于全局配置
        ssh_params = self.ssh_options.copy()
        ssh_params.update({k: v for k, v in host_config.items()
                          if k not in ['hostname', 'user', 'port']})

        # 强制禁用 ControlMaster 以确保由脚本统一管理进程生命周期
        ssh_params['ControlMaster'] = 'no'

        # 提取特殊参数
        identity_file = ssh_params.pop('IdentityFile', None)
        ssh_command = ssh_params.pop('ssh_command_path', 'ssh')

        cmd = [ssh_command]

        # 添加 SSH 参数（-o 的值可能包含 ProxyCommand 里嵌的代理凭据等敏感信息）
        for key, value in ssh_params.items():
            if redact:
                rendered = '***'
            elif isinstance(value, bool):
                rendered = 'yes' if value else 'no'
            else:
                rendered = str(value)
            cmd.extend(['-o', f'{key}={rendered}'])

        # 添加端口（不敏感，config.yaml 里本就明文存在，redact 时也原样保留）
        if 'port' in host_config:
            cmd.extend(['-p', str(host_config['port'])])

        # 添加身份文件（路径可能暴露账号/项目信息，redact 时打码）
        if identity_file:
            rendered_identity = '***' if redact else str(Path(identity_file).expanduser())
            cmd.extend(['-i', rendered_identity])

        # 添加该主机下的所有转发参数 (方案 A 合并逻辑)——本就在 config.yaml
        # 里明文存在，不敏感，redact 时也原样保留。
        for tunnel_config in configs:
            t_type = tunnel_config['type']
            l_bind = tunnel_config['local_bind']
            if t_type == 'local':
                r_bind = tunnel_config['remote_bind']
                cmd.extend(['-L', f"{l_bind}:{r_bind}"])
            elif t_type == 'remote':
                r_bind = tunnel_config['remote_bind']
                cmd.extend(['-R', f"{r_bind}:{l_bind}"])
            elif t_type == 'dynamic':
                cmd.extend(['-D', l_bind])

        # 添加目标主机
        hostnames = host_config['hostname']
        current_hostname = hostnames[hostname_index % len(hostnames)]
        cmd.append(f"{host_config['user']}@{current_hostname}")

        # 添加 -N -T 标志（不执行远程命令，不分配伪终端）
        cmd.extend(['-N', '-T'])

        return cmd

    def start_tunnel(self, host_key: str, configs: List[dict], hostname_index: int = 0) -> Optional[subprocess.Popen]:
        """启动合并后的 SSH 进程"""
        try:
            cmd = self.build_ssh_command(host_key, configs, hostname_index)
            redacted_cmd = self.build_ssh_command(host_key, configs, hostname_index, redact=True)
            logging.info(f'启动主机 [{host_key}] 的合并隧道: {" ".join(redacted_cmd)}')
            # 完整命令（含 -i/-o 明文取值）只在 DEBUG 级别输出，默认日志级别为
            # INFO 不会写进 tunnel_manager.log；需要排查 ssh 参数问题时临时调低
            # 根 logger 级别即可看到。
            logging.debug(f'主机 [{host_key}] 完整 ssh 命令: {" ".join(cmd)}')

            # 注意：必须使用 DEVNULL 而不是 PIPE。
            # 如果使用 PIPE 但不及时读取，子进程会在管道缓冲区写满（约 64KB）后阻塞，
            # 此时进程虽然存在但已停止响应，导致后续 health check 误判为僵死。
            # SSH 的诊断信息依赖日志文件 + 端口健康检查定位。
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL
            )

            # 等待一小段时间检查进程是否成功启动；拆成 15 次 0.1s 的短暂等待
            # （共 1.5s）而不是一次性 sleep(1.5)，这样如果 self.running 在等待
            # 期间被信号处理器置 False（收到 SIGINT/SIGTERM），可以在 ~0.1s 内
            # 提前退出等待，不必等满 1.5 秒才让上层的关闭流程有机会继续，缩短
            # 多 host 串行启动阶段对关闭信号的响应延迟。
            for _ in range(15):
                if not self.running or process.poll() is not None:
                    break
                time.sleep(0.1)
            if process.poll() is None:
                return process
            else:
                # 进程已退出，无法再读 stderr（已重定向到 DEVNULL），
                # 仅记录 exit code，详细信息需结合日志与端口探测定位。
                rc = process.returncode
                logging.error(f'主机 [{host_key}] 隧道启动失败，SSH 退出码: {rc}')
                return None
        except Exception:
            # 用 logging.exception 记录完整堆栈而不是只记 str(e)：这里的
            # bare except 本意是兜底"ssh 没启动起来"这类运行期问题，但也可能
            # 意外吞下编程错误（比如字段改名后 build_ssh_command 里 KeyError），
            # 只有堆栈能看出是配置问题还是代码本身的 bug；与 check_port_health/
            # _probe_after_connect 保持一致的记录风格。
            logging.exception(f'启动主机 [{host_key}] 隧道时发生异常')
            return None

    def calculate_backoff_delay(self, retry_count: int) -> int:
        """计算重试延迟时间（秒），基于 self.backoff_schedule（默认
        5/15/30/60/120/180，可在 config.yaml 的 `reconnect.backoff_schedule`
        覆盖）。第 N 次失败对应 schedule[N-1]；超出表长后固定用最后一个值。"""
        if retry_count <= 0:
            return 0
        schedule = self.backoff_schedule
        if not schedule:
            # 正常配置校验（_validate_config）已经拒绝空 backoff_schedule，这里只是
            # 防御性兜底：万一有人绕过校验直接赋值空表，退化为"无退避、立即重试"
            # 而不是抛 IndexError 崩溃。
            return 0
        index = min(retry_count - 1, len(schedule) - 1)
        return schedule[index]

    def _setup_signal_handlers(self) -> None:
        """设置信号处理器。

        处理器本身只置位 running 标记，实际的清理工作（终止子进程、释放锁、
        sys.exit）统一放到 run() 主循环退出后执行一次，避免在信号处理上下文中
        直接做完整清理——如果清理过程中又收到第二个信号，可能在遍历
        managed_tunnels 或释放锁的过程中重入，导致状态损坏或重复释放。
        """
        def signal_handler(signum, frame):
            logging.info(f'收到信号 {signum}，准备优雅退出...')
            self.running = False
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)

    def _terminate_all_tunnels(self) -> None:
        """终止所有仍在运行的 SSH 子进程（不释放锁、不退出进程）。"""
        for host_key, info in self.managed_tunnels.items():
            process = info.get('process')
            if not process:
                continue
            logging.info(f'正在清理主机 [{host_key}] 的隧道进程')
            try:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            except Exception:
                # 清理阶段本身出错不应掩盖原始异常/中断退出的堆栈信息，
                # 记录完整堆栈（logging.exception）后继续清理其它主机——
                # 只记 repr(e) 分不清是"内核级进程状态异常"还是清理代码本身
                # 有 bug，和 _probe_after_connect 的记录风格保持一致。
                logging.exception(f'清理主机 [{host_key}] 的隧道进程时出错')

    def shutdown(self) -> None:
        """优雅关闭：终止所有 SSH 进程、释放运行锁，然后退出进程。

        退出码不再无条件是 0：如果关闭时仍有主机处于非 'running' 状态（例如
        一直在退避重连、从未真正连上），说明这次运行期间服务实际上是"坏"的，
        即使收到的是正常的关闭信号（SIGINT/SIGTERM）。若始终 exit(0)，
        依赖退出码判断健康状况的 supervisor（如只在 exit != 0 时告警/重启的
        systemd `Restart=on-failure` 配置）会对这种"看起来优雅关闭、实际上
        全程故障"的情况完全无感知。这里统计非 running 的主机数，若大于 0
        则改为 exit(1)，把"曾经故障"的事实带出进程边界。
        """
        self.running = False
        self._terminate_all_tunnels()
        unhealthy_hosts = [
            host_key for host_key, info in self.managed_tunnels.items()
            if info.get('status') != 'running'
        ]
        self._release_lock()
        if unhealthy_hosts:
            logging.warning(
                f'所有隧道已清理，但以下主机在关闭时仍处于非健康状态: '
                f'{unhealthy_hosts}，以退出码 1 结束以便 supervisor 感知'
            )
            sys.exit(1)
        logging.info('所有隧道已清理，程序正常退出')
        sys.exit(0)

    def _probe_after_connect(self, host_key: str, configs: List[dict]) -> bool:
        """(re)连接成功后立即做一次健康探测的安全包装。

        `_probe_tunnel_health`/`check_port_health` 正常只会返回 bool，但这里
        仍然兜底捕获任何异常（例如 configs 结构被意外破坏、绕过了
        `_validate_config`），一律当作探测失败处理，保证调用方一定能继续走到
        "该 terminate 就 terminate、该记录进 managed_tunnels 就记录" 的收尾逻辑，
        不会因为一次异常就把刚拉起来的 SSH 子进程漏掉、变成孤儿进程。

        注意：这里记录的是完整堆栈（`logging.exception`），而不是只记
        `repr(e)`。探测代码本身的 bug（而不是"远端服务真的没起来"）在这里
        表现完全一样——都是"探测失败"——如果只留一句 repr(e)，出现这种自身
        代码缺陷时会很难和正常的连接失败区分开；完整堆栈能让排查时一眼看出
        异常是发生在探测逻辑内部（说明代码本身有问题），而不是普通的
        connection refused/timeout。
        """
        try:
            return self._probe_tunnel_health(host_key, configs)
        except Exception:
            logging.exception(f'主机 [{host_key}] 连接后立即探测时发生未预期异常，视为不健康')
            return False

    def _terminate_process_safely(self, host_key: str, process: subprocess.Popen) -> None:
        """终止一个进程，任何异常都只记录不上抛，确保调用方的后续收尾逻辑
        （例如把 host 写入 managed_tunnels）一定能执行到。"""
        try:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
        except Exception:
            # 与 _terminate_all_tunnels/check_port_health/_probe_after_connect
            # 保持一致：记录完整堆栈而不是只记 repr(e)，才能区分"进程本身
            # 处于诡异状态（如 defunct/被抢先 reap）"和"这段清理代码自己有 bug"。
            logging.exception(f'终止主机 [{host_key}] 的隧道进程时出错')

    def run(self) -> None:
        """主运行循环，负责监控进程状态和真实连通性。

        每个主机的重连退避都是非阻塞的：失败的主机只是被记下"下次可重试时间"，
        主循环继续按 1 秒节奏轮询所有主机，不会因为某个主机在退避等待
        （最长可达 180 秒）而停止对其它健康/故障主机的监控与重启。

        整个方法体（初始启动 + 巡检循环）都包在一个 try/except 里：一旦出现
        未预期异常，先清理已启动的子进程、释放运行锁，再重新抛出，避免留下
        孤儿 SSH 进程或过期的运行锁。
        """
        try:
            # 初次启动所有主机的合并隧道。注意：这是串行的，每个 host 的
            # start_tunnel 内部有 ~1.5s 的存活确认阻塞，host 数较多时启动阶段
            # 会有 O(1.5s * N) 的阻塞窗口；这里在每个 host 启动完后检查一次
            # running 标记，如果启动阶段收到了关闭信号就立即停止启动更多 host
            # 并转入清理，不必等剩余 host 都跑完 1.5s 探活。真正把启动阶段变成
            # 并发（每个 host 一个线程）是更彻底的解法，但改动更大，此处从简。
            for host_key, configs in self.grouped_configs.items():
                if not self.running:
                    break
                process = self.start_tunnel(host_key, configs)
                # 如果启动过程中已经收到了关闭信号，就不必再花时间做立即探测
                # （最多再拖 1 秒），直接把进程原样记进 managed_tunnels，
                # 交给 run() 末尾 / 异常路径的清理逻辑去终止它。
                if process is not None and self.running and not self._probe_after_connect(host_key, configs):
                    # start_tunnel 只确认了进程存活 1.5 秒，这里立即做一次真实连通性
                    # 探测，避免"进程活着但端口根本没通"的情况要等到 30 秒后的下一次
                    # 巡检才被发现（见下方 reconnect 分支的同款处理）。
                    logging.warning(f'主机 [{host_key}] 启动后立即探测发现隧道不通，视为启动失败')
                    self._terminate_process_safely(host_key, process)
                    process = None
                # 注意：now 必须在每个 host 处理完（start_tunnel 的 ~1.5s 存活确认 +
                # 可能的立即探测）之后才取值，不能在整个启动循环开始前只取一次——
                # 否则 host 数较多、串行启动耗时较长时，后面的 host 会得到一个
                # 明显早于其真实启动时刻的 connected_since/last_health_check，
                # 导致 retry_reset_after_seconds 的清零窗口被错误地提前触发。
                now = time.time()
                self.managed_tunnels[host_key] = {
                    'process': process,
                    'configs': configs,
                    'status': 'running' if process else 'reconnecting',
                    'retry_count': 0,
                    'current_hostname_index': 0,
                    'last_health_check': now,
                    # 进程持续存活的起始时间，用于判断是否该清零退避计数
                    'connected_since': now if process else None,
                    # 下次允许尝试重连的时间戳；启动失败时立即允许重试
                    'next_retry_at': now,
                }

            while self.running:
                self._monitor_tick()
                time.sleep(1)
        except Exception:
            # 出现未预期异常：记录堆栈、清理已启动的子进程并释放锁，
            # 避免留下孤儿 SSH 进程或过期的运行锁，然后重新抛出以非零码退出。
            logging.exception('运行过程中发生未预期异常，正在清理后退出')
            self._terminate_all_tunnels()
            self._release_lock()
            raise

        # 主循环因收到关闭信号退出，统一在此处做一次清理并结束进程
        self.shutdown()

    def _monitor_tick(self) -> None:
        """单次巡检：遍历所有受管主机，检查存活状态、健康状态并按需非阻塞重连。"""
        for host_key, info in self.managed_tunnels.items():
            if not self.running:
                break

            process = info['process']
            # 1. 检查进程是否还在
            is_alive = process is not None and process.poll() is None

            # 2. 如果进程在，则每 health_check_interval 秒进行一次 TCP 健康检测 (连通性检测)
            health_ok = True
            now = time.time()
            if is_alive:
                if now - info['last_health_check'] > self.health_check_interval:
                    health_ok = self._probe_after_connect(host_key, info['configs'])
                    # 用探测结束后重新读取的时间，而不是探测开始前的 now：
                    # TCP 探测本身可能耗时到接近 1 秒（超时触发），如果拿探测
                    # 前的 now 记为 last_health_check，实际测量的是"探测开始到
                    # 探测开始"的间隔而不是"探测结束到下次探测开始"，当
                    # health_check_interval 配得比较接近探测超时时（例如 1-2
                    # 秒），会出现下一轮巡检几乎立即又满足触发条件，导致探测
                    # 背靠背连续执行，形同 health_check_interval 配置被架空。
                    info['last_health_check'] = time.time()

                # 持续健康超过阈值后才清零退避计数，避免刚重连成功就重置，
                # 导致不稳定的连接反复以 0 延迟重试、对远端造成压力。
                if (health_ok and info['retry_count'] > 0
                        and info['connected_since'] is not None
                        and now - info['connected_since'] > self.retry_reset_after_seconds):
                    info['retry_count'] = 0

            # 3. 进程断开或健康检测失败，触发重连（非阻塞）
            if not is_alive or not health_ok:
                if info['status'] != 'reconnecting':
                    # 首次发现故障：记录一次日志，并按当前 retry_count 计算退避窗口
                    if not is_alive:
                        logging.warning(f'主机 [{host_key}] 的 SSH 进程已异常退出')
                    else:
                        logging.warning(f'主机 [{host_key}] 隧道僵死，正在强制重启')
                        self._terminate_process_safely(host_key, process)
                    info['process'] = None
                    info['connected_since'] = None
                    info['status'] = 'reconnecting'
                    delay = self.calculate_backoff_delay(info['retry_count'])
                    # 用重新读取的时间戳而不是本次循环开头的 now：如果上面走了
                    # health_ok 探测分支（占用最多约 1 个探测超时）或强杀僵死进程
                    # 的 terminate/wait(3s)，now 到这里已经不够新鲜，直接用它会让
                    # 退避窗口被略微提前结束。
                    info['next_retry_at'] = time.time() + delay
                    if delay > 0:
                        logging.info(f'等待 {delay} 秒后为主机 [{host_key}] 尝试重连（不阻塞其它主机）...')
                    continue

                if now < info['next_retry_at']:
                    # 还没到退避窗口结束时间，跳过本轮，继续检查其它主机
                    continue

                # 轮换主机 IP (故障转移) 并尝试重连
                info['current_hostname_index'] += 1
                new_process = self.start_tunnel(host_key, info['configs'], info['current_hostname_index'])

                if new_process is not None and not self._probe_after_connect(host_key, info['configs']):
                    # 进程活着但端口探测不通：视为本次重连失败，不要等下一次 30
                    # 秒的巡检才发现，直接按失败路径退避重试。
                    logging.warning(f'主机 [{host_key}] 重连后立即探测发现隧道不通，视为本次重连失败')
                    self._terminate_process_safely(host_key, new_process)
                    new_process = None

                if new_process is not None:
                    # 用同一个时间戳赋给 connected_since 和 last_health_check，
                    # 保证两者共享同一个"重连成功那一刻"的时间基准，不受
                    # health_check_interval 被配置得很短时的影响。
                    reconnected_at = time.time()
                    info['process'] = new_process
                    info['status'] = 'running'
                    info['connected_since'] = reconnected_at
                    info['last_health_check'] = reconnected_at
                    logging.info(f'主机 [{host_key}] 隧道重连成功')
                    # 注意：retry_count 不在此处立即清零，需持续健康
                    # retry_reset_after_seconds 后才会在上面的健康检查逻辑中清零。
                else:
                    info['retry_count'] += 1
                    delay = self.calculate_backoff_delay(info['retry_count'])
                    info['next_retry_at'] = time.time() + delay
                    logging.error(
                        f'主机 [{host_key}] 第 {info["retry_count"]} 次重连尝试失败，'
                        f'{delay} 秒后重试'
                    )
            elif info['status'] != 'running':
                info['status'] = 'running'


def main():
    parser = argparse.ArgumentParser(
        description='根据配置文件自动管理 SSH 隧道。'
    )
    parser.add_argument(
        'config_path',
        nargs='?',
        help='配置文件路径；默认使用脚本目录下的 config.yaml。'
    )
    parser.add_argument(
        '--check-config',
        nargs='?',
        const='',
        metavar='CONFIG',
        help='仅检查配置文件是否合法，不启动隧道、不获取运行锁。可选指定配置文件路径。'
    )
    args = parser.parse_args()

    try:
        if args.check_config is not None:
            config_path = args.check_config or args.config_path
            manager = TunnelManager.__new__(TunnelManager)
            if config_path:
                manager.config_path = Path(config_path).resolve()
            else:
                script_dir = Path(__file__).resolve().parent
                manager.config_path = script_dir / 'config.yaml'
            sys.exit(manager._check_config(manager.config_path))

        manager = TunnelManager(args.config_path) if args.config_path else TunnelManager()
        manager.run()
    except SystemExit:
        # _acquire_lock / load_config / _check_config 等已经主动调用过
        # sys.exit() 并打印过友好提示，直接放行，不要在这里重新包装成
        # "未预期错误"。--check-config 路径现在也在同一个 try 块内，
        # 是为了让它同样受益于下面这条兜底：万一 _check_config 内部
        # （例如未来在 _apply_reconnect_tuning 里新增的校验逻辑）抛出了
        # 非 SystemExit 的异常，也不会逃逸成裸 Python traceback。
        raise
    except Exception:
        # 兜底：__init__ 中 load_config/_acquire_lock 之后的任何一步（例如
        # _group_tunnels_by_host、_setup_signal_handlers 在受限环境下抛出的
        # ValueError）、run() 本身、或 --check-config 路径里任何未被
        # SystemExit 包装的未预期异常，都不应该以一长串裸 Python traceback
        # 甩给用户。只用 logging.exception 记录：它默认自带一个写向 stderr
        # 的 StreamHandler（见 setup_logging），所以控制台和日志文件都能看到
        # 完整堆栈，不需要再额外 print 一行——如果两者都写，反而会让只看
        # stderr 的运维看到两条重复但格式不同的记录，容易误以为是两个问题。
        # 唯一的例外是 --check-config 路径：那条路径故意不跑
        # setup_logging（见 _check_config 的 docstring），此时 Python
        # logging 模块的 "handler of last resort" 兜底仍会把 ERROR 级别
        # 输出到 stderr，只是没有自定义的时间戳格式，依然可见。
        logging.exception('tunnel-manager 启动或运行时捕获到未预期异常')
        sys.exit(1)

if __name__ == '__main__':
    main()
