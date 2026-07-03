"""测试单实例锁：防止重复运行产生重连风暴。

锁位置：默认 /var/run/tunnel-manager.lock，测试中通过 lock_path 注入。
锁冲突：第二个实例必须以 SystemExit(2) 退出。
"""

import importlib.util
import os
import subprocess  # noqa: F401  # 保留真实类引用
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


# 用 importlib 加载含 '-' 的模块名（tunnel-manager.py）
ROOT = Path(__file__).resolve().parent.parent
SRC_FILE = ROOT / "tunnel-manager.py"
_spec = importlib.util.spec_from_file_location("tunnel_manager", SRC_FILE)
assert _spec and _spec.loader, "无法加载 tunnel-manager.py"
tunnel_manager = importlib.util.module_from_spec(_spec)
sys.modules["tunnel_manager"] = tunnel_manager
_spec.loader.exec_module(tunnel_manager)

TunnelManager = tunnel_manager.TunnelManager


def _write_minimal_config(path: Path) -> Path:
    """写入一个最小的、能让 TunnelManager.__init__ 跑到锁获取阶段的配置。"""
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
        "tunnels_config": [],
        "logging": {"log_file_path": "tunnel_manager_test.log", "backup_count": 1},
    }
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    return path


class SingletonLockTests(unittest.TestCase):
    """验证 fcntl advisory lock 的获取与冲突退出行为。"""

    def setUp(self) -> None:
        import tempfile

        self._cfg = tempfile.NamedTemporaryFile(
            suffix=".yaml", delete=False, mode="w", encoding="utf-8"
        )
        self._cfg.close()
        _write_minimal_config(Path(self._cfg.name))

        # 每个测试使用独立的临时 lock 文件，避免互相干扰
        self._lock = tempfile.NamedTemporaryFile(
            suffix=".lock", delete=False, dir=tempfile.gettempdir()
        )
        self._lock.close()
        self.lock_path = Path(self._lock.name)
        if self.lock_path.exists():
            self.lock_path.unlink()

    def tearDown(self) -> None:
        Path(self._cfg.name).unlink(missing_ok=True)
        if self.lock_path.exists():
            try:
                self.lock_path.unlink()
            except IsADirectoryError:
                pass

    def test_first_instance_acquires_lock_and_writes_pid(self):
        """第一个实例应成功获取锁，并将当前 PID 写入锁文件。"""
        mgr = TunnelManager(config_path=self._cfg.name, lock_path=str(self.lock_path))
        try:
            self.assertTrue(self.lock_path.exists(), "lock 文件应该被创建")
            self.assertEqual(
                self.lock_path.read_text().strip(),
                str(os.getpid()),
                "lock 文件应写入当前 PID",
            )
        finally:
            mgr.running = False
            mgr._release_lock()

    def test_second_instance_exits_with_code_2(self):
        """第二个实例应抛 SystemExit(2)，并告知已有 PID。"""
        # 第一个实例持有锁
        first = TunnelManager(
            config_path=self._cfg.name, lock_path=str(self.lock_path)
        )
        try:
            # 第二个实例尝试获取同一个锁，必须 SystemExit(2)
            with self.assertRaises(SystemExit) as ctx:
                TunnelManager(
                    config_path=self._cfg.name, lock_path=str(self.lock_path)
                )
            self.assertEqual(
                ctx.exception.code,
                2,
                "锁冲突时应退出码 2",
            )

            # 锁文件内容应仍指向第一个进程的 PID，不被覆盖
            self.assertEqual(self.lock_path.read_text().strip(), str(os.getpid()))
        finally:
            first.running = False
            first._release_lock()

    def test_lock_released_after_release_allows_new_instance(self):
        """释放锁后，新实例应能正常启动。"""
        first = TunnelManager(
            config_path=self._cfg.name, lock_path=str(self.lock_path)
        )
        first._release_lock()

        # 第一个实例已释放锁，第二个应能成功
        second = TunnelManager(
            config_path=self._cfg.name, lock_path=str(self.lock_path)
        )
        try:
            self.assertEqual(
                self.lock_path.read_text().strip(),
                str(os.getpid()),
                "新实例应重新写入自己的 PID",
            )
        finally:
            second.running = False
            second._release_lock()


if __name__ == "__main__":
    unittest.main()