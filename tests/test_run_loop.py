"""测试 run() 主循环的三处修复：

1. 退避等待不再阻塞主循环：某个主机在退避重连时，其它主机应继续被正常监控/重启，
   且循环内不应再出现长时间阻塞的 time.sleep(delay) 调用。
2. retry_count 只有在持续健康超过 RETRY_RESET_AFTER_SECONDS 后才清零，
   防止刚重连成功就重置导致的重连风暴。
3. `remote` 类型隧道的 local_bind 是本地目标服务地址而非隧道监听端口，
   健康检查应跳过它，不应因本地目标服务问题而误杀健康的隧道。

注意：run() 每次被调用都会在开头重新初始化 managed_tunnels，因此每个测试
都只调用一次 run()，通过 mock 的 time.sleep 在循环内部提前把 running 置 False
来结束循环，而不是重复调用 run()。
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


ROOT = Path(__file__).resolve().parent.parent
SRC_FILE = ROOT / "tunnel-manager.py"
_spec = importlib.util.spec_from_file_location("tunnel_manager", SRC_FILE)
assert _spec and _spec.loader, "无法加载 tunnel-manager.py"
tunnel_manager = importlib.util.module_from_spec(_spec)
sys.modules["tunnel_manager"] = tunnel_manager
_spec.loader.exec_module(tunnel_manager)

TunnelManager = tunnel_manager.TunnelManager


def _bare_manager() -> TunnelManager:
    """构造一个跳过 __init__（不加锁、不读配置文件）的 TunnelManager 实例。"""
    manager = TunnelManager.__new__(TunnelManager)
    manager.running = True
    manager.managed_tunnels = {}
    manager._lock_file = None
    return manager


def _counting_time(start=1000.0, step=1.0):
    """返回一个每次调用都固定自增 step 的假 time.time()，与 sleep 解耦，
    避免因为 sleep 参数不同而让时间推进量变得难以预测。"""
    state = {"t": start}

    def _time():
        state["t"] += step
        return state["t"]

    return _time


class StartupTimestampAccuracyTests(unittest.TestCase):
    """修复点：串行启动多个 host 时，每个 host 的 connected_since/
    last_health_check 必须反映它自己实际完成启动的时刻，而不是整个启动循环
    开始前只抓的那一个共享时间戳（否则 host 越多，越靠后的 host 的时间戳
    越不准，retry_reset_after_seconds 的清零窗口会被提前触发）。"""

    def test_each_host_gets_its_own_fresh_timestamp(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "host-1": [{"host": "host-1", "type": "local",
                        "local_bind": "127.0.0.1:19101", "remote_bind": "127.0.0.1:1"}],
            "host-2": [{"host": "host-2", "type": "local",
                        "local_bind": "127.0.0.1:19102", "remote_bind": "127.0.0.1:2"}],
            "host-3": [{"host": "host-3", "type": "local",
                        "local_bind": "127.0.0.1:19103", "remote_bind": "127.0.0.1:3"}],
        }

        process = MagicMock()
        process.poll.return_value = None

        def fake_sleep(seconds):
            manager.running = False

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=5.0)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", return_value=process), \
             patch.object(manager, "check_port_health", return_value=True), \
             patch.object(manager, "shutdown"):
            manager.run()

        timestamps = [
            manager.managed_tunnels[h]["connected_since"]
            for h in ("host-1", "host-2", "host-3")
        ]
        # 每个 host 的时间戳必须严格递增（反映各自实际完成启动的先后顺序），
        # 而不是全部相等（旧行为：只在循环开始前取一次 now）。
        self.assertEqual(len(set(timestamps)), 3, f"时间戳应互不相同: {timestamps}")
        self.assertEqual(timestamps, sorted(timestamps))
        for h in ("host-1", "host-2", "host-3"):
            info = manager.managed_tunnels[h]
            self.assertEqual(info["connected_since"], info["last_health_check"])


class NonBlockingBackoffTests(unittest.TestCase):
    """修复点 1：一个主机的退避等待不能阻塞其它主机的监控。"""

    def test_bad_host_backoff_does_not_block_loop_and_never_sleeps_long(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "bad-host": [
                {
                    "host": "bad-host",
                    "type": "local",
                    "local_bind": "127.0.0.1:19001",
                    "remote_bind": "127.0.0.1:1",
                }
            ],
            "good-host": [
                {
                    "host": "good-host",
                    "type": "local",
                    "local_bind": "127.0.0.1:19002",
                    "remote_bind": "127.0.0.1:2",
                }
            ],
        }

        sleep_calls = []

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 60:
                manager.running = False

        good_process = MagicMock()
        good_process.poll.return_value = None  # 一直存活

        start_tunnel_calls = []

        def fake_start_tunnel(host_key, configs, hostname_index=0):
            start_tunnel_calls.append(host_key)
            if host_key == "bad-host":
                return None  # 一直启动失败
            return good_process

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=2.0)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", side_effect=fake_start_tunnel), \
             patch.object(manager, "check_port_health", return_value=True), \
             patch.object(manager, "shutdown"):
            manager.run()

        # 核心断言：循环里不应再出现旧代码那种长达 5/15/30/60/120/180 秒的
        # 阻塞式 time.sleep(delay)；只允许每轮末尾的 1 秒心跳。
        self.assertTrue(
            all(s <= 1 for s in sleep_calls),
            f"检测到疑似阻塞式退避 sleep 调用: {sleep_calls}",
        )

        # bad-host 应该在模拟运行期间被反复重试多次（证明退避是通过
        # next_retry_at 时间戳推进的，而不是靠阻塞 sleep）。
        self.assertGreater(start_tunnel_calls.count("bad-host"), 3)

        # good-host 全程健康，不应被 bad-host 的退避拖慢初始化。
        self.assertEqual(start_tunnel_calls.count("good-host"), 1)
        self.assertEqual(manager.managed_tunnels["good-host"]["status"], "running")

        # bad-host 的退避计数应随着反复失败持续增长。
        self.assertGreater(manager.managed_tunnels["bad-host"]["retry_count"], 1)


class RemoteTunnelHealthCheckTests(unittest.TestCase):
    """修复点 3：remote 类型隧道不应被本地端口探测误判为僵死。"""

    def test_remote_tunnel_skips_local_port_probe(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "remote-host": [
                {
                    "host": "remote-host",
                    "type": "remote",
                    "local_bind": "127.0.0.1:19003",
                    "remote_bind": "127.0.0.1:19004",
                }
            ]
        }

        process = MagicMock()
        process.poll.return_value = None  # 进程存活

        def fake_sleep(seconds):
            manager.running = False  # 跑一轮就停

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=20.0)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", return_value=process), \
             patch.object(manager, "check_port_health", return_value=False) as mock_health, \
             patch.object(manager, "shutdown"):
            # step=20，两次 time.time() 调用后即超过 30 秒的健康检测间隔，
            # 确保第一轮循环就会触发健康检测窗口。
            manager.run()

        mock_health.assert_not_called()
        self.assertEqual(manager.managed_tunnels["remote-host"]["status"], "running")


class CrashSafetyTests(unittest.TestCase):
    """修复点：主循环遇到未预期异常时也要清理子进程、释放锁，不留孤儿/死锁。

    注意：`check_port_health`/`_probe_tunnel_health` 抛出的异常现在会被
    `_probe_after_connect` 就地捕获、当作"探测失败"处理（见
    ImmediateProbeExceptionSafetyTests），不会再向上传播触发这里的
    crash-safety 清理路径——这是有意的行为变化：单个 host 探测时的异常不该
    让整个多主机 manager 崩溃退出。所以这里改用 `start_tunnel` 本身抛异常来
    模拟"真正未预期、没有被任何地方捕获"的异常。
    """

    def test_unexpected_exception_cleans_up_and_reraises(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "host-a": [
                {
                    "host": "host-a",
                    "type": "local",
                    "local_bind": "127.0.0.1:19006",
                    "remote_bind": "127.0.0.1:4",
                }
            ]
        }

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=1.0)), \
             patch("tunnel_manager.time.sleep"), \
             patch.object(manager, "start_tunnel", side_effect=RuntimeError("boom")), \
             patch.object(manager, "_terminate_all_tunnels") as mock_cleanup, \
             patch.object(manager, "_release_lock") as mock_release:
            with self.assertRaises(RuntimeError):
                manager.run()

        mock_cleanup.assert_called()
        mock_release.assert_called()


class TerminationLoggingConsistencyTests(unittest.TestCase):
    """修复点：清理子进程时若发生意外异常，应该用 logging.exception 记录
    完整堆栈，而不是只记 repr(e)——和 check_port_health/_probe_after_connect/
    start_tunnel 保持一致的风格，才能区分"进程本身处于诡异状态"和"清理代码
    本身有 bug"。"""

    def test_terminate_all_tunnels_logs_full_traceback_on_error(self):
        manager = _bare_manager()
        process = MagicMock()
        process.terminate.side_effect = OSError("simulated kernel-level oddity")
        manager.managed_tunnels = {"host-a": {"process": process}}

        with patch("tunnel_manager.logging.exception") as mock_log_exception, \
             patch("tunnel_manager.logging.error") as mock_log_error:
            manager._terminate_all_tunnels()

        mock_log_exception.assert_called_once()
        mock_log_error.assert_not_called()

    def test_terminate_process_safely_logs_full_traceback_on_error(self):
        manager = _bare_manager()
        process = MagicMock()
        process.terminate.side_effect = ProcessLookupError("already reaped")

        with patch("tunnel_manager.logging.exception") as mock_log_exception, \
             patch("tunnel_manager.logging.error") as mock_log_error:
            manager._terminate_process_safely("host-a", process)

        mock_log_exception.assert_called_once()
        mock_log_error.assert_not_called()


