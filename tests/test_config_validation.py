"""测试 --check-config 的严格校验逻辑。

校验项：
- ssh_options 必须是非空 dict
- tunnels_config 必须是 list
- 每个 tunnel 必含 host/type/local_bind
- type 必须是 local/remote/dynamic
- local/remote 必含 remote_bind
- host 引用必须存在于 hosts_config
- local/dynamic 隧道的 local_bind 全局不可重复（本地监听独占）
- remote 隧道的 local_bind 允许不同主机间共享（本地目标服务可复用）
- remote 隧道的 remote_bind 在同一 host 内不可重复（远端监听独占）
- hosts_config 每条必须有非空 hostname/user
"""

import importlib.util
import os
import subprocess  # noqa: F401  # 保留真实类引用
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path


# 加载含 '-' 的模块名
ROOT = Path(__file__).resolve().parent.parent
SRC_FILE = ROOT / "tunnel-manager.py"
_spec = importlib.util.spec_from_file_location("tunnel_manager", SRC_FILE)
assert _spec and _spec.loader, "无法加载 tunnel-manager.py"
tunnel_manager = importlib.util.module_from_spec(_spec)
sys.modules["tunnel_manager"] = tunnel_manager
_spec.loader.exec_module(tunnel_manager)

TunnelManager = tunnel_manager.TunnelManager


def _make_config(**overrides):
    """构造一个合法配置 dict，可通过 overrides 制造非法场景。"""
    config = {
        "ssh_options": {"ssh_command_path": "/usr/bin/ssh"},
        "hosts_config": {
            "test-host": {
                "hostname": ["127.0.0.1"],
                "user": "nobody",
                "port": 22,
            }
        },
        "tunnels_config": [
            {
                "host": "test-host",
                "type": "local",
                "local_bind": "127.0.0.1:19999",
                "remote_bind": "127.0.0.1:80",
            }
        ],
        "logging": {"log_file_path": "tunnel_manager_test.log", "backup_count": 1},
    }
    config.update(overrides)
    return config


def _write_yaml(path: Path, config: dict) -> None:
    import yaml

    path.write_text(yaml.safe_dump(config), encoding="utf-8")


def _run_check(path: Path) -> int:
    """调用 _check_config 并返回退出码；吸收 SystemExit。"""
    manager = TunnelManager.__new__(TunnelManager)
    manager.config_path = path
    buf = StringIO()
    try:
        with redirect_stdout(buf):
            return manager._check_config()
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 1


