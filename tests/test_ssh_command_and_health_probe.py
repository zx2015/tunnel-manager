"""测试 build_ssh_command 的 redact 模式和 check_port_health 的探测目标选择。

背景（第 3 轮代码 review）：
1. 旧实现用一个独立的 `_redact_ssh_command_for_log` 函数事后扫描已构造好的
   argv 列表，靠"看到 -i/-o 就把下一个 token 打码"的状态机来推断哪些值敏感。
   如果 `port`/`IdentityFile` 这类未经强类型校验的字段恰好取值为 '-i'/'-o'
   这样的字符串，会让状态机被误触发，导致真正的敏感值（如私钥路径）反而没被
   打码。现在改为 `build_ssh_command(..., redact=True)`，在构造命令的同时
   直接替换敏感值，不再依赖事后按位置推断。
2. `check_port_health` 曾经无论 local_bind/remote_bind 写的是什么地址，一律
   硬编码探测 127.0.0.1，在部分网络受限环境下可能与真实绑定地址不一致，
   造成"客户端连得通，健康检查却一直失败"的误判。现在会优先探测配置里
   写的具体地址，只有通配地址（0.0.0.0 / ::）才退化为对应协议族的回环地址。
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent.parent
SRC_FILE = ROOT / "tunnel-manager.py"
_spec = importlib.util.spec_from_file_location("tunnel_manager", SRC_FILE)
assert _spec and _spec.loader, "无法加载 tunnel-manager.py"
tunnel_manager = importlib.util.module_from_spec(_spec)
sys.modules["tunnel_manager"] = tunnel_manager
_spec.loader.exec_module(tunnel_manager)

TunnelManager = tunnel_manager.TunnelManager


def _make_manager(hosts_config, ssh_options=None):
    manager = TunnelManager.__new__(TunnelManager)
    manager.ssh_options = ssh_options or {"ssh_command_path": "/usr/bin/ssh"}
    manager.hosts_config = hosts_config
    return manager


_DEFAULT_CONFIGS = [
    {
        "host": "h",
        "type": "local",
        "local_bind": "127.0.0.1:19999",
        "remote_bind": "127.0.0.1:80",
    }
]


class RedactSshCommandTests(unittest.TestCase):
    """build_ssh_command(redact=True) 不应泄露 -o 选项值或 -i 身份文件路径，
    即便 port/IdentityFile 里塞进了看起来像 flag 的字符串。"""

    def test_normal_case_redacts_option_and_identity_values(self):
        manager = _make_manager(
            {
                "h": {
                    "hostname": ["1.2.3.4"],
                    "user": "root",
                    "IdentityFile": "/root/.ssh/keys/home.key",
                }
            },
            ssh_options={
                "ssh_command_path": "/usr/bin/ssh",
                "SecretOption": "super-secret-value",
            },
        )
        redacted = manager.build_ssh_command("h", _DEFAULT_CONFIGS, redact=True)
        joined = " ".join(redacted)
        self.assertNotIn("super-secret-value", joined)
        self.assertNotIn("/root/.ssh/keys/home.key", joined)
        # 非敏感信息（转发地址、host、port）应原样保留，日志仍然可用于排查。
        self.assertIn("127.0.0.1:19999:127.0.0.1:80", joined)
        self.assertIn("root@1.2.3.4", joined)

    def test_adversarial_port_value_does_not_leak_identity_file(self):
        """port 字段（未做强类型校验）恰好等于 '-o' 这种能让旧的按位置扫描
        状态机误触发的字符串时，新实现不应受影响。"""
        manager = _make_manager(
            {
                "h": {
                    "hostname": ["1.2.3.4"],
                    "user": "root",
                    "port": "-o",
                    "IdentityFile": "/root/.ssh/keys/home.key",
                }
            },
            ssh_options={
                "ssh_command_path": "/usr/bin/ssh",
                "SecretOption": "super-secret-value",
            },
        )
        redacted = manager.build_ssh_command("h", _DEFAULT_CONFIGS, redact=True)
        joined = " ".join(redacted)
        self.assertNotIn("super-secret-value", joined)
        self.assertNotIn("/root/.ssh/keys/home.key", joined)

    def test_adversarial_identity_file_value_does_not_leak_option(self):
        """IdentityFile 的值恰好等于 '-o' 时，同样不应影响其它选项的打码。"""
        manager = _make_manager(
            {
                "h": {
                    "hostname": ["1.2.3.4"],
                    "user": "root",
                    "IdentityFile": "-o",
                }
            },
            ssh_options={
                "ssh_command_path": "/usr/bin/ssh",
                "SecretOption": "super-secret-value",
            },
        )
        redacted = manager.build_ssh_command("h", _DEFAULT_CONFIGS, redact=True)
        joined = " ".join(redacted)
        self.assertNotIn("super-secret-value", joined)

    def test_non_redacted_command_still_has_real_values(self):
        """redact=False（默认）时命令必须保持完整可用，不能被误打码。"""
        manager = _make_manager(
            {
                "h": {
                    "hostname": ["1.2.3.4"],
                    "user": "root",
                    "IdentityFile": "/root/.ssh/keys/home.key",
                }
            },
            ssh_options={
                "ssh_command_path": "/usr/bin/ssh",
                "SecretOption": "super-secret-value",
            },
        )
        cmd = manager.build_ssh_command("h", _DEFAULT_CONFIGS)
        joined = " ".join(cmd)
        self.assertIn("super-secret-value", joined)
        self.assertIn("/root/.ssh/keys/home.key", joined)


class CheckPortHealthProbeTargetTests(unittest.TestCase):
    """check_port_health 应优先探测配置里写的具体地址，只有通配地址才回退。"""

    def _probe(self, manager, bind_str):
        calls = []

        class _FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_create_connection(addr, timeout):
            calls.append(addr)
            return _FakeConn()

        with patch("tunnel_manager.socket.create_connection", side_effect=fake_create_connection):
            manager.check_port_health(bind_str)
        return calls[0] if calls else None

    def setUp(self):
        self.manager = TunnelManager.__new__(TunnelManager)

    def test_specific_address_is_probed_directly(self):
        """不是通配地址时，直接探测配置里写的地址，不再强制改成 127.0.0.1。"""
        addr = self._probe(self.manager, "192.168.1.5:9090")
        self.assertEqual(addr, ("192.168.1.5", 9090))

    def test_ipv4_wildcard_falls_back_to_loopback(self):
        addr = self._probe(self.manager, "0.0.0.0:8080")
        self.assertEqual(addr, ("127.0.0.1", 8080))

    def test_bare_port_falls_back_to_loopback(self):
        addr = self._probe(self.manager, "1080")
        self.assertEqual(addr, ("127.0.0.1", 1080))

    def test_ipv6_wildcard_falls_back_to_ipv6_loopback(self):
        """本项目的 bind_str 约定用 rpartition(':') 从最后一个冒号切分端口，
        不支持给 IPv6 地址加中括号；因此 IPv6 通配地址要写成 ":::8080"
        （"::" 后面再跟一个分隔冒号和端口）才能被正确识别为 host_part="::"。
        这是当前解析方案的已知限制，此处仅验证在这种写法下能正确回退到
        ::1 而不是错误地探测 IPv4 的 127.0.0.1。"""
        addr = self._probe(self.manager, ":::8080")
        self.assertEqual(addr, ("::1", 8080))

    def test_loopback_address_is_probed_as_is(self):
        addr = self._probe(self.manager, "127.0.0.1:19999")
        self.assertEqual(addr, ("127.0.0.1", 19999))

    def test_unexpected_exception_logs_actual_probe_host_not_hardcoded(self):
        """探测时若遇到非常规异常，日志里报告的地址必须是实际探测的
        probe_host，而不是硬编码的 127.0.0.1——否则运维照着日志去查
        127.0.0.1 会根本查不到，误导排障方向。"""
        # check_port_health 把普通 OSError 当作预期内的连接失败静默返回
        # False，只有非 OSError 的异常才会走到打日志的分支，因此这里故意
        # 抛一个 RuntimeError 来模拟"非常规异常"。
        def boom_unexpected(addr, timeout):
            raise RuntimeError("simulated unexpected failure")

        with patch("tunnel_manager.socket.create_connection", side_effect=boom_unexpected), \
             patch("tunnel_manager.logging.error") as mock_log_error:
            result = self.manager.check_port_health("192.168.1.5:9090")

        self.assertFalse(result)
        mock_log_error.assert_called_once()
        (logged_msg,), _ = mock_log_error.call_args
        self.assertIn("192.168.1.5:9090", logged_msg)
        self.assertNotIn("127.0.0.1", logged_msg)


class ProbeAfterConnectLoggingTests(unittest.TestCase):
    """_probe_after_connect 捕获异常时应记录完整堆栈，而不是只记 repr(e)，
    这样"探测代码本身的 bug"和"普通的连接失败"在日志里才能被区分开。"""

    def test_logs_full_traceback_via_logging_exception(self):
        manager = TunnelManager.__new__(TunnelManager)
        with patch.object(manager, "_probe_tunnel_health", side_effect=RuntimeError("boom")), \
             patch("tunnel_manager.logging.exception") as mock_log_exception, \
             patch("tunnel_manager.logging.error") as mock_log_error:
            result = manager._probe_after_connect("host-x", [])

        self.assertFalse(result)
        # 必须调用 logging.exception（会自动带上完整堆栈），而不是只调用
        # logging.error 记一句 repr(e)。
        mock_log_exception.assert_called_once()
        mock_log_error.assert_not_called()


if __name__ == "__main__":
    unittest.main()