class NextRetryAtFreshnessTests(unittest.TestCase):
    """修复点 3：故障刚被发现时计算 next_retry_at 应该用当下最新的时间，而不是
    本次 _monitor_tick 循环刚进入该 host 时读到的、可能已经因为健康探测
    耗时而过期的 now。"""

    def test_next_retry_at_uses_fresh_timestamp_not_stale_now(self):
        manager = _bare_manager()
        manager.health_check_interval = 0  # 确保第一次 tick 就触发健康探测
        manager.retry_reset_after_seconds = tunnel_manager.RETRY_RESET_AFTER_SECONDS
        manager.backoff_schedule = tunnel_manager.DEFAULT_BACKOFF_SCHEDULE
        manager.grouped_configs = {
            "host-a": [{"host": "host-a", "type": "local",
                        "local_bind": "127.0.0.1:19201", "remote_bind": "127.0.0.1:1"}],
        }

        process = MagicMock()
        process.poll.return_value = None

        time_calls = {"n": 0}

        def fake_time():
            time_calls["n"] += 1
            return 1000.0 + time_calls["n"]  # 每调用一次前进 1 秒

        def fake_sleep(seconds):
            manager.running = False

        # check_port_health 本身也会推进"时间"，模拟探测本身耗时；
        # 探测发生在 now 被读取之后，所以探测期间流逝的时间不应该被忽略。
        def slow_check_port_health(bind_str):
            tunnel_manager.time.time()
            tunnel_manager.time.time()
            return False

        with patch("tunnel_manager.time.time", side_effect=fake_time), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", return_value=process), \
             patch.object(manager, "check_port_health", side_effect=slow_check_port_health), \
             patch.object(manager, "shutdown"):
            # 先跑一次 run() 的等价流程：手动布置一个"已存活"的 host，直接调用
            # _monitor_tick 而不经过 run() 的启动阶段，避免启动阶段也消耗
            # fake_time 调用次数、干扰断言。
            manager.managed_tunnels["host-a"] = {
                "process": process,
                "configs": manager.grouped_configs["host-a"],
                "status": "running",
                "retry_count": 0,
                "current_hostname_index": 0,
                "last_health_check": 0.0,
                "connected_since": 0.0,
                "next_retry_at": 0.0,
            }
            calls_before = time_calls["n"]
            manager._monitor_tick()
            calls_after = time_calls["n"]

        info = manager.managed_tunnels["host-a"]
        self.assertEqual(info["status"], "reconnecting")
        # 如果实现仍然用"进入该 host 时读到的 now"（即本次 tick 里第一次
        # fake_time() 调用的返回值）来算 next_retry_at，会比"探测结束后
        # 重新读取的时间"更早；这里断言 next_retry_at 至少不早于探测结束后
        # （即本次 tick 内最后一次 time.time() 调用）的时间戳，证明确实用了
        # 新鲜的时间戳而不是探测前的旧值。
        last_reading = 1000.0 + calls_after
        first_reading_this_tick = 1000.0 + calls_before + 1
        delay = manager.calculate_backoff_delay(0)
        self.assertGreaterEqual(info["next_retry_at"], last_reading + delay)
        self.assertGreater(
            info["next_retry_at"], first_reading_this_tick + delay,
            "next_retry_at 不应仍然基于探测开始前的旧时间戳计算",
        )


