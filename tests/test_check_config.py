"""测试 --check-config 子命令。

行为契约：
- 仅加载并验证配置，不启动 SSH，不进入 run 循环
- 不获取 /var/run 锁（普通用户也能跑）
- 不调用 setup_logging（避免污染 root logger）
- 配置文件合法 → exit 0；非法 → exit 1
- 支持可选的 config_path 参数
"""

import importlib.util
import os
import subprocess  # noqa: F401  # 保留真实类引用
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


# 加载含 '-' 的模块名
ROOT = Path(__file__).resolve().parent.parent
SRC_FILE = ROOT / "tunnel-manager.py"
_spec = importlib.util.spec_from_file_location("tunnel_manager", SRC_FILE)
assert _spec and _spec.loader, "无法加载 tunnel-manager.py"
tunnel_manager = importlib.util.module_from_spec(_spec)
sys.modules["tunnel_manager"] = tunnel_manager
_spec.loader.exec_module(tunnel_manager)

TunnelManager = tunnel_manager.TunnelManager


def _write_config(path: Path, **overrides) -> Path:
    """写入一个合法配置，可选择性覆盖字段以制造错误场景。"""
    import yaml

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
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


class CheckConfigSubcommandTests(unittest.TestCase):
    """验证 --check-config 子命令的行为契约。"""

    def setUp(self) -> None:
        import tempfile

        # 合法配置
        fd, self.cfg_path = tempfile.mkstemp(suffix=".yaml")
        os.close(fd)
        _write_config(Path(self.cfg_path))

    def tearDown(self) -> None:
        Path(self.cfg_path).unlink(missing_ok=True)

    def _make_manager(self, config_path=None):
        """构造 TunnelManager 用于直接调用 _check_config。"""
        cfg = config_path or self.cfg_path
        return TunnelManager.__new__(TunnelManager)

    @patch("tunnel_manager.TunnelManager._acquire_lock")
    @patch("tunnel_manager.subprocess.Popen")
    @patch("tunnel_manager.setup_logging")
    def test_check_config_does_not_acquire_lock(self, mock_logging, mock_popen, mock_lock):
        """check-config 不应获取 /var/run 锁，普通用户也能运行。"""
        manager = self._make_manager()
        manager.config_path = Path(self.cfg_path)
        # load_config 会被调用，但通过 mock 避免 sys.exit
        with patch.object(
            TunnelManager,
            "load_config",
            return_value={
                "ssh_options": {},
                "hosts_config": {},
                "tunnels_config": [],
            },
        ):
            result = manager._check_config()

        self.assertEqual(result, 0, "合法配置应返回 0")
        mock_lock.assert_not_called()
        mock_logging.assert_not_called()
        mock_popen.assert_not_called()

    @patch("tunnel_manager.TunnelManager._acquire_lock")
    @patch("tunnel_manager.subprocess.Popen")
    @patch("tunnel_manager.setup_logging")
    def test_check_config_invalid_returns_1(self, mock_logging, mock_popen, mock_lock):
        """配置文件错误时 _check_config 返回 1（让 main 退出码为 1）。"""
        manager = self._make_manager()
        manager.config_path = Path(self.cfg_path)

        # load_config 在错误时会 sys.exit(1)；被 mock 后我们直接抛 SystemExit(1)
        # 模拟原始行为，验证 _check_config 捕获后返回退出码。
        def fake_load(self):
            raise SystemExit(1)

        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with patch.object(TunnelManager, "load_config", autospec=True, side_effect=fake_load):
            with redirect_stdout(buf):
                result = manager._check_config()

        self.assertEqual(result, 1, "非法配置应返回 1")
        mock_lock.assert_not_called()
        mock_logging.assert_not_called()
        mock_popen.assert_not_called()