class CheckConfigValidationTests(unittest.TestCase):
    """验证 --check-config 对各种非法配置的拒绝行为。"""

    def setUp(self) -> None:
        import tempfile

        fd, self.cfg_path = tempfile.mkstemp(suffix=".yaml")
        os.close(fd)

    def tearDown(self) -> None:
        Path(self.cfg_path).unlink(missing_ok=True)

    # --- ssh_options 校验 ---

    def test_empty_ssh_options_rejected(self):
        """ssh_options: {} 应被拒绝（key 存在但值为空）。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(ssh_options={}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "空 ssh_options 必须返回 1")

    def test_ssh_options_missing_ssh_command_path_rejected(self):
        """ssh_options 缺少 ssh_command_path 时应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(ssh_options={"ServerAliveInterval": 20}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "缺少 ssh_command_path 应返回 1")

    # --- tunnels_config 校验 ---

    def test_tunnels_config_not_list_rejected(self):
        """tunnels_config 不是 list 应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(tunnels_config={"oops": "wrong type"}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "tunnels_config 不是 list 应返回 1")

    # --- 单条 tunnel 字段校验 ---

    def test_tunnel_missing_host_rejected(self):
        """tunnel 缺少 host 字段应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                tunnels_config=[
                    {
                        "type": "local",
                        "local_bind": "127.0.0.1:19999",
                        "remote_bind": "127.0.0.1:80",
                    }
                ]
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "缺少 host 应返回 1")

    def test_tunnel_missing_local_bind_rejected(self):
        """tunnel 缺少 local_bind 应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                tunnels_config=[
                    {
                        "host": "test-host",
                        "type": "local",
                        "remote_bind": "127.0.0.1:80",
                    }
                ]
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "缺少 local_bind 应返回 1")

    def test_tunnel_invalid_type_rejected(self):
        """type 取值非法应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                tunnels_config=[
                    {
                        "host": "test-host",
                        "type": "totally-bogus",
                        "local_bind": "127.0.0.1:19999",
                        "remote_bind": "127.0.0.1:80",
                    }
                ]
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "非法 type 应返回 1")

    def test_local_tunnel_missing_remote_bind_rejected(self):
        """type=local 缺少 remote_bind 应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                tunnels_config=[
                    {
                        "host": "test-host",
                        "type": "local",
                        "local_bind": "127.0.0.1:19999",
                    }
                ]
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "local 缺 remote_bind 应返回 1")

    # --- 引用一致性校验 ---

    def test_tunnel_referencing_unknown_host_rejected(self):
        """tunnel 引用未在 hosts_config 中定义的主机应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                tunnels_config=[
                    {
                        "host": "ghost-host",
                        "type": "local",
                        "local_bind": "127.0.0.1:19999",
                        "remote_bind": "127.0.0.1:80",
                    }
                ]
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "引用未定义主机应返回 1")

    # --- 端口冲突：按 type 区分语义 ---

    def test_duplicate_local_bind_on_local_type_rejected(self):
        """两个 local 隧道用相同 local_bind 应被拒绝（本地监听冲突）。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                tunnels_config=[
                    {
                        "host": "test-host",
                        "type": "local",
                        "local_bind": "127.0.0.1:19999",
                        "remote_bind": "127.0.0.1:80",
                    },
                    {
                        "host": "test-host",
                        "type": "local",
                        "local_bind": "127.0.0.1:19999",  # 重复监听
                        "remote_bind": "127.0.0.1:81",
                    },
                ]
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "local 重复 local_bind 应返回 1")

    def test_remote_tunnels_can_share_local_bind_across_hosts(self):
        """不同 host 的 remote 隧道可以用相同 local_bind（本地目标服务复用）。"""
        # 配置第二个 host
        cfg = _make_config()
        cfg["hosts_config"]["another-host"] = {
            "hostname": ["10.0.0.2"],
            "user": "nobody",
        }
        cfg["tunnels_config"] = [
            {
                "host": "test-host",
                "type": "remote",
                "local_bind": "127.0.0.1:8080",  # 本地目标：本地服务
                "remote_bind": "127.0.0.1:3127",  # 远端监听
            },
            {
                "host": "another-host",
                "type": "remote",
                "local_bind": "127.0.0.1:8080",  # 复用同一本地服务
                "remote_bind": "127.0.0.1:3127",  # 不同远端主机各自监听 OK
            },
        ]
        _write_yaml(Path(self.cfg_path), cfg)
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "不同 host 共享 local_bind 应允许")

    def test_duplicate_remote_bind_on_same_host_rejected(self):
        """同一 host 内两个 remote 隧道用相同 remote_bind 应被拒绝（远端监听冲突）。"""
        cfg = _make_config()
        cfg["tunnels_config"] = [
            {
                "host": "test-host",
                "type": "remote",
                "local_bind": "127.0.0.1:8080",
                "remote_bind": "127.0.0.1:3127",
            },
            {
                "host": "test-host",
                "type": "remote",
                "local_bind": "127.0.0.1:8081",
                "remote_bind": "127.0.0.1:3127",  # 同 host 重复远端监听
            },
        ]
        _write_yaml(Path(self.cfg_path), cfg)
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "同 host 重复 remote_bind 应返回 1")

    def test_remote_bind_allowed_to_dup_across_hosts(self):
        """不同 host 的 remote 隧道可以各自监听同一远端端口（各自 SSH 服务独立）。"""
        cfg = _make_config()
        cfg["hosts_config"]["another-host"] = {
            "hostname": ["10.0.0.2"],
            "user": "nobody",
        }
        cfg["tunnels_config"] = [
            {
                "host": "test-host",
                "type": "remote",
                "local_bind": "127.0.0.1:8080",
                "remote_bind": "127.0.0.1:3127",
            },
            {
                "host": "another-host",
                "type": "remote",
                "local_bind": "127.0.0.1:8080",
                "remote_bind": "127.0.0.1:3127",  # 不同 host OK
            },
        ]
        _write_yaml(Path(self.cfg_path), cfg)
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "不同 host 重复 remote_bind 应允许")

    def test_duplicate_dynamic_local_bind_rejected(self):
        """两个 dynamic 隧道用相同 local_bind 应被拒绝。"""
        cfg = _make_config()
        cfg["hosts_config"]["another-host"] = {
            "hostname": ["10.0.0.2"],
            "user": "nobody",
        }
        cfg["tunnels_config"] = [
            {
                "host": "test-host",
                "type": "dynamic",
                "local_bind": "127.0.0.1:1080",
            },
            {
                "host": "another-host",
                "type": "dynamic",
                "local_bind": "127.0.0.1:1080",  # 监听冲突
            },
        ]
        _write_yaml(Path(self.cfg_path), cfg)
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "dynamic 重复 local_bind 应返回 1")

    # --- hosts_config 完整性 ---

    def test_host_missing_user_rejected(self):
        """host 缺少 user 应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                hosts_config={
                    "test-host": {
                        "hostname": ["127.0.0.1"],
                        # 缺 user
                    }
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "host 缺 user 应返回 1")

    def test_host_empty_hostname_rejected(self):
        """host 的 hostname 是空 list 应被拒绝。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                hosts_config={
                    "test-host": {
                        "hostname": [],
                        "user": "nobody",
                    }
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "hostname 为空应返回 1")

    # --- host 级 ssh 选项覆盖必须是非空标量 ---

    def test_host_option_non_scalar_rejected(self):
        """host 上除 hostname/user/port 外的字段会被合并为 `-o key=value`，
        非标量（如 list/dict）应被拒绝，防止生成非法 ssh 命令或掩盖拼写错误。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                hosts_config={
                    "test-host": {
                        "hostname": ["127.0.0.1"],
                        "user": "nobody",
                        "ProxyCommand": ["not", "a", "string"],
                    }
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "非标量的 host 级 ssh 选项应返回 1")

    def test_host_option_empty_string_rejected(self):
        """host 级 ssh 选项值为空字符串应被拒绝（几乎不可能是合法 ssh 取值）。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                hosts_config={
                    "test-host": {
                        "hostname": ["127.0.0.1"],
                        "user": "nobody",
                        "ServerAliveCountMax": "",
                    }
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "空字符串的 host 级 ssh 选项应返回 1")

    def test_host_option_scalar_accepted(self):
        """标量的 host 级 ssh 选项覆盖（如 ProxyCommand 字符串）应被接受，
        包括 falsy 但合法的数值如 0（例如 ServerAliveInterval=0 是合法 ssh 取值）。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                hosts_config={
                    "test-host": {
                        "hostname": ["127.0.0.1"],
                        "user": "nobody",
                        "ProxyCommand": "connect-proxy -H proxy:8080 %h %p",
                        "ServerAliveInterval": 0,
                    }
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "标量（含 falsy 数值）的 host 级 ssh 选项应通过校验")

    # --- ssh_options 全局字段也必须是非空标量 ---

    def test_ssh_options_option_empty_string_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                ssh_options={
                    "ssh_command_path": "/usr/bin/ssh",
                    "ServerAliveCountMax": "",
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "ssh_options 中空字符串选项值应返回 1")

    def test_ssh_options_option_non_scalar_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                ssh_options={
                    "ssh_command_path": "/usr/bin/ssh",
                    "ServerAliveInterval": {"nested": "dict"},
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "ssh_options 中非标量选项值应返回 1")

    # --- 合法配置仍通过（防回归） ---

    def test_valid_config_still_passes(self):
        """合法配置应继续返回 0，防止校验过度严格。"""
        _write_yaml(Path(self.cfg_path), _make_config())
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "合法配置应返回 0")

    # --- 可选的 reconnect 段落 ---

    def test_reconnect_section_absent_still_passes(self):
        """不写 reconnect 段落应继续通过（完全可选，向后兼容）。"""
        _write_yaml(Path(self.cfg_path), _make_config())
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0)

    def test_reconnect_valid_overrides_accepted(self):
        """合法的 reconnect 覆盖值应被接受。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                reconnect={
                    "health_check_interval": 15,
                    "retry_reset_after_seconds": 120,
                    "backoff_schedule": [2, 4, 8],
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "合法的 reconnect 覆盖值应通过校验")

    def test_reconnect_null_is_treated_as_absent(self):
        """reconnect: null（YAML 里写 ~ 或空）应等同于没写，不报错。"""
        _write_yaml(Path(self.cfg_path), _make_config(reconnect=None))
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "reconnect: null 应视为未配置")

    def test_reconnect_not_dict_rejected(self):
        _write_yaml(Path(self.cfg_path), _make_config(reconnect=[1, 2, 3]))
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "reconnect 不是字典应返回 1")

    def test_reconnect_health_check_interval_must_be_positive(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"health_check_interval": 0}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "health_check_interval=0 应被拒绝")

    def test_reconnect_health_check_interval_bool_rejected(self):
        """bool 是 int 子类，isinstance(True, int) 为 True；必须显式排除 bool，
        否则 `health_check_interval: true` 会被当成 1 静默通过。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"health_check_interval": True}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "health_check_interval 为 bool 应被拒绝")

    def test_reconnect_retry_reset_after_seconds_negative_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"retry_reset_after_seconds": -1}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "retry_reset_after_seconds 为负数应被拒绝")

    def test_reconnect_backoff_schedule_empty_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"backoff_schedule": []}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "backoff_schedule 为空列表应被拒绝")

    def test_reconnect_backoff_schedule_non_numeric_item_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"backoff_schedule": [5, "oops", 30]}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "backoff_schedule 含非数字元素应被拒绝")

    def test_reconnect_backoff_schedule_bool_item_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"backoff_schedule": [5, True, 30]}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "backoff_schedule 含 bool 元素应被拒绝")

    def test_reconnect_backoff_schedule_float_item_rejected(self):
        """backoff_schedule 的元素最终会原样赋给 calculate_backoff_delay 的
        返回值，其类型注解是 int；混入 float 会让"注解是 int，实际可能是
        float"的签名与行为不一致，因此在配置校验阶段就拒绝 float。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"backoff_schedule": [5.0, 15, 30]}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "backoff_schedule 含 float 元素应被拒绝")

    def test_reconnect_health_check_interval_float_accepted(self):
        """health_check_interval/retry_reset_after_seconds 只在 Python 侧做
        数值比较，不会被渲染进 ssh 命令行，允许 float（与 backoff_schedule
        不同，那个必须是 int）。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(reconnect={"health_check_interval": 12.5}),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "health_check_interval 为 float 应被接受")

    # --- host/ssh_options 级 ssh 选项拒绝 float（会渲染成非法的 -o Key=0.0） ---

    def test_host_option_float_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                hosts_config={
                    "test-host": {
                        "hostname": ["127.0.0.1"],
                        "user": "nobody",
                        "ServerAliveCountMax": 3.0,
                    }
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "host 级 ssh 选项值为 float 应被拒绝")

    def test_ssh_options_option_float_rejected(self):
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                ssh_options={
                    "ssh_command_path": "/usr/bin/ssh",
                    "ServerAliveInterval": 20.0,
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 1, "ssh_options 中 float 选项值应返回 1")

    def test_host_option_int_still_accepted(self):
        """int（包括 0）仍然合法，不应被上面拒绝 float 的改动误伤。"""
        _write_yaml(
            Path(self.cfg_path),
            _make_config(
                hosts_config={
                    "test-host": {
                        "hostname": ["127.0.0.1"],
                        "user": "nobody",
                        "ServerAliveInterval": 0,
                    }
                }
            ),
        )
        code = _run_check(Path(self.cfg_path))
        self.assertEqual(code, 0, "int（含 0）的 host 级 ssh 选项应通过校验")


if __name__ == "__main__":
    unittest.main()