class RetryCountResetTimingTests(unittest.TestCase):
    """修复点 2：retry_count 需持续健康超过阈值后才清零。"""

    def _run_flaky_host(self, time_step, stop_after_sleeps):
        """启动一个先失败两次、第三次才连上的主机，运行到指定的 sleep 次数。"""
        manager = _bare_manager()
        manager.grouped_configs = {
            "flaky-host": [
                {
                    "host": "flaky-host",
                    "type": "local",
                    "local_bind": "127.0.0.1:19005",
                    "remote_bind": "127.0.0.1:3",
                }
            ]
        }

        process = MagicMock()
        process.poll.return_value = None  # 一旦连上就一直存活

        sleep_calls = []

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= stop_after_sleeps:
                manager.running = False

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=time_step)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", side_effect=[None, None, process]), \
             patch.object(manager, "check_port_health", return_value=True), \
             patch.object(manager, "shutdown"):
            manager.run()

        return manager

    def test_retry_count_not_reset_shortly_after_reconnect(self):
        # 小步长、少量循环：重连成功后经过的健康时间远小于 RETRY_RESET_AFTER_SECONDS。
        manager = self._run_flaky_host(time_step=2.0, stop_after_sleeps=5)
        info = manager.managed_tunnels["flaky-host"]
        self.assertEqual(info["status"], "running")
        self.assertGreater(
            info["retry_count"], 0, "重连成功后不应立即清零 retry_count"
        )

    def test_retry_count_reset_after_sustained_health(self):
        # 大步长、更多循环：确保重连后持续健康的时间超过 RETRY_RESET_AFTER_SECONDS。
        manager = self._run_flaky_host(time_step=20.0, stop_after_sleeps=8)
        info = manager.managed_tunnels["flaky-host"]
        self.assertEqual(info["status"], "running")
        self.assertEqual(
            info["retry_count"], 0, "持续健康超过阈值后应清零 retry_count"
        )


