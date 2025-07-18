#!/usr/bin/env python3

import yaml
import subprocess
import signal
import sys
import time
import logging
import os
from logging.handlers import TimedRotatingFileHandler
from typing import Dict, List, Optional
from pathlib import Path

def setup_logging(config: dict) -> None:
    """根据配置设置日志记录"""
    log_config = config.get('logging', {})
    log_file_path = log_config.get('log_file_path', 'tunnel_manager.log')
    backup_count = log_config.get('backup_count', 3)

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
            script_dir = Path(__file__).parent
            self.config_path = script_dir / 'config.yaml'
        else:
            self.config_path = Path(config_path)
        self.managed_tunnels: Dict[str, dict] = {}
        self.running = True
        self.config = self.load_config()
        setup_logging(self.config)
        self._setup_signal_handlers()
    
    def load_config(self) -> dict:
        """加载并验证配置文件"""
        try:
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
            
            logging.info(f'成功加载配置文件: {self.config_path}')
            return config
        except Exception as e:
            logging.error(f'加载配置文件失败: {str(e)}')
            sys.exit(1)
    
    def build_ssh_command(self, tunnel_config: dict, hostname_index: int = 0) -> List[str]:
        """根据隧道配置构建 SSH 命令"""
        host_config = self.hosts_config[tunnel_config['host']]
        
        # 合并 SSH 选项，主机配置优先级高于全局配置
        ssh_params = self.ssh_options.copy()
        ssh_params.update({k: v for k, v in host_config.items()
                          if k not in ['hostname', 'user', 'port']})
        
        # 构建基本 SSH 命令
        ssh_command = ssh_params.pop('ssh_command_path', 'ssh')
        cmd = [ssh_command]
        
        # 添加 SSH 参数
        for key, value in ssh_params.items():
            if isinstance(value, bool):
                cmd.extend([f'-o', f'{key}=yes' if value else f'{key}=no'])
            else:
                cmd.extend([f'-o', f'{key}={value}'])
        
        # 添加端口
        if 'port' in host_config:
            cmd.extend(['-p', str(host_config['port'])])
        
        # 添加身份文件
        if 'IdentityFile' in host_config:
            cmd.extend(['-i', str(Path(host_config['IdentityFile']).expanduser())])
        
        # 根据隧道类型添加转发参数
        if tunnel_config['type'] == 'local':
            cmd.extend(['-L', f"{tunnel_config['local_bind']}:{tunnel_config['remote_bind']}"])
        elif tunnel_config['type'] == 'remote':
            cmd.extend(['-R', f"{tunnel_config['remote_bind']}:{tunnel_config['local_bind']}"])
        elif tunnel_config['type'] == 'dynamic':
            cmd.extend(['-D', tunnel_config['local_bind']])
        
        # 添加目标主机
        hostnames = host_config['hostname']
        current_hostname = hostnames[hostname_index % len(hostnames)]
        cmd.append(f"{host_config['user']}@{current_hostname}")
        
        # 添加 -N -T 标志（不执行远程命令，不分配伪终端）
        cmd.extend(['-N', '-T'])
        
        return cmd
    
    def start_tunnel(self, tunnel_config: dict, hostname_index: int = 0) -> Optional[subprocess.Popen]:
        """启动单个 SSH 隧道"""
        try:
            cmd = self.build_ssh_command(tunnel_config, hostname_index)
            logging.info(f'启动隧道: {" ".join(cmd)}')
            
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            
            # 等待一小段时间检查进程是否成功启动
            time.sleep(1)
            if process.poll() is None:
                return process
            else:
                stderr = process.stderr.read().decode('utf-8')
                logging.error(f'隧道启动失败: {stderr}')
                return None
        except Exception as e:
            logging.error(f'启动隧道时发生错误: {str(e)}')
            return None
    
    def calculate_backoff_delay(self, retry_count: int) -> int:
        """计算重试延迟时间（秒）"""
        if retry_count == 0:
            return 0
        elif retry_count == 1:
            return 5
        elif retry_count == 2:
            return 15
        elif retry_count == 3:
            return 30
        else:
            # 使用指数退避策略，但最大不超过180秒
            return min(30 * (2 ** (retry_count - 3)), 180)
    
    def _setup_signal_handlers(self) -> None:
        """设置信号处理器"""
        def signal_handler(signum, frame):
            logging.info(f'收到信号 {signum}，开始优雅退出...')
            self.shutdown()
        
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
    
    def shutdown(self) -> None:
        """优雅退出，终止所有隧道"""
        self.running = False
        for tunnel_id, tunnel_info in self.managed_tunnels.items():
            if 'process' in tunnel_info and tunnel_info['process'] is not None:
                process = tunnel_info['process']
                logging.info(f'正在终止隧道 {tunnel_id}')
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    logging.warning(f'隧道 {tunnel_id} 未能在5秒内终止，强制结束')
                    process.kill()
        
        logging.info('所有隧道已终止，退出程序')
        sys.exit(0)
    
    def run(self) -> None:
        """主运行循环"""
        # 初始化所有隧道
        for index, tunnel_config in enumerate(self.tunnels_config):
            tunnel_id = f"tunnel_{index}"
            process = self.start_tunnel(tunnel_config)
            
            self.managed_tunnels[tunnel_id] = {
                'process': process,
                'config': tunnel_config,
                'status': 'running' if process else 'failed',
                'retry_count': 0,
                'current_hostname_index': 0
            }
        
        # 监控和重连循环
        while self.running:
            for tunnel_id, tunnel_info in self.managed_tunnels.items():
                if not self.running:
                    break
                
                process = tunnel_info['process']
                if process is None or process.poll() is not None:
                    # 隧道已断开
                    logging.warning(f'隧道 {tunnel_id} 已断开，准备重连')
                    tunnel_info['status'] = 'reconnecting'
                    
                    # 计算重试延迟
                    delay = self.calculate_backoff_delay(tunnel_info['retry_count'])
                    if delay > 0:
                        logging.info(f'等待 {delay} 秒后重试...')
                        time.sleep(delay)
                    
                    # 尝试使用下一个主机名
                    tunnel_info['current_hostname_index'] += 1
                    
                    # 重新启动隧道
                    new_process = self.start_tunnel(
                        tunnel_info['config'],
                        tunnel_info['current_hostname_index']
                    )
                    
                    if new_process is not None:
                        tunnel_info['process'] = new_process
                        tunnel_info['status'] = 'running'
                        tunnel_info['retry_count'] = 0
                        logging.info(f'隧道 {tunnel_id} 重连成功')
                    else:
                        tunnel_info['retry_count'] += 1
                        logging.error(f'隧道 {tunnel_id} 重连失败，这是第 {tunnel_info["retry_count"]} 次重试')
            
            # 短暂休眠以避免 CPU 占用过高
            time.sleep(1)

def main():
    # 允许通过命令行参数指定配置文件路径，主要用于测试或特殊场景
    if len(sys.argv) > 1:
        config_file = sys.argv[1]
        manager = TunnelManager(config_file)
    else:
        manager = TunnelManager()
    manager.run()

if __name__ == '__main__':
    main()