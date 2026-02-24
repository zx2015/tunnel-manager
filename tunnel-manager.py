#!/usr/bin/env python3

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

def setup_logging(config: dict) -> None:
    """根据配置设置日志记录"""
    log_config = config.get('logging', {})
    log_file_path = log_config.get('log_file_path', 'tunnel_manager.log')
    backup_count = log_config.get('backup_count', 3)

    # 确保日志路径是基于脚本目录的绝对路径，防止写到根目录
    if not os.path.isabs(log_file_path):
        script_dir = Path(__file__).resolve().parent
        log_file_path = str(script_dir / log_file_path)

    # 获取根 logger
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    # 移除所有现有的 handlers
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    # 创建格式化器
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')

    # 创建控制台 handler
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    root_logger.addHandler(stream_handler)

    # 创建按天轮转的文件 handler
    file_handler = TimedRotatingFileHandler(
        log_file_path,
        when='midnight',
        interval=1,
        backupCount=backup_count
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)

class TunnelManager:
    def __init__(self, config_path: Optional[str] = None):
        if config_path is None:
            # 默认在脚本所在目录下查找 config.yaml
            script_dir = Path(__file__).resolve().parent
            self.config_path = script_dir / 'config.yaml'
        else:
            self.config_path = Path(config_path).resolve()
        
        self.managed_tunnels: Dict[str, dict] = {}
        self.running = True
        self.config = self.load_config()
        setup_logging(self.config)
        
        # 将隧道配置按主机分组（方案 A：合并 SSH 隧道）
        self.grouped_configs = self._group_tunnels_by_host()
        self._setup_signal_handlers()
        logging.info(f'成功加载配置文件: {self.config_path}')
    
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
            
            # 验证配置文件结构
            required_sections = ['ssh_options', 'hosts_config', 'tunnels_config']
            for section in required_sections:
                if section not in config:
                    raise ValueError(f'配置文件缺少必需的 {section} 部分')
            
            self.ssh_options = config['ssh_options']
            self.hosts_config = config['hosts_config']
            self.tunnels_config = config['tunnels_config']
            
            return config
        except Exception as e:
            print(f'加载配置文件失败: {str(e)}')
            sys.exit(1)
    
    def check_port_health(self, bind_str: str) -> bool:
        """真实连通性检测：尝试连接本地绑定的端口"""
        try:
            # 解析 bind_str 如 "0.0.0.0:33130" 或 "127.0.0.1:1180" 或 "1080"
            bind_str = str(bind_str)
            if ':' in bind_str:
                parts = bind_str.split(':')
                port = int(parts[-1])
                # 探测时始终使用 localhost，因为 0.0.0.0 可能在某些环境下不可直接连接
                host = '127.0.0.1'
            else:
                host = '127.0.0.1'
                port = int(bind_str)
            
            # 使用 socket 尝试建立 TCP 连接
            with socket.create_connection((host, port), timeout=2):
                return True
        except Exception:
            return False

    def build_ssh_command(self, host_key: str, configs: List[dict], hostname_index: int = 0) -> List[str]:
        """为特定主机的所有隧道构建合并后的 SSH 命令"""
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
        
        # 添加 SSH 参数
        for key, value in ssh_params.items():
            if isinstance(value, bool):
                cmd.extend(['-o', f'{key}=yes' if value else f'{key}=no'])
            else:
                cmd.extend(['-o', f'{key}={value}'])
        
        # 添加端口
        if 'port' in host_config:
            cmd.extend(['-p', str(host_config['port'])])
            
        # 添加身份文件
        if identity_file:
            cmd.extend(['-i', str(Path(identity_file).expanduser())])
        
        # 添加该主机下的所有转发参数 (方案 A 合并逻辑)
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
            logging.info(f'启动主机 [{host_key}] 的合并隧道: {" ".join(cmd)}')
            
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            
            # 等待一小段时间检查进程是否成功启动
            time.sleep(1.5)
            if process.poll() is None:
                return process
            else:
                stderr = process.stderr.read().decode('utf-8')
                logging.error(f'主机 [{host_key}] 隧道启动失败: {stderr}')
                return None
        except Exception as e:
            logging.error(f'启动主机 [{host_key}] 隧道时发生异常: {str(e)}')
            return None
    
    def calculate_backoff_delay(self, retry_count: int) -> int:
        """计算重试延迟时间（秒）"""
        if retry_count == 0: return 0
        elif retry_count == 1: return 5
        elif retry_count == 2: return 15
        elif retry_count == 3: return 30
        else: return min(30 * (2 ** (retry_count - 3)), 180)
    
    def _setup_signal_handlers(self) -> None:
        """设置信号处理器"""
        def signal_handler(signum, frame):
            logging.info(f'收到信号 {signum}，开始优雅退出...')
            self.shutdown()
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
    
    def shutdown(self) -> None:
        """终止所有 SSH 进程"""
        self.running = False
        for host_key, info in self.managed_tunnels.items():
            process = info.get('process')
            if process:
                logging.info(f'正在清理主机 [{host_key}] 的隧道进程')
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
        logging.info('所有隧道已清理，程序正常退出')
        sys.exit(0)
    
    def run(self) -> None:
        """主运行循环，负责监控进程状态和真实连通性"""
        # 初次启动所有主机的合并隧道
        for host_key, configs in self.grouped_configs.items():
            process = self.start_tunnel(host_key, configs)
            self.managed_tunnels[host_key] = {
                'process': process,
                'configs': configs,
                'status': 'running' if process else 'failed',
                'retry_count': 0,
                'current_hostname_index': 0,
                'last_health_check': time.time()
            }
        
        while self.running:
            for host_key, info in self.managed_tunnels.items():
                if not self.running: break
                
                process = info['process']
                # 1. 检查进程是否还在
                is_alive = process is not None and process.poll() is None
                
                # 2. 如果进程在，则每 30 秒进行一次 TCP 健康检测 (连通性检测)
                health_ok = True
                if is_alive:
                    now = time.time()
                    if now - info['last_health_check'] > 30:
                        for cfg in info['configs']:
                            if not self.check_port_health(cfg['local_bind']):
                                logging.warning(f'主机 [{host_key}] 的端口 {cfg["local_bind"]} 连通性检测失败')
                                health_ok = False
                                break
                        info['last_health_check'] = now

                # 3. 进程断开或健康检测失败，触发重连
                if not is_alive or not health_ok:
                    if not is_alive:
                        logging.warning(f'主机 [{host_key}] 的 SSH 进程已异常退出')
                    else:
                        logging.warning(f'主机 [{host_key}] 隧道僵死，正在强制重启')
                        process.terminate()
                        try: process.wait(timeout=3)
                        except: process.kill()
                    
                    info['status'] = 'reconnecting'
                    delay = self.calculate_backoff_delay(info['retry_count'])
                    if delay > 0:
                        logging.info(f'等待 {delay} 秒后为主机 [{host_key}] 尝试重连...')
                        time.sleep(delay)
                    
                    # 轮换主机 IP (故障转移)
                    info['current_hostname_index'] += 1
                    new_process = self.start_tunnel(host_key, info['configs'], info['current_hostname_index'])
                    
                    if new_process is not None:
                        info['process'] = new_process
                        info['status'] = 'running'
                        info['retry_count'] = 0
                        info['last_health_check'] = time.time()
                        logging.info(f'主机 [{host_key}] 隧道重连成功')
                    else:
                        info['process'] = None
                        info['retry_count'] += 1
                        logging.error(f'主机 [{host_key}] 第 {info["retry_count"]} 次重连尝试失败')
            
            time.sleep(1)

def main():
    if len(sys.argv) > 1:
        config_file = sys.argv[1]
        manager = TunnelManager(config_file)
    else:
        manager = TunnelManager()
    manager.run()

if __name__ == '__main__':
    main()