class ImmediateProbeAfterConnectTests(unittest.TestCase):
    """修复点：(re)连接成功后立即做一次健康探测，不必等下一个 30s 窗口。"""

    def test_initial_start_failing_probe_is_treated_as_start_failure(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "host-a": [
                {
                    "host": "host-a",
                    "type": "local",
                    "local_bind": "127.0.0.1:19007",
                    "remote_bind": "127.0.0.1:5",
                }
            ]
        }
        process = MagicMock()
        process.poll.return_value = None  # 进程本身存活

        def fake_sleep(seconds):
            manager.running = False

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=1.0)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", return_value=process), \
             patch.object(manager, "check_port_health", return_value=False), \
             patch.object(manager, "shutdown"):
            manager.run()

        info = manager.managed_tunnels["host-a"]
        # 进程虽然存活，但端口探测不通，应被视为启动失败并终止该进程。
        process.terminate.assert_called()
        self.assertIsNone(info["process"])
        self.assertEqual(info["status"], "reconnecting")

    def test_reconnect_failing_probe_counts_as_failed_attempt(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "host-b": [
                {
                    "host": "host-b",
                    "type": "local",
                    "local_bind": "127.0.0.1:19008",
                    "remote_bind": "127.0.0.1:6",
                }
            ]
        }

        sleep_calls = []

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 5:
                manager.running = False

        # 初始启动失败（返回 None），随后每次“重连”都拿到一个存活进程，
        # 但健康探测一直失败 -> 应该一直被当作重连失败，而不是变成 running。
        reconnect_process = MagicMock()
        reconnect_process.poll.return_value = None

        def fake_start_tunnel(host_key, configs, hostname_index=0):
            return reconnect_process

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=2.0)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", side_effect=fake_start_tunnel), \
             patch.object(manager, "check_port_health", return_value=False), \
             patch.object(manager, "shutdown"):
            manager.run()

        info = manager.managed_tunnels["host-b"]
        self.assertEqual(info["status"], "reconnecting")
        self.assertGreater(info["retry_count"], 0)


