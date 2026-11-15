# -*- coding: utf-8 -*-
"""
路由器监控与防过热报警模块 (RouterMonitor)
功能：
1. 异步从 RT-AC86U 路由器抓取 CPU、2.4GHz、5GHz 无线芯片温度，以及系统负荷（CPU 负载、内存、Uptime）；
2. 支持自定义检查周期、超温报警阈值（如 80°C）、连续超温周期数阈值；
3. 后台常驻守护监控，满足连续超温条件时触发置顶弹窗报警与声音提醒；
4. 点击弹窗关闭本次报警后立即重置统计计数器，直到下一次再次满足报警条件才重新触发；
5. 提供暗色高质感仪表盘，实时呈现温度状态与硬件健康度。
"""

import os
import sys
import json
import time
import subprocess
import datetime
from pathlib import Path
from typing import Dict, Any, Optional

from PyQt6 import QtWidgets, QtCore, QtGui
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QSpinBox, QDoubleSpinBox, QCheckBox, QFrame, QProgressBar,
    QGroupBox, QGridLayout, QMessageBox, QApplication
)
from PyQt6.QtGui import QColor, QFont, QIcon, QPainter, QBrush, QPen
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer


# ==============================================================================
# 配置管理类
# ==============================================================================
class RouterMonitorConfig:
    """路由器监控持久化配置类"""
    DEFAULT_CONFIG = {
        "enabled": True,
        "check_interval_sec": 30,
        "temp_threshold": 80.0,
        "overheat_consecutive_cycles": 2,
        "max_repeat_alarms": 3,
        "sound_alert": True,
        "router_ip": "192.168.50.1",
        "router_ssh_port": 1022,
        "router_ssh_user": "johnson"
    }

    @classmethod
    def get_config_file_path(cls) -> Path:
        """获取配置文件路径，兼容 PyInstaller 打包与源码运行环境"""
        if getattr(sys, 'frozen', False):
            app_root = os.path.dirname(os.path.abspath(sys.executable))
        else:
            app_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        
        cfg_dir = Path(app_root) / "data"
        try:
            cfg_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            cfg_dir = Path.home() / ".router_monitor"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            
        return cfg_dir / "router_monitor_config.json"

    @classmethod
    def load(cls) -> Dict[str, Any]:
        """读取配置"""
        cfg_file = cls.get_config_file_path()
        data = dict(cls.DEFAULT_CONFIG)
        if cfg_file.exists():
            try:
                with open(cfg_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                    if isinstance(saved, dict):
                        data.update(saved)
            except Exception as e:
                print(f"[RouterMonitorConfig] Load error: {e}")
        return data

    @classmethod
    def save(cls, config: Dict[str, Any]) -> bool:
        """保存配置"""
        cfg_file = cls.get_config_file_path()
        try:
            with open(cfg_file, "w", encoding="utf-8") as f:
                json.dump(config, f, ensure_ascii=False, indent=2)
            return True
        except Exception as e:
            print(f"[RouterMonitorConfig] Save error: {e}")
            return False


# ==============================================================================
# 数据采集器
# ==============================================================================
class RouterDataCollector:
    """RT-AC86U 路由器性能与温度数据采集器"""

    @classmethod
    def fetch_metrics(cls, router_ip="192.168.50.1", port=1022, user="johnson", timeout=8) -> Dict[str, Any]:
        """
        通过 SSH 一行命令采集所有硬件指标
        返回结构:
        {
            "success": bool,
            "cpu_temp": float,     # CPU 温度 (°C)
            "wl24_temp": float,    # 2.4G 芯片温度 (°C)
            "wl50_temp": float,    # 5.0G 芯片温度 (°C)
            "max_temp": float,     # 三者最高温度
            "uptime": str,         # 运行时间
            "load": str,           # 负载
            "mem_total_mb": int,   # 内存总量
            "mem_used_mb": int,    # 已用内存
            "mem_free_mb": int,    # 可用内存
            "mem_pct": float,      # 内存占用率 %
            "timestamp": str,      # 采集时间
            "raw_output": str,
            "error": str
        }
        """
        result = {
            "success": False,
            "cpu_temp": 0.0,
            "wl24_temp": 0.0,
            "wl50_temp": 0.0,
            "max_temp": 0.0,
            "uptime": "--",
            "load": "--",
            "mem_total_mb": 0,
            "mem_used_mb": 0,
            "mem_free_mb": 0,
            "mem_pct": 0.0,
            "timestamp": datetime.datetime.now().strftime("%H:%M:%S"),
            "raw_output": "",
            "error": ""
        }

        # 针对 AC86U (Merlin 386.x) 的极速无损单行采集脚本
        remote_script = (
            "c_temp=$(cat /sys/class/thermal/thermal_zone0/temp 2>/dev/null);"
            "w24=$(wl -i eth5 phy_tempsense 2>/dev/null | awk '{print $1}');"
            "w50=$(wl -i eth6 phy_tempsense 2>/dev/null | awk '{print $1}');"
            "up=$(uptime | sed 's/.*up \\([^,]*\\), .*/\\1/');"
            "load=$(uptime | sed 's/.*load average: //');"
            "mem=$(free -m | awk '/Mem:/{printf \"%s,%s,%s\", $2, $3, $4}');"
            "echo \"TEMP_CPU:$c_temp\";"
            "echo \"TEMP_24G:$w24\";"
            "echo \"TEMP_50G:$w50\";"
            "echo \"UPTIME:$up\";"
            "echo \"LOAD:$load\";"
            "echo \"MEM:$mem\";"
        )

        ssh_cmd = [
            r"C:\Windows\System32\OpenSSH\ssh.exe",
            "-p", str(port),
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=4",
            f"{user}@{router_ip}",
            remote_script
        ]

        try:
            proc = subprocess.run(
                ssh_cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            )
            if proc.returncode == 0:
                stdout = proc.stdout
                result["raw_output"] = stdout
                result["success"] = True

                for line in stdout.splitlines():
                    line = line.strip()
                    if line.startswith("TEMP_CPU:"):
                        val = line.split(":", 1)[1].strip()
                        if val.isdigit():
                            result["cpu_temp"] = round(float(val) / 1000.0, 1)
                    elif line.startswith("TEMP_24G:"):
                        val = line.split(":", 1)[1].strip()
                        if val.isdigit():
                            result["wl24_temp"] = float(val)
                    elif line.startswith("TEMP_50G:"):
                        val = line.split(":", 1)[1].strip()
                        if val.isdigit():
                            result["wl50_temp"] = float(val)
                    elif line.startswith("UPTIME:"):
                        result["uptime"] = line.split(":", 1)[1].strip()
                    elif line.startswith("LOAD:"):
                        result["load"] = line.split(":", 1)[1].strip()
                    elif line.startswith("MEM:"):
                        parts = line.split(":", 1)[1].strip().split(",")
                        if len(parts) >= 3 and parts[0].isdigit():
                            tot = int(parts[0])
                            usd = int(parts[1])
                            fre = int(parts[2])
                            result["mem_total_mb"] = tot
                            result["mem_used_mb"] = usd
                            result["mem_free_mb"] = fre
                            if tot > 0:
                                result["mem_pct"] = round((usd / tot) * 100.0, 1)

                result["max_temp"] = max(result["cpu_temp"], result["wl24_temp"], result["wl50_temp"])
            else:
                result["error"] = proc.stderr.strip() or f"SSH 退出码 {proc.returncode}"
        except subprocess.TimeoutExpired:
            result["error"] = "SSH 连接超时 (4秒)"
        except Exception as e:
            result["error"] = str(e)

        return result


# ==============================================================================
# 后台监控守护工作线程
# ==============================================================================
class RouterMonitorWorker(QThread):
    """常驻后台监控守护线程"""
    metrics_updated = pyqtSignal(dict)       # 每次采集更新信号
    overheat_alarm = pyqtSignal(dict)        # 触发超温报警信号
    status_msg = pyqtSignal(str)             # 状态文本信号

    def __init__(self, parent=None):
        super().__init__(parent)
        self._running = True
        self.config = RouterMonitorConfig.load()
        self.consecutive_overheat_count = 0
        self.alarm_triggered = False
        self.alarm_repeat_count = 0
        self.last_metrics: Optional[Dict[str, Any]] = None

    def update_config(self, new_config: Dict[str, Any]):
        """热更新运行参数"""
        self.config = dict(new_config)

    def reset_alarm(self):
        """
        重置报警状态：当用户点击报警弹窗上的“关闭”时调用。
        彻底归零连续超温计数器，退出报警触发态，直到下一次再次满足连续超温条件才重新报警。
        """
        self.consecutive_overheat_count = 0
        self.alarm_triggered = False
        self.alarm_repeat_count = 0
        print("[RouterMonitorWorker] Alarm reset by user. Monitoring continues...")

    def stop(self):
        """安全停止工作线程"""
        self._running = False
        self.wait(2000)

    def run(self):
        while self._running:
            if not self.config.get("enabled", True):
                time.sleep(2)
                continue

            # 采集指标
            metrics = RouterDataCollector.fetch_metrics(
                router_ip=self.config.get("router_ip", "192.168.50.1"),
                port=self.config.get("router_ssh_port", 1022),
                user=self.config.get("router_ssh_user", "johnson")
            )
            self.last_metrics = metrics
            self.metrics_updated.emit(metrics)

            if metrics.get("success", False):
                max_temp = metrics.get("max_temp", 0.0)
                threshold = float(self.config.get("temp_threshold", 80.0))
                consecutive_target = int(self.config.get("overheat_consecutive_cycles", 2))
                max_repeats = int(self.config.get("max_repeat_alarms", 3))

                # 判断是否超温
                if max_temp >= threshold:
                    self.consecutive_overheat_count += 1
                    status = f"温度偏高: {max_temp}°C (超温连续 {self.consecutive_overheat_count}/{consecutive_target} 周期)"
                    self.status_msg.emit(status)

                    # 达到连续超温周期数门槛
                    if self.consecutive_overheat_count >= consecutive_target:
                        if not self.alarm_triggered:
                            # 首次触发报警
                            self.alarm_triggered = True
                            self.alarm_repeat_count = 1
                            alarm_info = dict(metrics)
                            alarm_info["consecutive_cycles"] = self.consecutive_overheat_count
                            alarm_info["repeat_count"] = self.alarm_repeat_count
                            alarm_info["threshold"] = threshold
                            self.overheat_alarm.emit(alarm_info)
                        else:
                            # 已触发过，判断是否进行持续报警提示
                            if self.alarm_repeat_count < max_repeats:
                                self.alarm_repeat_count += 1
                                alarm_info = dict(metrics)
                                alarm_info["consecutive_cycles"] = self.consecutive_overheat_count
                                alarm_info["repeat_count"] = self.alarm_repeat_count
                                alarm_info["threshold"] = threshold
                                self.overheat_alarm.emit(alarm_info)
                else:
                    # 温度正常，自动恢复
                    if self.consecutive_overheat_count > 0:
                        self.consecutive_overheat_count = 0
                    self.status_msg.emit(f"温度正常: {max_temp}°C (低于阈值 {threshold}°C)")
            else:
                self.status_msg.emit(f"路由器连接失败: {metrics.get('error', '未知错误')}")

            # 休眠指定的周期
            interval = max(5, int(self.config.get("check_interval_sec", 30)))
            for _ in range(interval):
                if not self._running:
                    break
                time.sleep(1)


# ==============================================================================
# 超温置顶报警弹窗 (RouterOverheatAlarmDialog)
# ==============================================================================
class RouterOverheatAlarmDialog(QDialog):
    """
    超温置顶告警弹窗：
    大字号高警示风格，显示当前温度与超温次数，点击“关闭本次报警并重置”后退出并重置统计。
    """
    def __init__(self, alarm_info: Dict[str, Any], worker: RouterMonitorWorker, parent=None):
        super().__init__(parent)
        self.alarm_info = alarm_info
        self.worker = worker

        self.setWindowTitle("🔥 路由器温度过热告警！ - RT-AC86U")
        self.setFixedSize(540, 360)
        self.setWindowFlags(
            Qt.WindowType.Dialog |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.CustomizeWindowHint |
            Qt.WindowType.WindowTitleHint |
            Qt.WindowType.WindowCloseButtonHint
        )

        self._init_ui()

        # 声音提示
        if self.worker.config.get("sound_alert", True):
            QApplication.beep()

    def _init_ui(self):
        self.setStyleSheet("""
            QDialog {
                background-color: #1e1b18;
                border: 2px solid #ef4444;
                border-radius: 8px;
            }
            QLabel {
                color: #f8fafc;
                font-family: "Segoe UI", "Microsoft YaHei";
            }
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(16)

        # 顶部标题栏
        header_layout = QHBoxLayout()
        icon_lbl = QLabel("🚨")
        icon_lbl.setStyleSheet("font-size: 32px;")
        
        title_box = QVBoxLayout()
        title_lbl = QLabel("AC86U 路由器温度严重过热！")
        title_lbl.setStyleSheet("font-size: 18px; font-weight: bold; color: #f87171;")
        
        thresh = self.alarm_info.get("threshold", 80.0)
        cycles = self.alarm_info.get("consecutive_cycles", 2)
        repeats = self.alarm_info.get("repeat_count", 1)
        sub_lbl = QLabel(f"连续 {cycles} 个检测周期超过安全阈值 {thresh:.1f}°C (第 {repeats} 次提示)")
        sub_lbl.setStyleSheet("font-size: 12px; color: #cbd5e1;")
        
        title_box.addWidget(title_lbl)
        title_box.addWidget(sub_lbl)
        
        header_layout.addWidget(icon_lbl)
        header_layout.addLayout(title_box)
        header_layout.addStretch()
        layout.addLayout(header_layout)

        # 温度核心卡片
        cards_layout = QHBoxLayout()
        cards_layout.setSpacing(12)

        cpu_temp = self.alarm_info.get("cpu_temp", 0.0)
        wl24_temp = self.alarm_info.get("wl24_temp", 0.0)
        wl50_temp = self.alarm_info.get("wl50_temp", 0.0)

        def make_temp_card(name, val, is_hot):
            frame = QFrame()
            border_color = "#ef4444" if is_hot else "#334155"
            bg_color = "#2a1515" if is_hot else "#1e293b"
            frame.setStyleSheet(f"""
                QFrame {{
                    background-color: {bg_color};
                    border: 1px solid {border_color};
                    border-radius: 6px;
                    padding: 8px;
                }}
            """)
            v = QVBoxLayout(frame)
            v.setContentsMargins(6, 6, 6, 6)
            v.setSpacing(4)
            nl = QLabel(name)
            nl.setStyleSheet("font-size: 12px; color: #94a3b8;")
            nl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            vl = QLabel(f"{val:.1f}°C" if isinstance(val, float) else f"{val}°C")
            color = "#f87171" if is_hot else "#38bdf8"
            vl.setStyleSheet(f"font-size: 24px; font-weight: bold; color: {color};")
            vl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            v.addWidget(nl)
            v.addWidget(vl)
            return frame

        cards_layout.addWidget(make_temp_card("CPU 温度", cpu_temp, cpu_temp >= thresh))
        cards_layout.addWidget(make_temp_card("2.4G 芯片", wl24_temp, wl24_temp >= thresh))
        cards_layout.addWidget(make_temp_card("5.0G 芯片", wl50_temp, wl50_temp >= thresh))
        layout.addLayout(cards_layout)

        # 建议与警示
        tip_frame = QFrame()
        tip_frame.setStyleSheet("""
            QFrame {
                background-color: #27272a;
                border-left: 3px solid #f59e0b;
                border-radius: 4px;
                padding: 6px;
            }
        """)
        tip_layout = QVBoxLayout(tip_frame)
        tip_layout.setContentsMargins(8, 6, 8, 6)
        tip_text = QLabel("💡 处置建议：请及时检查路由器散热，开启智能插座散热风扇，避免设备高温降频或死机重启。")
        tip_text.setWordWrap(True)
        tip_text.setStyleSheet("font-size: 11px; color: #fbbf24;")
        tip_layout.addWidget(tip_text)
        layout.addWidget(tip_frame)

        # 底部按钮栏
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(12)

        self.btn_reset = QPushButton("🔕 关闭本次报警并重置统计")
        self.btn_reset.setStyleSheet("""
            QPushButton {
                background-color: #dc2626;
                color: white;
                font-weight: bold;
                font-size: 13px;
                padding: 10px 18px;
                border-radius: 6px;
            }
            QPushButton:hover {
                background-color: #b91c1c;
            }
            QPushButton:pressed {
                background-color: #991b1b;
            }
        """)
        self.btn_reset.clicked.connect(self._on_close_and_reset)

        self.btn_dismiss = QPushButton("稍后提醒")
        self.btn_dismiss.setStyleSheet("""
            QPushButton {
                background-color: #3f3f46;
                color: #e4e4e7;
                font-size: 12px;
                padding: 8px 14px;
                border-radius: 6px;
            }
            QPushButton:hover {
                background-color: #52525b;
            }
        """)
        self.btn_dismiss.clicked.connect(self.close)

        btn_layout.addWidget(self.btn_dismiss)
        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_reset)
        layout.addLayout(btn_layout)

    def _on_close_and_reset(self):
        """点击关闭本次报警后，重置统计，直到再次满足报警条件"""
        if self.worker:
            self.worker.reset_alarm()
        self.close()


# ==============================================================================
# 路由器监控主配置与仪表盘对话框 (RouterMonitorDialog)
# ==============================================================================
class RouterMonitorDialog(QDialog):
    """
    【路由器监控】主对话框
    实时展示 CPU、2.4G、5G 温度、系统负荷，支持在线调整并保存监控与超温报警参数。
    """
    _instance: Optional['RouterMonitorDialog'] = None

    @classmethod
    def get_instance(cls, worker: RouterMonitorWorker, parent=None) -> 'RouterMonitorDialog':
        """单例模式确保不会重复弹出多个配置窗口"""
        if cls._instance is None or not cls._instance.isVisible():
            cls._instance = RouterMonitorDialog(worker, parent)
        return cls._instance

    def __init__(self, worker: RouterMonitorWorker, parent=None):
        super().__init__(parent)
        self.worker = worker
        self.config = RouterMonitorConfig.load()

        self.setWindowTitle("🌡 路由器监控 - RT-AC86U")
        self.setMinimumSize(620, 500)
        self.resize(650, 520)

        self._init_ui()
        self._load_config_to_ui()

        # 信号连接
        if self.worker:
            self.worker.metrics_updated.connect(self._on_metrics_updated)
            self.worker.status_msg.connect(self._on_status_msg)
            # 若有已有指标，立刻呈现
            if self.worker.last_metrics:
                self._on_metrics_updated(self.worker.last_metrics)

    def _init_ui(self):
        self.setStyleSheet("""
            QDialog {
                background-color: #0f172a;
                color: #f8fafc;
                font-family: "Segoe UI", "Microsoft YaHei";
            }
            QGroupBox {
                border: 1px solid #334155;
                border-radius: 6px;
                margin-top: 12px;
                font-weight: bold;
                font-size: 13px;
                color: #93c5fd;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
            }
            QLabel {
                color: #e2e8f0;
                font-size: 12px;
            }
            QSpinBox, QDoubleSpinBox, QComboBox {
                background-color: #1e293b;
                border: 1px solid #475569;
                border-radius: 4px;
                color: #f8fafc;
                padding: 4px 8px;
                font-size: 12px;
            }
            QCheckBox {
                color: #f1f5f9;
                font-size: 12px;
                spacing: 6px;
            }
            QPushButton {
                background-color: #2563eb;
                color: white;
                border-radius: 4px;
                padding: 6px 14px;
                font-size: 12px;
                font-weight: bold;
            }
            QPushButton:hover {
                background-color: #1d4ed8;
            }
        """)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(18, 16, 18, 16)
        main_layout.setSpacing(14)

        # 1. 顶部状态横幅
        top_banner = QHBoxLayout()
        title_box = QVBoxLayout()
        title_lbl = QLabel("ASUS RT-AC86U 硬件与温度监控")
        title_lbl.setStyleSheet("font-size: 16px; font-weight: bold; color: #60a5fa;")
        self.uptime_lbl = QLabel("运行时间: 正在获取... | 固件: Merlin 386.5_2")
        self.uptime_lbl.setStyleSheet("font-size: 11px; color: #94a3b8;")
        title_box.addWidget(title_lbl)
        title_box.addWidget(self.uptime_lbl)
        
        self.btn_refresh = QPushButton("🔄 立即检测")
        self.btn_refresh.setStyleSheet("background-color: #334155; color: #38bdf8; padding: 6px 12px;")
        self.btn_refresh.clicked.connect(self._manual_refresh)

        top_banner.addLayout(title_box)
        top_banner.addStretch()
        top_banner.addWidget(self.btn_refresh)
        main_layout.addLayout(top_banner)

        # 2. 实时温度仪表卡片
        temp_group = QGroupBox("实时温度监测 (超温报警阈值联动)")
        temp_layout = QHBoxLayout(temp_group)
        temp_layout.setContentsMargins(12, 16, 12, 14)
        temp_layout.setSpacing(12)

        def create_temp_widget(title, default_val="--"):
            frame = QFrame()
            frame.setStyleSheet("""
                QFrame {
                    background-color: #1e293b;
                    border: 1px solid #334155;
                    border-radius: 6px;
                    padding: 8px;
                }
            """)
            fl = QVBoxLayout(frame)
            fl.setContentsMargins(4, 4, 4, 4)
            fl.setSpacing(2)
            tl = QLabel(title)
            tl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            tl.setStyleSheet("color: #94a3b8; font-size: 11px;")
            vl = QLabel(default_val)
            vl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            vl.setStyleSheet("color: #38bdf8; font-size: 26px; font-weight: bold;")
            fl.addWidget(tl)
            fl.addWidget(vl)
            return frame, vl

        self.f_cpu, self.lbl_cpu_temp = create_temp_widget("CPU 温度")
        self.f_24g, self.lbl_24g_temp = create_temp_widget("2.4 GHz 无线")
        self.f_50g, self.lbl_50g_temp = create_temp_widget("5.0 GHz 无线")

        temp_layout.addWidget(self.f_cpu)
        temp_layout.addWidget(self.f_24g)
        temp_layout.addWidget(self.f_50g)
        main_layout.addWidget(temp_group)

        # 3. 硬件负载卡片
        hw_group = QGroupBox("系统负荷与资源状态")
        hw_layout = QGridLayout(hw_group)
        hw_layout.setContentsMargins(12, 16, 12, 12)
        hw_layout.setHorizontalSpacing(16)
        hw_layout.setVerticalSpacing(8)

        hw_layout.addWidget(QLabel("CPU 负载:"), 0, 0)
        self.lbl_load = QLabel("--")
        self.lbl_load.setStyleSheet("font-weight: bold; color: #f1f5f9;")
        hw_layout.addWidget(self.lbl_load, 0, 1)

        hw_layout.addWidget(QLabel("内存使用率:"), 1, 0)
        mem_box = QHBoxLayout()
        self.mem_bar = QProgressBar()
        self.mem_bar.setRange(0, 100)
        self.mem_bar.setValue(0)
        self.mem_bar.setTextVisible(True)
        self.mem_bar.setStyleSheet("""
            QProgressBar {
                background-color: #1e293b;
                border: 1px solid #475569;
                border-radius: 3px;
                text-align: center;
                color: white;
                height: 16px;
            }
            QProgressBar::chunk {
                background-color: #3b82f6;
            }
        """)
        self.lbl_mem_detail = QLabel("-- / -- MB")
        self.lbl_mem_detail.setStyleSheet("color: #94a3b8; font-size: 11px;")
        mem_box.addWidget(self.mem_bar)
        mem_box.addWidget(self.lbl_mem_detail)
        hw_layout.addLayout(mem_box, 1, 1)
        main_layout.addWidget(hw_group)

        # 4. 监控与超温报警配置
        cfg_group = QGroupBox("监控与防过热报警设置")
        cfg_layout = QGridLayout(cfg_group)
        cfg_layout.setContentsMargins(14, 16, 14, 14)
        cfg_layout.setHorizontalSpacing(16)
        cfg_layout.setVerticalSpacing(10)

        # 启用开关
        self.chk_enabled = QCheckBox("启用常驻后台温度监控与自动报警")
        cfg_layout.addWidget(self.chk_enabled, 0, 0, 1, 2)

        # 报警温度
        cfg_layout.addWidget(QLabel("报警触发温度 (°C):"), 1, 0)
        self.spn_threshold = QDoubleSpinBox()
        self.spn_threshold.setRange(50.0, 105.0)
        self.spn_threshold.setSingleStep(1.0)
        self.spn_threshold.setValue(80.0)
        self.spn_threshold.setSuffix(" °C")
        cfg_layout.addWidget(self.spn_threshold, 1, 1)

        # 连续超温周期数
        cfg_layout.addWidget(QLabel("连续超温周期阈值:"), 2, 0)
        self.cbo_consecutive = QComboBox()
        self.cbo_consecutive.addItems(["1 个检测周期 (即刻)", "2 个检测周期 (推荐, 防毛刺)", "3 个检测周期", "5 个检测周期"])
        cfg_layout.addWidget(self.cbo_consecutive, 2, 1)

        # 检测周期
        cfg_layout.addWidget(QLabel("温度检测间隔:"), 3, 0)
        self.cbo_interval = QComboBox()
        self.cbo_interval.addItems(["15 秒 (高频密集)", "30 秒 (推荐平衡)", "60 秒 (低频节能)", "120 秒"])
        cfg_layout.addWidget(self.cbo_interval, 3, 1)

        # 声音提醒
        self.chk_sound = QCheckBox("超温弹窗时伴随系统蜂鸣音提醒")
        cfg_layout.addWidget(self.chk_sound, 4, 0, 1, 2)
        main_layout.addWidget(cfg_group)

        # 底部操作栏
        bottom_layout = QHBoxLayout()
        self.lbl_status = QLabel("状态: 就绪")
        self.lbl_status.setStyleSheet("color: #64748b; font-size: 11px;")

        self.btn_test_alarm = QPushButton("🔔 测试报警弹窗")
        self.btn_test_alarm.setStyleSheet("background-color: #475569; color: #f1f5f9; padding: 6px 12px;")
        self.btn_test_alarm.clicked.connect(self._test_alarm)

        self.btn_save = QPushButton("💾 保存并应用设置")
        self.btn_save.setStyleSheet("background-color: #16a34a; color: white; padding: 6px 16px;")
        self.btn_save.clicked.connect(self._save_config)

        bottom_layout.addWidget(self.lbl_status)
        bottom_layout.addStretch()
        bottom_layout.addWidget(self.btn_test_alarm)
        bottom_layout.addWidget(self.btn_save)
        main_layout.addLayout(bottom_layout)

    def _load_config_to_ui(self):
        """将配置填入 UI"""
        self.chk_enabled.setChecked(self.config.get("enabled", True))
        self.spn_threshold.setValue(float(self.config.get("temp_threshold", 80.0)))
        
        # 周期对应
        consec = self.config.get("overheat_consecutive_cycles", 2)
        consec_idx_map = {1: 0, 2: 1, 3: 2, 5: 3}
        self.cbo_consecutive.setCurrentIndex(consec_idx_map.get(consec, 1))

        # 间隔对应
        interval = self.config.get("check_interval_sec", 30)
        interval_idx_map = {15: 0, 30: 1, 60: 2, 120: 3}
        self.cbo_interval.setCurrentIndex(interval_idx_map.get(interval, 1))

        self.chk_sound.setChecked(self.config.get("sound_alert", True))

    def _save_config(self):
        """保存并通知 Worker 热生效"""
        consec_val_map = {0: 1, 1: 2, 2: 3, 3: 5}
        interval_val_map = {0: 15, 1: 30, 2: 60, 3: 120}

        self.config["enabled"] = self.chk_enabled.isChecked()
        self.config["temp_threshold"] = float(self.spn_threshold.value())
        self.config["overheat_consecutive_cycles"] = consec_val_map.get(self.cbo_consecutive.currentIndex(), 2)
        self.config["check_interval_sec"] = interval_val_map.get(self.cbo_interval.currentIndex(), 30)
        self.config["sound_alert"] = self.chk_sound.isChecked()

        if RouterMonitorConfig.save(self.config):
            if self.worker:
                self.worker.update_config(self.config)
            QMessageBox.information(self, "成功", "路由器监控配置已成功保存并立即生效！")
        else:
            QMessageBox.warning(self, "错误", "配置文件保存失败，请检查写入权限。")

    def _manual_refresh(self):
        """手动单次触发刷新"""
        self.lbl_status.setText("状态: 正在采集路由器数据...")
        metrics = RouterDataCollector.fetch_metrics(
            router_ip=self.config.get("router_ip", "192.168.50.1"),
            port=self.config.get("router_ssh_port", 1022),
            user=self.config.get("router_ssh_user", "johnson")
        )
        self._on_metrics_updated(metrics)

    def _test_alarm(self):
        """测试报警弹窗效果"""
        simulated_info = {
            "success": True,
            "cpu_temp": 88.5,
            "wl24_temp": 58.0,
            "wl50_temp": 76.0,
            "max_temp": 88.5,
            "threshold": float(self.spn_threshold.value()),
            "consecutive_cycles": 2,
            "repeat_count": 1
        }
        dlg = RouterOverheatAlarmDialog(simulated_info, self.worker, self)
        dlg.exec()

    def _on_metrics_updated(self, metrics: Dict[str, Any]):
        """异步更新界面呈现"""
        if not metrics.get("success", False):
            self.lbl_status.setText(f"状态: 采集失败 - {metrics.get('error', '未知错误')}")
            return

        thresh = float(self.spn_threshold.value())

        def update_card(frame, lbl, val):
            is_hot = val >= thresh
            lbl.setText(f"{val:.1f}°C" if isinstance(val, float) else f"{val}°C")
            color = "#f87171" if is_hot else ("#facc15" if val >= (thresh - 5) else "#38bdf8")
            lbl.setStyleSheet(f"font-size: 26px; font-weight: bold; color: {color};")
            border = "#ef4444" if is_hot else "#334155"
            bg = "#2a1515" if is_hot else "#1e293b"
            frame.setStyleSheet(f"QFrame {{ background-color: {bg}; border: 1px solid {border}; border-radius: 6px; padding: 8px; }}")

        update_card(self.f_cpu, self.lbl_cpu_temp, metrics.get("cpu_temp", 0.0))
        update_card(self.f_24g, self.lbl_24g_temp, metrics.get("wl24_temp", 0.0))
        update_card(self.f_50g, self.lbl_50g_temp, metrics.get("wl50_temp", 0.0))

        # 硬件状态
        self.uptime_lbl.setText(f"开机时间: {metrics.get('uptime', '--')} | 采集时间: {metrics.get('timestamp', '--')}")
        self.lbl_load.setText(metrics.get("load", "--"))
        pct = metrics.get("mem_pct", 0.0)
        self.mem_bar.setValue(int(pct))
        usd = metrics.get("mem_used_mb", 0)
        tot = metrics.get("mem_total_mb", 0)
        self.lbl_mem_detail.setText(f"{usd} / {tot} MB ({pct}%)")

        self.lbl_status.setText(f"状态: 采样正常 ({metrics.get('timestamp')})，最高温 {metrics.get('max_temp', 0):.1f}°C")

    def _on_status_msg(self, msg: str):
        self.lbl_status.setText(f"状态: {msg}")
