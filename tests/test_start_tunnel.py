"""测试 start_tunnel 的子进程输出处理是否安全。

核心目标：防止回归到 stdout/stderr=PIPE 但不消费的阻塞模式。
"""

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


# 由于源文件名包含 '-'（tunnel-manager.py），Python 不能直接 import，
# 这里用 importlib 按文件名加载，并赋予模块名 'tunnel_manager'。
ROOT = Path(__file__).resolve().parent.parent
SRC_FILE = ROOT / "tunnel-manager.py"
_spec = importlib.util.spec_from_file_location("tunnel_manager", SRC_FILE)
assert _spec and _spec.loader, "无法加载 tunnel-manager.py"
tunnel_manager = importlib.util.module_from_spec(_spec)
sys.modules["tunnel_manager"] = tunnel_manager
_spec.loader.exec_module(tunnel_manager)

TunnelManager = tunnel_manager.TunnelManager

# 保留真实 subprocess.Popen 类的引用，供 mock 工厂用作 spec。
# 在 @patch("tunnel_manager.subprocess.Popen") 上下文中，被 patch 的是
# tunnel_manager 模块的属性（即 MagicMock），用它做 spec 会触发
# InvalidSpecError: Cannot spec a Mock object。
_REAL_SUBPROCESS_POPEN = subprocess.Popen


def _make_manager(tmp_config: Path, lock_path: Path) -> TunnelManager:
    """构造一个最小可用的 TunnelManager 实例（绕过真实 YAML 依赖）。

    lock_path 必须传入临时路径，避免与 /var/run 的默认锁冲突。
    """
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
    tmp_config.write_text(yaml.safe_dump(config), encoding="utf-8")
    return TunnelManager(str(tmp_config), lock_path=str(lock_path))


class StartTunnelOutputHandlingTests(unittest.TestCase):
    """验证 SSH 子进程 stdout/stderr 被安全地丢弃到 DEVNULL。"""

    def setUp(self) -> None:
        # 在临时目录构造一个临时配置文件；lock 路径仅作为字符串提供，
        # 由 _acquire_lock 自行 open，避免两个 fd 同时持有同名文件。
        import tempfile

        self._tmp = tempfile.NamedTemporaryFile(
            suffix=".yaml", delete=False, mode="w", encoding="utf-8"
        )
        self._tmp.close()
        self.tmp_config = Path(self._tmp.name)

        # 使用 mkstemp 立即关闭 fd，只保留路径
        fd, name = tempfile.mkstemp(suffix=".lock", dir=tempfile.gettempdir())
        os.close(fd)
        self.lock_path = Path(name)
        # _acquire_lock 会用 'a+' 重新 open，先删掉空文件
        self.lock_path.unlink()

    def tearDown(self) -> None:
        if self.tmp_config.exists():
            self.tmp_config.unlink()
        if self.lock_path.exists():
            try:
                self.lock_path.unlink()
            except IsADirectoryError:
                pass

    def _patched_popen_factory(self, poll_return: object = None, returncode: int = 0):
        """构造一个 mock Popen：模拟启动成功(poll()=None)或失败。

        注意：spec 必须用真实的 subprocess.Popen（import 阶段拿到的引用），
        不能用被 @patch 替换后的 MagicMock，否则会触发 InvalidSpecError。
        """
        mock_proc = MagicMock(spec=_REAL_SUBPROCESS_POPEN)
        mock_proc.poll.return_value = poll_return  # None 表示仍存活
        mock_proc.returncode = returncode
        return mock_proc

    @patch("tunnel_manager.subprocess.Popen")
    @patch("tunnel_manager.time.sleep", return_value=None)
    def test_uses_devnull_for_stdout_and_stderr(self, mock_sleep, mock_popen):
        """防止回归：必须使用 DEVNULL，否则管道缓冲区写满后子进程会阻塞。"""
        mock_popen.return_value = self._patched_popen_factory(poll_return=None)

        manager = _make_manager(self.tmp_config, self.lock_path)
        try:
            process = manager.start_tunnel("test-host", manager.grouped_configs["test-host"])
            self.assertIsNotNone(process)

            # 关键断言：必须是 DEVNULL，绝不允许 PIPE
            _, kwargs = mock_popen.call_args
            self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
            self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)
        finally:
            # 避免 manager.shutdown() 在测试结束时调用 sys.exit(0)
            manager.running = False
            manager._release_lock()

    @patch("tunnel_manager.subprocess.Popen")
    @patch("tunnel_manager.time.sleep", return_value=None)
    def test_start_failure_records_exit_code_without_crashing(self, mock_sleep, mock_popen):
        """启动失败时只记录 exit code，不尝试读已关闭的 PIPE。"""
        mock_popen.return_value = self._patched_popen_factory(
            poll_return=255, returncode=255
        )

        manager = _make_manager(self.tmp_config, self.lock_path)
        try:
            result = manager.start_tunnel("test-host", manager.grouped_configs["test-host"])
            # 启动失败必须返回 None，不能抛异常
            self.assertIsNone(result)

            _, kwargs = mock_popen.call_args
            self.assertEqual(kwargs.get("stdout"), subprocess.DEVNULL)
            self.assertEqual(kwargs.get("stderr"), subprocess.DEVNULL)
        finally:
            manager.running = False
            manager._release_lock()

    @patch("tunnel_manager.subprocess.Popen")
    def test_unexpected_exception_logs_full_traceback(self, mock_popen):
        """bare except 捕获到的未预期异常（而不是"ssh 没起来"这类运行期
        问题）应该用 logging.exception 记录完整堆栈，而不是只记 str(e)——
        否则以后字段改名之类的编程错误会被悄悄伪装成"启动失败"，没有堆栈
        可供定位。"""
        mock_popen.side_effect = KeyError("local_bind")

        manager = _make_manager(self.tmp_config, self.lock_path)
        try:
            with patch("tunnel_manager.logging.exception") as mock_log_exception, \
                 patch("tunnel_manager.logging.error") as mock_log_error:
                result = manager.start_tunnel("test-host", manager.grouped_configs["test-host"])
            self.assertIsNone(result)
            mock_log_exception.assert_called_once()
            mock_log_error.assert_not_called()
        finally:
            manager.running = False
            manager._release_lock()


if __name__ == "__main__":
    unittest.main()