class ImmediateProbeExceptionSafetyTests(unittest.TestCase):
    """修复点：immediate probe 本身抛异常也不能让刚启动的进程变成孤儿。

    `check_port_health` 抛出的任何异常都会被 `_probe_after_connect` 就地捕获
    并当作"探测失败"处理，从而保证：1) 探测失败的进程一定会被 terminate；
    2) 该 host 一定会被写入 managed_tunnels（而不是因为异常提前退出，
    导致外层 `_terminate_all_tunnels` 遍历 managed_tunnels 时找不到它）。
    """

    def test_probe_exception_during_initial_start_still_terminates_and_records(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "host-a": [
                {
                    "host": "host-a",
                    "type": "local",
                    "local_bind": "127.0.0.1:19009",
                    "remote_bind": "127.0.0.1:7",
                }
            ]
        }
        process = MagicMock()
        process.poll.return_value = None

        def fake_sleep(seconds):
            manager.running = False

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=1.0)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", return_value=process), \
             patch.object(manager, "check_port_health", side_effect=RuntimeError("boom")), \
             patch.object(manager, "shutdown"):
            # 不应该抛出异常传播到调用方。
            manager.run()

        # 进程必须被 terminate，且该 host 必须被记录进 managed_tunnels，
        # 这样外层清理逻辑（_terminate_all_tunnels）才能找到并处理它。
        process.terminate.assert_called()
        self.assertIn("host-a", manager.managed_tunnels)
        info = manager.managed_tunnels["host-a"]
        self.assertIsNone(info["process"])
        self.assertEqual(info["status"], "reconnecting")

    def test_probe_exception_during_reconnect_still_terminates_and_schedules_retry(self):
        manager = _bare_manager()
        manager.grouped_configs = {
            "host-b": [
                {
                    "host": "host-b",
                    "type": "local",
                    "local_bind": "127.0.0.1:19010",
                    "remote_bind": "127.0.0.1:8",
                }
            ]
        }

        sleep_calls = []

        def fake_sleep(seconds):
            sleep_calls.append(seconds)
            if len(sleep_calls) >= 5:
                manager.running = False

        reconnect_process = MagicMock()
        reconnect_process.poll.return_value = None
        call_count = {"n": 0}

        def fake_start_tunnel(host_key, configs, hostname_index=0):
            call_count["n"] += 1
            if call_count["n"] == 1:
                return None
            return reconnect_process

        with patch("tunnel_manager.time.time", side_effect=_counting_time(step=2.0)), \
             patch("tunnel_manager.time.sleep", side_effect=fake_sleep), \
             patch.object(manager, "start_tunnel", side_effect=fake_start_tunnel), \
             patch.object(manager, "check_port_health", side_effect=RuntimeError("boom")), \
             patch.object(manager, "shutdown"):
            manager.run()

        reconnect_process.terminate.assert_called()
        info = manager.managed_tunnels["host-b"]
        self.assertIsNone(info["process"])
        self.assertEqual(info["status"], "reconnecting")
        self.assertGreater(info["retry_count"], 0)


class ConfigurableReconnectTuningTests(unittest.TestCase):
    """修复点：health_check_interval / retry_reset_after_seconds / backoff_schedule
    可通过 config.yaml 的 reconnect 段落覆盖，未配置时回退到模块级默认值。"""

    def test_default_backoff_schedule_matches_original_hardcoded_sequence(self):
        manager = _bare_manager()
        # 未经过 __init__，应使用类级默认 backoff_schedule。
        expected = [0, 5, 15, 30, 60, 120, 180, 180]
        actual = [manager.calculate_backoff_delay(n) for n in range(len(expected))]
        self.assertEqual(actual, expected)

    def test_custom_backoff_schedule_is_honored(self):
        manager = _bare_manager()
        manager.backoff_schedule = (1, 2, 3)
        self.assertEqual(manager.calculate_backoff_delay(0), 0)
        self.assertEqual(manager.calculate_backoff_delay(1), 1)
        self.assertEqual(manager.calculate_backoff_delay(2), 2)
        self.assertEqual(manager.calculate_backoff_delay(3), 3)
        self.assertEqual(manager.calculate_backoff_delay(10), 3, "超出表长应固定用最后一个值")

    def test_apply_reconnect_tuning_overrides_from_config(self):
        manager = _bare_manager()
        manager._apply_reconnect_tuning({
            "health_check_interval": 5,
            "retry_reset_after_seconds": 10,
            "backoff_schedule": [1, 2],
        })
        self.assertEqual(manager.health_check_interval, 5)
        self.assertEqual(manager.retry_reset_after_seconds, 10)
        self.assertEqual(manager.backoff_schedule, (1, 2))

    def test_apply_reconnect_tuning_empty_keeps_defaults(self):
        manager = _bare_manager()
        manager._apply_reconnect_tuning({})
        self.assertEqual(manager.health_check_interval, tunnel_manager.HEALTH_CHECK_INTERVAL)
        self.assertEqual(manager.retry_reset_after_seconds, tunnel_manager.RETRY_RESET_AFTER_SECONDS)
        self.assertEqual(manager.backoff_schedule, tunnel_manager.DEFAULT_BACKOFF_SCHEDULE)


