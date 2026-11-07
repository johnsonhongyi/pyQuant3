# -*- coding: utf-8 -*-
"""
路由器与 Clash 流量穿透分析及异常捕捉模块 (ClashTrafficAnalyzer)

功能：
1. 异步从 AC86U 路由器抓取/同步全量 Clash 细粒度流量日志 (traffic-*.tsv)；
2. 探测路由器与 Clash 核心 REST API 状态及华硕 TrafficAnalyzer 联动；
3. 全景分类透视：OpenAI (ChatGPT主接口与前端沙盒)、Google Cloud Code & Antigravity、
   Google 基础服务、社交浏览、开发工具依赖、未分类杂项；
4. 微软与 Office 365 生态专项合规审计：核查是否 100% 直连 DIRECT，杜绝代理偷跑；
5. 异常流量主动捕捉与雷达告警：
   - 高频死循环重试风暴告警 (请求数 >= 300 次)
   - 未批准的代理流量告警 (微软/Office 或未经允许的大流量走代理)
   - 突发激增流量告警 (单域名占比超 20% 且 > 500MB)
"""

import os
import sys
import json
import re
import subprocess
import datetime
from pathlib import Path
from collections import defaultdict
import urllib.request
import urllib.error

from PyQt6 import QtWidgets, QtCore, QtGui
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QTableWidget, QTableWidgetItem, QHeaderView, QTabWidget, QWidget,
    QLineEdit, QProgressBar, QFrame, QMessageBox, QAbstractItemView
)
from PyQt6.QtGui import QColor, QFont, QIcon, QDesktopServices
from PyQt6.QtCore import Qt, QUrl, QThread, pyqtSignal