class MainCLIArgumentTests(unittest.TestCase):
    """验证 main() 对 argparse 参数的处理。"""

    def test_check_config_flag_triggers_check_and_exits(self):
        """运行 --check-config 应调用 _check_config 并 sys.exit。"""
        with patch.object(sys, "argv", ["tunnel-manager.py", "--check-config", "/tmp/nonexistent.yaml"]):
            with patch.object(TunnelManager, "_check_config", return_value=0) as mock_check:
                with self.assertRaises(SystemExit) as ctx:
                    tunnel_manager.main()
                self.assertEqual(ctx.exception.code, 0, "--check-config 成功应 exit 0")
                # main() 内部会把 config_path 转成 Path 再传给 _check_config
                mock_check.assert_called_once()
                args, _ = mock_check.call_args
                self.assertEqual(str(args[0]), "/tmp/nonexistent.yaml")

    def test_check_config_failure_exits_with_code_1(self):
        """--check-config 失败时 exit 1。"""
        with patch.object(sys, "argv", ["tunnel-manager.py", "--check-config"]):
            with patch.object(TunnelManager, "_check_config", return_value=1):
                with self.assertRaises(SystemExit) as ctx:
                    tunnel_manager.main()
                self.assertEqual(ctx.exception.code, 1)

    def test_default_invokes_run_loop(self):
        """无参数或带 config_path 时进入 TunnelManager(config_path).run()。"""
        with patch.object(sys, "argv", ["tunnel-manager.py", "/tmp/some-config.yaml"]):
            with patch.object(TunnelManager, "run") as mock_run:
                with patch.object(TunnelManager, "__init__", return_value=None) as mock_init:
                    tunnel_manager.main()
                    mock_init.assert_called_once_with("/tmp/some-config.yaml")
                    mock_run.assert_called_once()

    def test_unexpected_exception_from_init_becomes_friendly_exit_1(self):
        """__init__/run() 抛出的未预期异常不应该以裸 Python traceback 甩给用户，
        而应该被 main() 顶层捕获，通过 logging.exception 记录完整堆栈后
        exit code 1（不再额外 print，见 test_no_redundant_print_on_error）。"""
        with patch.object(sys, "argv", ["tunnel-manager.py", "/tmp/some-config.yaml"]):
            with patch.object(TunnelManager, "__init__", side_effect=ValueError("boom")):
                with self.assertRaises(SystemExit) as ctx:
                    tunnel_manager.main()
                self.assertEqual(ctx.exception.code, 1)

    def test_unexpected_exception_from_run_becomes_friendly_exit_1(self):
        with patch.object(sys, "argv", ["tunnel-manager.py", "/tmp/some-config.yaml"]):
            with patch.object(TunnelManager, "__init__", return_value=None):
                with patch.object(TunnelManager, "run", side_effect=RuntimeError("boom")):
                    with self.assertRaises(SystemExit) as ctx:
                        tunnel_manager.main()
                    self.assertEqual(ctx.exception.code, 1)

    def test_no_redundant_print_on_error(self):
        """main() 的兜底 except 不应该再额外 print 一行——logging.exception
        自带写向 stderr 的 StreamHandler（见 setup_logging），重复打印同一个
        错误只会让运维在只看 stderr 的场景下看到两条格式不一致的记录。"""
        with patch.object(sys, "argv", ["tunnel-manager.py", "/tmp/some-config.yaml"]):
            with patch.object(TunnelManager, "__init__", side_effect=ValueError("boom")):
                with patch("tunnel_manager.print") as mock_print, \
                     patch("tunnel_manager.logging.exception") as mock_log_exception:
                    with self.assertRaises(SystemExit) as ctx:
                        tunnel_manager.main()
                    self.assertEqual(ctx.exception.code, 1)
                mock_print.assert_not_called()
                mock_log_exception.assert_called_once()

    def test_check_config_path_unexpected_exception_also_becomes_friendly_exit_1(self):
        """--check-config 路径本身若抛出非 SystemExit 的未预期异常
        （例如未来在 _check_config/_apply_reconnect_tuning 中新增的校验逻辑
        出错），也应该被 main() 顶层的同一个 try/except 兜住，而不是逃逸成
        裸 Python traceback——之前这条路径完全在 try 块之外。"""
        with patch.object(sys, "argv", ["tunnel-manager.py", "--check-config", "/tmp/x.yaml"]):
            with patch.object(TunnelManager, "_check_config", side_effect=RuntimeError("boom")):
                with self.assertRaises(SystemExit) as ctx:
                    tunnel_manager.main()
                self.assertEqual(ctx.exception.code, 1)

    def test_intentional_sys_exit_from_init_passes_through_unchanged(self):
        """_acquire_lock 等主动调用的 sys.exit(2)/(3) 应该原样传播，
        不应被 main() 的兜底 except Exception 拦截或改写退出码。"""
        with patch.object(sys, "argv", ["tunnel-manager.py", "/tmp/some-config.yaml"]):
            with patch.object(TunnelManager, "__init__", side_effect=SystemExit(2)):
                with self.assertRaises(SystemExit) as ctx:
                    tunnel_manager.main()
                self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()