class ShutdownExitCodeTests(unittest.TestCase):
    """修复点：shutdown() 的退出码应反映关闭时各主机的健康状态，而不是
    无条件 exit(0)——否则全程故障但恰好在此刻收到正常关闭信号的场景，
    对只看退出码的 supervisor 完全不可见。"""

    def _manager_with_hosts(self, statuses):
        manager = _bare_manager()
        manager.managed_tunnels = {
            f"host-{i}": {"process": None, "status": status}
            for i, status in enumerate(statuses)
        }
        return manager

    def test_all_running_exits_zero(self):
        manager = self._manager_with_hosts(["running", "running"])
        with patch.object(manager, "_terminate_all_tunnels"), \
             patch.object(manager, "_release_lock"):
            with self.assertRaises(SystemExit) as ctx:
                manager.shutdown()
        self.assertEqual(ctx.exception.code, 0)

    def test_any_non_running_exits_one(self):
        manager = self._manager_with_hosts(["running", "reconnecting"])
        with patch.object(manager, "_terminate_all_tunnels"), \
             patch.object(manager, "_release_lock"):
            with self.assertRaises(SystemExit) as ctx:
                manager.shutdown()
        self.assertEqual(ctx.exception.code, 1)

    def test_all_reconnecting_exits_one(self):
        manager = self._manager_with_hosts(["reconnecting", "reconnecting"])
        with patch.object(manager, "_terminate_all_tunnels"), \
             patch.object(manager, "_release_lock"):
            with self.assertRaises(SystemExit) as ctx:
                manager.shutdown()
        self.assertEqual(ctx.exception.code, 1)

    def test_no_hosts_exits_zero(self):
        """没有任何受管主机（例如信号在 run() 的初始化阶段之前就到达）时，
        不应误判为"有不健康主机"。"""
        manager = self._manager_with_hosts([])
        with patch.object(manager, "_terminate_all_tunnels"), \
             patch.object(manager, "_release_lock"):
            with self.assertRaises(SystemExit) as ctx:
                manager.shutdown()
        self.assertEqual(ctx.exception.code, 0)

    def test_release_lock_still_called_even_when_exiting_with_code_1(self):
        manager = self._manager_with_hosts(["reconnecting"])
        with patch.object(manager, "_terminate_all_tunnels") as mock_terminate, \
             patch.object(manager, "_release_lock") as mock_release:
            with self.assertRaises(SystemExit):
                manager.shutdown()
        mock_terminate.assert_called_once()
        mock_release.assert_called_once()


class HealthCheckTimingTests(unittest.TestCase):
    """修复点：last_health_check 应该记录探测*结束后*的时间，而不是探测
    *开始前*的时间——否则 health_check_interval 配得接近探测超时（1s）时，
    会出现探测背靠背连续执行，形同该配置被架空。"""

    def test_last_health_check_uses_post_probe_timestamp(self):
        manager = _bare_manager()
        manager.health_check_interval = 2
        manager.grouped_configs = {}
        process = MagicMock()
        process.poll.return_value = None
        manager.managed_tunnels["host-a"] = {
            "process": process,
            "configs": [{"host": "host-a", "type": "local",
                         "local_bind": "127.0.0.1:19301", "remote_bind": "127.0.0.1:1"}],
            "status": "running",
            "retry_count": 0,
            "current_hostname_index": 0,
            "last_health_check": 0.0,
            "connected_since": 0.0,
            "next_retry_at": 0.0,
        }

        # 模拟探测本身耗时 1 秒：check_port_health 被调用时，"墙钟"往前跳 1 秒。
        state = {"t": 2.001}  # now 一开始读到 2.001，超过 last_health_check(0)+interval(2)

        def fake_time():
            return state["t"]

        def slow_check_port_health(bind_str):
            state["t"] += 1.0  # 探测耗时 1 秒
            return True

        with patch("tunnel_manager.time.time", side_effect=fake_time), \
             patch.object(manager, "check_port_health", side_effect=slow_check_port_health):
            manager._monitor_tick()

        # last_health_check 必须是探测结束后的时间（3.001），而不是探测开始前
        # 读到的 now（2.001）——否则下一轮巡检会立刻又判定"间隔已到"，探测背靠背执行。
        self.assertAlmostEqual(
            manager.managed_tunnels["host-a"]["last_health_check"], 3.001, places=3
        )


if __name__ == "__main__":
    unittest.main()