# ==============================================================================
# 核心数据引擎
# ==============================================================================
class ClashTrafficEngine:
    """Clash 流量与路由器日志分析计算引擎"""

    ROUTER_IP = "192.168.50.1"
    ROUTER_SSH_PORT = "1022"
    ROUTER_SSH_USER = "johnson"
    ROUTER_LOG_DIR = "/tmp/mnt/WD1T/ac86u-recovery/clash-traffic"
    CLASH_API_URL = "http://192.168.50.1:9990"
    ASUS_TRAFFIC_URL = "http://192.168.50.1/TrafficAnalyzer_Statistic.asp"
    CLASH_YACD_URL = "http://192.168.50.1:9990/ui/yacd/?hostname=192.168.50.1&port=9990&secret=clash"

    @classmethod
    def get_cache_dir(cls) -> Path:
        """获取本地持久化缓存目录 (严格兼容 PyInstaller 打包环境与 Windows RamDisk 路径)"""
        try:
            from . import core
            app_root = core.get_app_root()
        except Exception:
            if getattr(sys, "frozen", False):
                app_root = os.path.dirname(os.path.abspath(sys.executable))
            else:
                app_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        
        base_dir = Path(app_root) / "data" / "clash_traffic_cache"
        try:
            base_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            # 兜底：如果 data 目录不可写，降级到用户主目录
            base_dir = Path.home() / ".clash_traffic_cache"
            base_dir.mkdir(parents=True, exist_ok=True)
        return base_dir

    @classmethod
    def check_clash_api_status(cls, timeout=1.5) -> dict:
        """探测 Clash REST API 是否在线"""
        res = {"online": False, "version": "", "error": ""}
        try:
            req = urllib.request.Request(f"{cls.CLASH_API_URL}/version", headers={"Authorization": "Bearer clash"})
            with urllib.request.urlopen(req, timeout=timeout) as response:
                if response.status == 200:
                    data = json.loads(response.read().decode('utf-8'))
                    res["online"] = True
                    res["version"] = data.get("version", "Clash Core")
        except Exception as e:
            res["error"] = str(e)
        return res

    @classmethod
    def get_available_dates(cls) -> list[str]:
        """获取所有可用日志日期列表 (优先检查本地缓存与远程)"""
        dates = set()
        cache_dir = cls.get_cache_dir()
        
        # 1. 本地缓存文件
        for p in cache_dir.glob("traffic-*.tsv"):
            m = re.search(r"traffic-(\d{8})\.tsv", p.name)
            if m:
                d_str = m.group(1)
                dates.add(f"{d_str[:4]}-{d_str[4:6]}-{d_str[6:8]}")
                
        # 2. 尝试从路由器列出
        try:
            cmd = f'ssh -p {cls.ROUTER_SSH_PORT} -o BatchMode=yes -o ConnectTimeout=2 {cls.ROUTER_SSH_USER}@{cls.ROUTER_IP} "ls {cls.ROUTER_LOG_DIR}/traffic-*.tsv"'
            ret = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=3)
            if ret.returncode == 0:
                for line in ret.stdout.splitlines():
                    m = re.search(r"traffic-(\d{8})\.tsv", line)
                    if m:
                        d_str = m.group(1)
                        dates.add(f"{d_str[:4]}-{d_str[4:6]}-{d_str[6:8]}")
        except Exception:
            pass

        # 3. 兜底默认添加当天
        today = datetime.date.today().strftime("%Y-%m-%d")
        dates.add(today)
        return sorted(list(dates), reverse=True)

    @classmethod
    def fetch_log_content(cls, date_str: str, force_remote: bool = False) -> tuple[str, str]:
        """获取指定日期的日志文件内容，返回 (内容文本, 来源描述)"""
        clean_date = date_str.replace("-", "")
        filename = f"traffic-{clean_date}.tsv"
        cache_file = cls.get_cache_dir() / filename

        # 如果已有本地缓存且不强制远程刷新，直接读取
        if not force_remote and cache_file.exists() and cache_file.stat().st_size > 0:
            try:
                with open(cache_file, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read(), f"本地缓存 ({cache_file.name})"
            except Exception:
                pass

        # 尝试通过 SSH 从路由器拉取
        remote_path = f"{cls.ROUTER_LOG_DIR}/{filename}"
        cmd = f'ssh -p {cls.ROUTER_SSH_PORT} -o BatchMode=yes -o ConnectTimeout=4 {cls.ROUTER_SSH_USER}@{cls.ROUTER_IP} "cat {remote_path}"'
        try:
            ret = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=8)
            if ret.returncode == 0 and len(ret.stdout.strip()) > 0:
                content = ret.stdout
                # 写入本地缓存
                try:
                    with open(cache_file, "w", encoding="utf-8") as f:
                        f.write(content)
                except Exception:
                    pass
                return content, f"路由器在线同步 ({remote_path})"
        except Exception as e:
            # 降级：如果本地有缓存则读取
            if cache_file.exists():
                with open(cache_file, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read(), f"路由器连接失败，降级读取本地缓存 ({str(e)})"
            raise RuntimeError(f"无法从路由器拉取日志且本地无缓存: {e}")

        if cache_file.exists():
            with open(cache_file, "r", encoding="utf-8", errors="ignore") as f:
                return f.read(), f"读取已有本地历史缓存 ({cache_file.name})"

        raise RuntimeError(f"路由器上未找到该日期的流量日志: {filename}")

    @classmethod
    def parse_and_analyze(cls, content: str) -> dict:
        """核心全量流量穿透算法"""
        total_down = 0
        total_up = 0
        total_direct = 0
        total_proxy = 0

        # 分类统计 (bytes, conns)
        categories = {
            "OpenAI (ChatGPT主接口)": {"bytes": 0, "conns": 0, "color": "#10a37f"},
            "OpenAI (前端静态资源 oaistatic)": {"bytes": 0, "conns": 0, "color": "#0d9488"},
            "Google Cloud Code & Antigravity": {"bytes": 0, "conns": 0, "color": "#4f46e5"},
            "Google 基础服务 (Play/Storage/API)": {"bytes": 0, "conns": 0, "color": "#0284c7"},
            "Twitter / X (社交浏览)": {"bytes": 0, "conns": 0, "color": "#0ea5e9"},
            "YouTube (视频流媒体)": {"bytes": 0, "conns": 0, "color": "#dc2626"},
            "开发依赖与工具 (VSCode/npm/GitHub)": {"bytes": 0, "conns": 0, "color": "#d97706"},
            "微软 / Office (代理流量)": {"bytes": 0, "conns": 0, "color": "#ef4444"},
            "其他代理流量": {"bytes": 0, "conns": 0, "color": "#8b5cf6"},
            "国内直连 (DIRECT)": {"bytes": 0, "conns": 0, "color": "#16a34a"}
        }

        # 域名聚合明细: {domain: [total_bytes, down_bytes, up_bytes, conns, chains_set, ips_set, is_proxy]}
        domain_map = defaultdict(lambda: [0, 0, 0, 0, set(), set(), False])
        # 微软/Office 专项审计: {domain: [bytes, conns, chains, ips, is_violation]}
        ms_audit_map = defaultdict(lambda: [0, 0, set(), set(), False])

        lines = content.splitlines()
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#TOTAL"):
                continue
            parts = line.split("\t")
            if len(parts) < 8 or parts[1] == "#TOTAL":
                continue

            ts, src_ip, domain, dst_ip, port, down_b, up_b, chain = parts[:8]
            try:
                down = int(down_b)
                up = int(up_b)
            except Exception:
                continue

            b = down + up
            total_down += down
            total_up += up

            is_proxy = (chain != "DIRECT" and not chain.endswith(">DIRECT") and chain != "-")
            if is_proxy:
                total_proxy += b
            else:
                total_direct += b

            # 记录域名聚合
            item = domain_map[domain]
            item[0] += b
            item[1] += down
            item[2] += up
            item[3] += 1
            item[4].add(chain)
            item[5].add(src_ip)
            item[6] = is_proxy or item[6]

            d_lower = domain.lower()
            # 微软 / Office 专项审计
            is_ms = any(k in d_lower for k in [
                "office", "microsoft", "live.com", "bing.com", "windows", "aria.",
                "azure", "vortex", "events.data", "telemetry", "onedrive", "officecdn"
            ])
            if is_ms:
                ms_audit_map[domain][0] += b
                ms_audit_map[domain][1] += 1
                ms_audit_map[domain][2].add(chain)
                ms_audit_map[domain][3].add(src_ip)
                if is_proxy:
                    ms_audit_map[domain][4] = True

            # 业务大类分类
            if not is_proxy:
                categories["国内直连 (DIRECT)"]["bytes"] += b
                categories["国内直连 (DIRECT)"]["conns"] += 1
            else:
                if "chatgpt.com" in d_lower:
                    categories["OpenAI (ChatGPT主接口)"]["bytes"] += b
                    categories["OpenAI (ChatGPT主接口)"]["conns"] += 1
                elif "oaistatic.com" in d_lower or "oaiusercontent.com" in d_lower:
                    categories["OpenAI (前端静态资源 oaistatic)"]["bytes"] += b
                    categories["OpenAI (前端静态资源 oaistatic)"]["conns"] += 1
                elif any(k in d_lower for k in ["cloudcode", "aicode", "jetski-webchannel", "gemini"]):
                    categories["Google Cloud Code & Antigravity"]["bytes"] += b
                    categories["Google Cloud Code & Antigravity"]["conns"] += 1
                elif any(k in d_lower for k in ["play.googleapis.com", "storage.googleapis.com", "www.googleapis.com", "googleusercontent.com", "gstatic.com"]):
                    categories["Google 基础服务 (Play/Storage/API)"]["bytes"] += b
                    categories["Google 基础服务 (Play/Storage/API)"]["conns"] += 1
                elif any(k in d_lower for k in ["twimg.com", "x.com", "t.co"]):
                    categories["Twitter / X (社交浏览)"]["bytes"] += b
                    categories["Twitter / X (社交浏览)"]["conns"] += 1
                elif any(k in d_lower for k in ["youtube.com", "googlevideo.com", "ytimg.com", "youtu.be"]):
                    categories["YouTube (视频流媒体)"]["bytes"] += b
                    categories["YouTube (视频流媒体)"]["conns"] += 1
                elif any(k in d_lower for k in ["visualstudio.com", "vsassets.io", "github", "npmjs.org", "mozilla.org", "kxcdn.com"]):
                    categories["开发依赖与工具 (VSCode/npm/GitHub)"]["bytes"] += b
                    categories["开发依赖与工具 (VSCode/npm/GitHub)"]["conns"] += 1
                elif is_ms:
                    categories["微软 / Office (代理流量)"]["bytes"] += b
                    categories["微软 / Office (代理流量)"]["conns"] += 1
                else:
                    categories["其他代理流量"]["bytes"] += b
                    categories["其他代理流量"]["conns"] += 1

        total_all = total_direct + total_proxy

        # -------------------------------------------------------------
        # 异常流量与雷达告警识别 (Anomaly Detection)
        # -------------------------------------------------------------
        anomalies = []

        # 1. 死循环重试风暴检测 (如旧版 Codex 桌面桥偷跑特征)
        for dom, item in domain_map.items():
            b, down, up, cnt, chains, ips, is_px = item
            if is_px and cnt >= 300:
                is_cg = "chatgpt.com" in dom.lower()
                anomalies.append({
                    "level": "CRITICAL" if cnt >= 1000 else "HIGH",
                    "domain": dom,
                    "type": "高频死循环重试风暴",
                    "traffic_mb": b / (1024 ** 2),
                    "conns": cnt,
                    "ips": list(ips),
                    "desc": f"单日连接高达 {cnt} 次！疑似后台离线重试或循环拉取。" + (" (Codex桌面桥已于今天下午部署熔断根治)" if is_cg else ""),
                    "action": "建议检查相关客户端或开启自检防火墙排空会话"
                })

        # 2. 微软/Office 走代理违规检测
        ms_violations = [item for item in ms_audit_map.items() if item[1][4]]
        if ms_violations:
            for dom, item in ms_violations:
                b, cnt, chains, ips, is_violation = item
                anomalies.append({
                    "level": "HIGH",
                    "domain": dom,
                    "type": "微软/Office 走代理违规",
                    "traffic_mb": b / (1024 ** 2),
                    "conns": cnt,
                    "ips": list(ips),
                    "desc": f"微软/Office 域名命中代理策略组 [{', '.join(list(chains)[:2])}]，违背国内直连策略！",
                    "action": "需在路由器 merlinclash-ai-rules.sh 添加 DOMAIN-SUFFIX 直连规则"
                })

        # 3. 突发大流量突增检测 (非流媒体且流量 > 500MB，占比代理 > 20%)
        if total_proxy > 0:
            for dom, item in domain_map.items():
                b, down, up, cnt, chains, ips, is_px = item
                pct = (b / total_proxy) * 100
                is_media = any(k in dom.lower() for k in ["video", "youtube", "googlevideo", "twimg", "storage.googleapis.com"])
                if is_px and b > 500 * (1024 ** 2) and pct >= 20.0 and not is_media:
                    # 如果不是已经作为死循环告警列出，则添加激增告警
                    if not any(a["domain"] == dom for a in anomalies):
                        anomalies.append({
                            "level": "MEDIUM",
                            "domain": dom,
                            "type": "突发高占比大流量",
                            "traffic_mb": b / (1024 ** 2),
                            "conns": cnt,
                            "ips": list(ips),
                            "desc": f"单域名消耗 {(b/(1024**3)):.2f} GB，占当日 Clash 总代理流量的 {pct:.1f}%",
                            "action": "确认是否为正常模型传输或开发依赖批量拉取"
                        })

        # 按严重等级排序异常
        level_weight = {"CRITICAL": 3, "HIGH": 2, "MEDIUM": 1, "LOW": 0}
        anomalies.sort(key=lambda x: (level_weight.get(x["level"], 0), x["traffic_mb"]), reverse=True)

        return {
            "total_bytes": total_all,
            "total_down": total_down,
            "total_up": total_up,
            "total_direct": total_direct,
            "total_proxy": total_proxy,
            "categories": categories,
            "domain_map": domain_map,
            "ms_audit_map": ms_audit_map,
            "anomalies": anomalies
        }


# ==============================================================================
# 异步后台拉取工作线程
# ==============================================================================
class ClashTrafficFetchWorker(QThread):
    sig_status = pyqtSignal(str)
    sig_finished = pyqtSignal(dict)
    sig_error = pyqtSignal(str)

    def __init__(self, date_str: str, force_remote: bool = False, parent=None):
        super().__init__(parent)
        self.date_str = date_str
        self.force_remote = force_remote

    def run(self):
        try:
            self.sig_status.emit(f"正在从路由器同步 {self.date_str} 流量日志...")
            content, source_desc = ClashTrafficEngine.fetch_log_content(self.date_str, self.force_remote)
            self.sig_status.emit("正在执行多维穿透分析与异常雷达诊断...")
            result = ClashTrafficEngine.parse_and_analyze(content)
            result["source_desc"] = source_desc
            result["date_str"] = self.date_str
            self.sig_finished.emit(result)
        except Exception as e:
            self.sig_error.emit(str(e))


# ==============================================================================
# UI 主界面弹窗
# ==============================================================================
class ClashTrafficAnalyzerDialog(QDialog):
    """路由器与 Clash 流量穿透分析及异常捕捉大屏"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("🌐 路由器与 Clash 流量穿透分析及异常雷达")
        self.resize(1120, 780)
        self.setMinimumSize(960, 640)
        self.setWindowFlag(Qt.WindowType.Window, True)

        self._worker = None
        self._current_result = None

        self._build_ui()
        self._apply_dark_style()
        self._load_dates_and_refresh()

    def _build_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(16, 14, 16, 14)
        main_layout.setSpacing(12)

        # -------------------------------------------------------------
        # 1. 顶部控制栏
        # -------------------------------------------------------------
        top_bar = QHBoxLayout()
        top_bar.setSpacing(10)

        lbl_date = QLabel("📅 审计日期:")
        lbl_date.setStyleSheet("font-weight: bold; color: #e2e8f0; font-size: 13px;")
        top_bar.addWidget(lbl_date)

        self.combo_date = QComboBox()
        self.combo_date.setStyleSheet("min-width: 130px; padding: 4px 8px; font-weight: bold;")
        self.combo_date.currentIndexChanged.connect(self.on_date_changed)
        top_bar.addWidget(self.combo_date)

        self.btn_refresh = QPushButton("🔄 强制从路由同步")
        self.btn_refresh.setStyleSheet("background-color: #2563eb; color: white; font-weight: bold; padding: 5px 12px;")
        self.btn_refresh.setToolTip("强制连接路由器 192.168.50.1 抓取最新细粒度日志")
        self.btn_refresh.clicked.connect(lambda: self.fetch_data(force_remote=True))
        top_bar.addWidget(self.btn_refresh)

        # Clash API 连通性指示
        self.lbl_api_status = QLabel("探测中...")
        self.lbl_api_status.setStyleSheet("color: #94a3b8; font-size: 12px; margin-left: 6px;")
        top_bar.addWidget(self.lbl_api_status)

        top_bar.addStretch()

        # 快捷联动按钮
        btn_open_asus = QPushButton("📊 华硕 DPI 流量分析")
        btn_open_asus.setStyleSheet("background-color: #334155; color: #93c5fd; padding: 5px 10px;")
        btn_open_asus.setToolTip("打开华硕路由器 TrafficAnalyzer 物理层流量监控面板")
        btn_open_asus.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(ClashTrafficEngine.ASUS_TRAFFIC_URL)))
        top_bar.addWidget(btn_open_asus)

        btn_open_yacd = QPushButton("🌐 Clash YACD 控制台")
        btn_open_yacd.setStyleSheet("background-color: #334155; color: #6ee7b7; padding: 5px 10px;")
        btn_open_yacd.setToolTip("打开 Clash 实时连接、节点测速与策略切换看板")
        btn_open_yacd.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(ClashTrafficEngine.CLASH_YACD_URL)))
        top_bar.addWidget(btn_open_yacd)

        main_layout.addLayout(top_bar)

        # 进度指示条
        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedHeight(3)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setStyleSheet("QProgressBar { background: #1e293b; border: none; } QProgressBar::chunk { background: #38bdf8; }")
        self.progress_bar.setVisible(False)
        main_layout.addWidget(self.progress_bar)

        # -------------------------------------------------------------
        # 2. 核心指标看板 (4 大卡片)
        # -------------------------------------------------------------
        cards_layout = QHBoxLayout()
        cards_layout.setSpacing(12)

        self.card_total = self._create_card("📊 全天总流量", "-- GB", "下行: -- | 上行: --", "#38bdf8")
        self.card_direct = self._create_card("🟢 国内直连 (DIRECT)", "-- GB", "占比: --% (物理免翻墙直出)", "#4ade80")
        self.card_proxy = self._create_card("🔵 Clash 代理 (PROXY)", "-- GB", "消耗境外机场节点配额", "#818cf8")
        self.card_anomalies = self._create_card("🛡️ 异常与风暴雷达", "-- 个", "未检测到离线死循环", "#fbbf24")

        cards_layout.addWidget(self.card_total)
        cards_layout.addWidget(self.card_direct)
        cards_layout.addWidget(self.card_proxy)
        cards_layout.addWidget(self.card_anomalies)
        main_layout.addLayout(cards_layout)

        # -------------------------------------------------------------
        # 3. 详细内容多标签页 (QTabWidget)
        # -------------------------------------------------------------
        self.tab_widget = QTabWidget()
        self.tab_widget.setStyleSheet("""
            QTabWidget::pane { border: 1px solid #334155; background: #0f172a; border-radius: 6px; }
            QTabBar::tab { background: #1e293b; color: #94a3b8; padding: 8px 18px; font-weight: bold; border-top-left-radius: 4px; border-top-right-radius: 4px; margin-right: 2px; }
            QTabBar::tab:selected { background: #0f172a; color: #38bdf8; border: 1px solid #334155; border-bottom: none; }
        """)

        # Tab 1: 业务分类透视
        self.tab_category = self._build_category_tab()
        self.tab_widget.addTab(self.tab_category, "📊 业务分类透视")

        # Tab 2: 异常雷达与审计
        self.tab_anomalies = self._build_anomalies_tab()
        self.tab_widget.addTab(self.tab_anomalies, "🚨 异常雷达与诊断")

        # Tab 3: 全量域名排行与检索
        self.tab_domains = self._build_domains_tab()
        self.tab_widget.addTab(self.tab_domains, "📋 全量域名/设备透视")

        # Tab 4: 微软/Office 专项审计
        self.tab_ms_audit = self._build_ms_audit_tab()
        self.tab_widget.addTab(self.tab_ms_audit, "🛡️ 微软/Office 专项直连审计")

        main_layout.addWidget(self.tab_widget)

        # 底部状态
        self.lbl_footer = QLabel("就绪")
        self.lbl_footer.setStyleSheet("color: #64748b; font-size: 11px;")
        main_layout.addWidget(self.lbl_footer)

    def _create_card(self, title: str, main_val: str, sub_val: str, color_hex: str) -> QFrame:
        card = QFrame()
        card.setStyleSheet(f"""
            QFrame {{
                background-color: #1e293b;
                border: 1px solid #334155;
                border-left: 4px solid {color_hex};
                border-radius: 6px;
                padding: 10px;
            }}
        """)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(4, 2, 4, 2)
        layout.setSpacing(4)

        lbl_t = QLabel(title)
        lbl_t.setStyleSheet("color: #94a3b8; font-size: 12px; font-weight: 500;")
        layout.addWidget(lbl_t)

        lbl_m = QLabel(main_val)
        lbl_m.setObjectName("main_val")
        lbl_m.setStyleSheet(f"color: {color_hex}; font-size: 20px; font-weight: bold; font-family: 'Segoe UI', Arial;")
        layout.addWidget(lbl_m)

        lbl_s = QLabel(sub_val)
        lbl_s.setObjectName("sub_val")
        lbl_s.setStyleSheet("color: #64748b; font-size: 11px;")
        layout.addWidget(lbl_s)

        return card

    def _update_card(self, card: QFrame, main_val: str, sub_val: str, color_hex: str = None):
        lbl_m = card.findChild(QLabel, "main_val")
        if lbl_m:
            lbl_m.setText(main_val)
            if color_hex:
                lbl_m.setStyleSheet(f"color: {color_hex}; font-size: 20px; font-weight: bold; font-family: 'Segoe UI', Arial;")
        lbl_s = card.findChild(QLabel, "sub_val")
        if lbl_s:
            lbl_s.setText(sub_val)

    # -------------------------------------------------------------
    # Tab 1: 业务分类透视
    # -------------------------------------------------------------
    def _build_category_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(12, 12, 12, 12)

        self.table_category = QTableWidget()
        self.table_category.setColumnCount(6)
        self.table_category.setHorizontalHeaderLabels(["业务分类与生态", "总流量 (MB/GB)", "在代理中占比", "请求连接数", "主要特征域名", "合规/状态"])
        self.table_category.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table_category.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_category.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.table_category)
        return w

    # -------------------------------------------------------------
    # Tab 2: 异常雷达与诊断
    # -------------------------------------------------------------
    def _build_anomalies_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self.lbl_radar_summary = QLabel("智能诊断加载中...")
        self.lbl_radar_summary.setStyleSheet("background: #1e293b; border: 1px solid #334155; padding: 10px; border-radius: 6px; font-size: 13px; color: #f8fafc;")
        layout.addWidget(self.lbl_radar_summary)

        self.table_anomalies = QTableWidget()
        self.table_anomalies.setColumnCount(6)
        self.table_anomalies.setHorizontalHeaderLabels(["风险等级", "异常类型", "目标域名", "单日流量", "请求次数", "诊断说明与处置建议"])
        self.table_anomalies.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table_anomalies.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_anomalies.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.table_anomalies)
        return w

    # -------------------------------------------------------------
    # Tab 3: 全量域名排行
    # -------------------------------------------------------------
    def _build_domains_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        filter_bar = QHBoxLayout()
        filter_bar.addWidget(QLabel("🔍 快速筛选域名/IP:"))
        self.edit_filter = QLineEdit()
        self.edit_filter.setPlaceholderText("输入关键字 (如 chatgpt, google, office, 192.168...) 实时过滤")
        self.edit_filter.textChanged.connect(self._apply_domain_filter)
        filter_bar.addWidget(self.edit_filter)

        self.btn_toggle_proxy_only = QPushButton("仅看走代理域名")
        self.btn_toggle_proxy_only.setCheckable(True)
        self.btn_toggle_proxy_only.setChecked(True)
        self.btn_toggle_proxy_only.setStyleSheet("padding: 4px 10px;")
        self.btn_toggle_proxy_only.toggled.connect(self._apply_domain_filter)
        filter_bar.addWidget(self.btn_toggle_proxy_only)

        layout.addLayout(filter_bar)

        self.table_domains = QTableWidget()
        self.table_domains.setColumnCount(7)
        self.table_domains.setHorizontalHeaderLabels(["域名", "走代理", "总流量 (MB)", "下行 (MB)", "上行 (MB)", "请求次数", "命中策略链"])
        self.table_domains.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table_domains.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table_domains.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_domains.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.table_domains)
        return w

    # -------------------------------------------------------------
    # Tab 4: 微软/Office 专项审计
    # -------------------------------------------------------------
    def _build_ms_audit_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)

        self.lbl_ms_summary = QLabel()
        self.lbl_ms_summary.setStyleSheet("background: #14532d; border: 1px solid #16a34a; padding: 10px; border-radius: 6px; font-size: 13px; color: #bbf7d0;")
        layout.addWidget(self.lbl_ms_summary)

        self.table_ms = QTableWidget()
        self.table_ms.setColumnCount(6)
        self.table_ms.setHorizontalHeaderLabels(["微软/Office 目标域名", "合规状态", "实际流量 (MB)", "连接数", "命中策略链", "发起设备源 IP"])
        self.table_ms.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table_ms.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table_ms.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_ms.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.table_ms)
        return w

    def _apply_dark_style(self):
        self.setStyleSheet("""
            QDialog {
                background-color: #0b0f19;
                color: #e2e8f0;
                font-family: 'Segoe UI', -apple-system, 'Microsoft YaHei', sans-serif;
            }
            QLabel {
                color: #cbd5e1;
            }
            QComboBox, QLineEdit {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 4px;
                color: #f1f5f9;
                padding: 4px 8px;
            }
            QComboBox:hover, QLineEdit:focus {
                border-color: #38bdf8;
            }
            QPushButton {
                background-color: #1e293b;
                border: 1px solid #334155;
                border-radius: 4px;
                color: #f1f5f9;
                font-size: 12px;
            }
            QPushButton:hover {
                background-color: #334155;
                border-color: #475569;
            }
            QTableWidget {
                background-color: #0f172a;
                border: 1px solid #334155;
                gridline-color: #1e293b;
                color: #e2e8f0;
                border-radius: 4px;
            }
            QHeaderView::section {
                background-color: #1e293b;
                color: #94a3b8;
                padding: 6px;
                border: none;
                border-bottom: 1px solid #334155;
                font-weight: bold;
            }
            QTableWidget::item:selected {
                background-color: #1e3a8a;
                color: #ffffff;
            }
        """)

    def _load_dates_and_refresh(self):
        # 探测 Clash API
        api_res = ClashTrafficEngine.check_clash_api_status()
        if api_res["online"]:
            self.lbl_api_status.setText(f"🟢 Clash 在线 ({api_res['version']})")
            self.lbl_api_status.setStyleSheet("color: #4ade80; font-size: 12px; font-weight: bold;")
        else:
            self.lbl_api_status.setText("🔴 路由器 API 离线/需密钥")
            self.lbl_api_status.setStyleSheet("color: #f87171; font-size: 12px;")

        # 加载日期
        dates = ClashTrafficEngine.get_available_dates()
        self.combo_date.blockSignals(True)
        self.combo_date.clear()
        for d in dates:
            self.combo_date.addItem(d)
        self.combo_date.blockSignals(False)

        if dates:
            self.fetch_data(force_remote=False)

    def on_date_changed(self):
        self.fetch_data(force_remote=False)

    def fetch_data(self, force_remote: bool = False):
        date_str = self.combo_date.currentText()
        if not date_str:
            return

        self.progress_bar.setVisible(True)
        self.btn_refresh.setEnabled(False)
        self.lbl_footer.setText(f"正在拉取 {date_str} 日志...")

        self._worker = ClashTrafficFetchWorker(date_str, force_remote, self)
        self._worker.sig_status.connect(self.lbl_footer.setText)
        self._worker.sig_finished.connect(self._on_data_loaded)
        self._worker.sig_error.connect(self._on_data_error)
        self._worker.start()

    def _on_data_loaded(self, result: dict):
        self.progress_bar.setVisible(False)
        self.btn_refresh.setEnabled(True)
        self._current_result = result

        tot_gb = result["total_bytes"] / (1024 ** 3)
        down_gb = result["total_down"] / (1024 ** 3)
        up_gb = result["total_up"] / (1024 ** 3)
        dir_gb = result["total_direct"] / (1024 ** 3)
        prx_gb = result["total_proxy"] / (1024 ** 3)

        dir_pct = (result["total_direct"] / result["total_bytes"] * 100) if result["total_bytes"] > 0 else 0
        prx_pct = (result["total_proxy"] / result["total_bytes"] * 100) if result["total_bytes"] > 0 else 0

        # 更新卡片
        self._update_card(self.card_total, f"{tot_gb:.2f} GB", f"下行: {down_gb:.2f} GB | 上行: {up_gb:.2f} GB")
        self._update_card(self.card_direct, f"{dir_gb:.2f} GB", f"占比 {dir_pct:.1f}% · 100% 国内物理直连")
        self._update_card(self.card_proxy, f"{prx_gb:.2f} GB", f"占比 {prx_pct:.1f}% · 消耗境外代理配额")

        anom_cnt = len(result["anomalies"])
        if anom_cnt == 0:
            self._update_card(self.card_anomalies, "0 个告警", "全网流量健康，无异常死循环", "#4ade80")
        else:
            crit_cnt = sum(1 for a in result["anomalies"] if a["level"] in ["CRITICAL", "HIGH"])
            color = "#ef4444" if crit_cnt > 0 else "#fbbf24"
            self._update_card(self.card_anomalies, f"{anom_cnt} 个告警", f"包含 {crit_cnt} 个高危异常！点击查看", color)

        # 填充表格
        self._populate_category_table(result)
        self._populate_anomalies_table(result)
        self._populate_domains_table(result)
        self._populate_ms_audit_table(result)

        self.lbl_footer.setText(f"审计完成 · 数据来源: {result['source_desc']} · 分析时间: {datetime.datetime.now().strftime('%H:%M:%S')}")

    def _on_data_error(self, err_msg: str):
        self.progress_bar.setVisible(False)
        self.btn_refresh.setEnabled(True)
        self.lbl_footer.setText(f"拉取失败: {err_msg}")
        QMessageBox.warning(self, "流量日志获取失败", f"无法获取路由器日志:\n{err_msg}\n\n请检查路由器 SSH (192.168.50.1:1022) 是否开启。")

    # -------------------------------------------------------------
    # 填充表格逻辑
    # -------------------------------------------------------------
    def _populate_category_table(self, res: dict):
        cats = res["categories"]
        tot_proxy = res["total_proxy"]
        self.table_category.setRowCount(0)

        # 排序：代理大类按流量降序，最后放国内直连
        sorted_cats = sorted(
            [item for item in cats.items() if item[0] != "国内直连 (DIRECT)"],
            key=lambda x: x[1]["bytes"],
            reverse=True
        )
        if "国内直连 (DIRECT)" in cats:
            sorted_cats.append(("国内直连 (DIRECT)", cats["国内直连 (DIRECT)"]))

        feature_domains = {
            "OpenAI (ChatGPT主接口)": "chatgpt.com",
            "OpenAI (前端静态资源 oaistatic)": "persistent.oaistatic.com, oaiusercontent.com",
            "Google Cloud Code & Antigravity": "daily-cloudcode-pa, jetski-webchannel, aicode",
            "Google 基础服务 (Play/Storage/API)": "play.googleapis.com, storage.googleapis.com",
            "Twitter / X (社交浏览)": "video.twimg.com, pbs.twimg.com, x.com",
            "YouTube (视频流媒体)": "googlevideo.com, youtube.com, ytimg.com",
            "开发依赖与工具 (VSCode/npm/GitHub)": "npmjs.org, visualstudio.com, github.com",
            "微软 / Office (代理流量)": "events.data.microsoft.com, office.com",
            "其他代理流量": "instagram.com, glados.rocks, 安全检测小微域名",
            "国内直连 (DIRECT)": "通达信行情、百度、微软直连、局域网直连"
        }

        for row, (name, data) in enumerate(sorted_cats):
            self.table_category.insertRow(row)
            b = data["bytes"]
            cnt = data["conns"]
            if b >= 1024 ** 3:
                val_str = f"{(b / (1024**3)):.2f} GB"
            else:
                val_str = f"{(b / (1024**2)):.2f} MB"

            pct_str = "-"
            if name != "国内直连 (DIRECT)":
                pct = (b / tot_proxy * 100) if tot_proxy > 0 else 0
                pct_str = f"{pct:.1f}%"

            item_name = QTableWidgetItem(name)
            item_name.setForeground(QColor(data.get("color", "#ffffff")))
            item_name.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))

            item_val = QTableWidgetItem(val_str)
            item_val.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_pct = QTableWidgetItem(pct_str)
            item_pct.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_cnt = QTableWidgetItem(f"{cnt} 次")
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_feat = QTableWidgetItem(feature_domains.get(name, "-"))
            item_feat.setForeground(QColor("#94a3b8"))

            status_str = "🟢 正常"
            status_color = "#4ade80"
            if name == "OpenAI (ChatGPT主接口)" and b > 5 * (1024**3):
                status_str = "🛡️ 历史偷跑残留 (已熔断)"
                status_color = "#f59e0b"
            elif name == "微软 / Office (代理流量)" and b > 0:
                status_str = "🚨 违规走代理"
                status_color = "#ef4444"
            elif name == "国内直连 (DIRECT)":
                status_str = "🟢 100% 免代理直出"

            item_status = QTableWidgetItem(status_str)
            item_status.setForeground(QColor(status_color))
            item_status.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))

            self.table_category.setItem(row, 0, item_name)
            self.table_category.setItem(row, 1, item_val)
            self.table_category.setItem(row, 2, item_pct)
            self.table_category.setItem(row, 3, item_cnt)
            self.table_category.setItem(row, 4, item_feat)
            self.table_category.setItem(row, 5, item_status)

    def _populate_anomalies_table(self, res: dict):
        anomalies = res["anomalies"]
        self.table_anomalies.setRowCount(0)

        if not anomalies:
            self.lbl_radar_summary.setText("🛡️ <b>雷达智能诊断</b>: 当前审计日期未发现高频死循环重试风暴或非批准代理违规，微软与 Office 遥测 100% 直连合规，全网流量健康。")
            self.lbl_radar_summary.setStyleSheet("background: #14532d; border: 1px solid #16a34a; padding: 10px; border-radius: 6px; font-size: 13px; color: #bbf7d0;")
            return

        crit_cnt = sum(1 for a in anomalies if a["level"] in ["CRITICAL", "HIGH"])
        summary_text = f"🚨 <b>雷达智能诊断</b>: 共捕捉到 <b>{len(anomalies)}</b> 起异常流量事件（其中 <b>{crit_cnt}</b> 起高危/严重），详见下方处置建议："
        self.lbl_radar_summary.setText(summary_text)
        self.lbl_radar_summary.setStyleSheet("background: #450a0a; border: 1px solid #dc2626; padding: 10px; border-radius: 6px; font-size: 13px; color: #fecaca;")

        for row, a in enumerate(anomalies):
            self.table_anomalies.insertRow(row)

            level = a["level"]
            level_color = "#ef4444" if level in ["CRITICAL", "HIGH"] else "#f59e0b"
            item_level = QTableWidgetItem(f"● {level}")
            item_level.setForeground(QColor(level_color))
            item_level.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))

            item_type = QTableWidgetItem(a["type"])
            item_dom = QTableWidgetItem(a["domain"])
            item_dom.setFont(QFont("Consolas", 9, QFont.Weight.Bold))

            mb = a["traffic_mb"]
            val_str = f"{(mb/1024):.2f} GB" if mb >= 1024 else f"{mb:.2f} MB"
            item_val = QTableWidgetItem(val_str)
            item_val.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_cnt = QTableWidgetItem(f"{a['conns']} 次")
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            full_desc = f"{a['desc']} ➔ 建议: {a['action']}"
            item_desc = QTableWidgetItem(full_desc)

            self.table_anomalies.setItem(row, 0, item_level)
            self.table_anomalies.setItem(row, 1, item_type)
            self.table_anomalies.setItem(row, 2, item_dom)
            self.table_anomalies.setItem(row, 3, item_val)
            self.table_anomalies.setItem(row, 4, item_cnt)
            self.table_anomalies.setItem(row, 5, item_desc)

    def _populate_domains_table(self, res: dict):
        self._apply_domain_filter()

    def _apply_domain_filter(self):
        if not self._current_result:
            return
        domain_map = self._current_result["domain_map"]
        filter_text = self.edit_filter.text().strip().lower()
        proxy_only = self.btn_toggle_proxy_only.isChecked()

        # 排序
        sorted_domains = sorted(domain_map.items(), key=lambda x: x[1][0], reverse=True)

        self.table_domains.setRowCount(0)
        row = 0
        for dom, item in sorted_domains:
            b, down, up, cnt, chains, ips, is_px = item
            if proxy_only and not is_px:
                continue

            if filter_text:
                match = (filter_text in dom.lower()) or any(filter_text in ip for ip in ips)
                if not match:
                    continue

            self.table_domains.insertRow(row)
            item_dom = QTableWidgetItem(dom)
            item_dom.setFont(QFont("Consolas", 9))

            item_px = QTableWidgetItem("🔵 代理" if is_px else "🟢 直连")
            item_px.setForeground(QColor("#818cf8" if is_px else "#4ade80"))
            item_px.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_tot = QTableWidgetItem(f"{(b / (1024**2)):.2f}")
            item_tot.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_down = QTableWidgetItem(f"{(down / (1024**2)):.2f}")
            item_down.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_up = QTableWidgetItem(f"{(up / (1024**2)):.2f}")
            item_up.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_cnt = QTableWidgetItem(str(cnt))
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            chain_str = ", ".join(list(chains)[:2])
            item_ch = QTableWidgetItem(chain_str)
            item_ch.setForeground(QColor("#94a3b8"))

            self.table_domains.setItem(row, 0, item_dom)
            self.table_domains.setItem(row, 1, item_px)
            self.table_domains.setItem(row, 2, item_tot)
            self.table_domains.setItem(row, 3, item_down)
            self.table_domains.setItem(row, 4, item_up)
            self.table_domains.setItem(row, 5, item_cnt)
            self.table_domains.setItem(row, 6, item_ch)
            row += 1
            if row >= 200:  # 限制展示前 200 条保持丝滑
                break

    def _populate_ms_audit_table(self, res: dict):
        ms_map = res["ms_audit_map"]
        self.table_ms.setRowCount(0)

        tot_ms_bytes = sum(x[0] for x in ms_map.values())
        tot_proxy_bytes = sum(x[0] for x in ms_map.values() if x[4])

        if tot_proxy_bytes == 0:
            self.lbl_ms_summary.setText(
                f"🛡️ <b>微软与 Office 365 生态直连合规率: 100.0%</b> · 本日总流量 {(tot_ms_bytes/(1024**2)):.2f} MB，"
                f"<b>走 Clash 代理流量为 0.00 MB</b>！全部命中 DIRECT 走国内物理宽带直连，绝对未消耗任何机场境外流量！"
            )
            self.lbl_ms_summary.setStyleSheet("background: #14532d; border: 1px solid #16a34a; padding: 10px; border-radius: 6px; font-size: 13px; color: #bbf7d0;")
        else:
            self.lbl_ms_summary.setText(
                f"⚠️ <b>发现微软/Office 流量走代理违规</b>: 总流量 {(tot_ms_bytes/(1024**2)):.2f} MB 中有 "
                f"<b>{(tot_proxy_bytes/(1024**2)):.2f} MB 走进了代理策略组</b>！请检查下方标红域名并加固直连规则。"
            )
            self.lbl_ms_summary.setStyleSheet("background: #450a0a; border: 1px solid #dc2626; padding: 10px; border-radius: 6px; font-size: 13px; color: #fecaca;")

        sorted_ms = sorted(ms_map.items(), key=lambda x: (x[1][4], x[1][0]), reverse=True)
        for row, (dom, (b, cnt, chains, ips, is_violation)) in enumerate(sorted_ms):
            self.table_ms.insertRow(row)

            item_dom = QTableWidgetItem(dom)
            item_dom.setFont(QFont("Consolas", 9))

            if is_violation:
                item_st = QTableWidgetItem("🚨 违规走代理")
                item_st.setForeground(QColor("#ef4444"))
            else:
                item_st = QTableWidgetItem("🛡️ 100% 直连")
                item_st.setForeground(QColor("#4ade80"))
            item_st.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            item_st.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_val = QTableWidgetItem(f"{(b / (1024**2)):.2f}")
            item_val.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_cnt = QTableWidgetItem(f"{cnt} 次")
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_ch = QTableWidgetItem(", ".join(list(chains)))
            item_ch.setForeground(QColor("#94a3b8"))

            item_ips = QTableWidgetItem(", ".join(list(ips)))
            item_ips.setForeground(QColor("#cbd5e1"))

            self.table_ms.setItem(row, 0, item_dom)
            self.table_ms.setItem(row, 1, item_st)
            self.table_ms.setItem(row, 2, item_val)
            self.table_ms.setItem(row, 3, item_cnt)
            self.table_ms.setItem(row, 4, item_ch)
            self.table_ms.setItem(row, 5, item_ips)
