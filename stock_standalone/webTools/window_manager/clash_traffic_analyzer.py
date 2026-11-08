# -*- coding: utf-8 -*-
"""
路由器与 Clash 流量穿透分析及异常捕捉模块 (ClashTrafficAnalyzer)

功能：
1. 异步从 AC86U 路由器抓取/同步全量 Clash 细粒度流量日志 (traffic-*.tsv / archive/*.tsv.gz)；
   - 启动、唤醒及点击「强制从路由同步」时，若检测到系统已跨零点进入新的一天（如从 2026-11-07 跨入 2026-11-08），
     自动刷新日期下拉框并切换至今日最新日期；
2. 探测路由器与 Clash 核心 REST API 状态及华硕 TrafficAnalyzer 联动；
3. 全表支持点击表头按【总流量、占比、采样记录数、最新流量时间】数值/时间精准排序（NumericSortTableWidgetItem）；
4. 全景分类透视：OpenAI (ChatGPT主接口与前端沙盒)、Google Cloud Code & Antigravity、
   Google 基础服务、社交浏览、开发工具依赖、未分类杂项，并展示每类的最新流量时间；
5. 微软与 Office 365 生态专项合规审计：核查是否 100% 直连 DIRECT，杜绝代理偷跑；
6. 实时与最近流量流水透视：精确展示最新一条流量时间戳、同步时间、以及最近发生的流量采样明细；
7. 异常流量主动捕捉与雷达告警：
   - 末尾5分钟采样大流量提示（>= 50 MiB；不推断重试）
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
# 支持数值/时间戳精确排序的表格项
# ==============================================================================
class NumericSortTableWidgetItem(QTableWidgetItem):
    """
    支持按真实数值（如字节数 bytes、连接数 conns、占比 pct、时间戳字符串）排序的 QTableWidgetItem，
    避免 "56.14 MB" 排在 "10.37 GB" 前面的字典序错乱问题。
    """
    def __init__(self, text: str, sort_key=None):
        super().__init__(text)
        self._sort_key = sort_key

    def __lt__(self, other):
        if isinstance(other, NumericSortTableWidgetItem):
            if self._sort_key is not None and other._sort_key is not None:
                try:
                    return self._sort_key < other._sort_key
                except TypeError:
                    return str(self._sort_key) < str(other._sort_key)
        return super().__lt__(other)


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

    @staticmethod
    def format_iso_ts(ts_str: str, short: bool = False) -> str:
        """格式化路由器 ISO 时间戳 (如 2026-11-07T23:22:52+0800 -> 2026-11-07 23:22:52 或 23:22:52)"""
        if not ts_str or ts_str == "-":
            return "-"
        s = ts_str.strip()
        if "+" in s:
            s = s.split("+", 1)[0]
        s = s.replace("T", " ")
        if short and " " in s:
            return s.split(" ", 1)[1]
        return s

    @classmethod
    def get_available_dates(cls) -> list[str]:
        """获取所有可用日志日期列表 (优先检查本地缓存与远程，包含 archive/*.tsv.gz 归档日志)"""
        dates = set()
        cache_dir = cls.get_cache_dir()
        
        # 1. 本地缓存文件
        for p in cache_dir.glob("traffic-*.tsv"):
            m = re.search(r"traffic-(\d{8})\.tsv", p.name)
            if m:
                d_str = m.group(1)
                dates.add(f"{d_str[:4]}-{d_str[4:6]}-{d_str[6:8]}")
                
        # 2. 尝试从路由器列出 (包含活跃目录与 archive 归档子目录)
        try:
            cmd = (
                f'ssh -p {cls.ROUTER_SSH_PORT} -o BatchMode=yes -o ConnectTimeout=2 '
                f'{cls.ROUTER_SSH_USER}@{cls.ROUTER_IP} '
                f'"ls {cls.ROUTER_LOG_DIR}/traffic-*.tsv {cls.ROUTER_LOG_DIR}/archive/traffic-*.tsv* 2>/dev/null"'
            )
            ret = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=3)
            if ret.returncode == 0:
                for line in ret.stdout.splitlines():
                    m = re.search(r"traffic-(\d{8})(?:\.\d+)?\.tsv", line)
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
    def fetch_log_content(cls, date_str: str, force_remote: bool = False, trigger_collect: bool = False) -> tuple[str, str]:
        """
        获取指定日期的日志文件内容，返回 (内容文本, 来源描述)。
        - 当日日志永远强制从路由器拉取最新数据，绝不盲目复用旧缓存；
        - 支持路由器 3MB 自动回转分片与归档：自动拼接 archive/traffic-YYYYMMDD.*.tsv.gz、
          archive/traffic-YYYYMMDD.tsv.gz 与活跃 traffic-YYYYMMDD.tsv。
        """
        clean_date = date_str.replace("-", "")
        filename = f"traffic-{clean_date}.tsv"
        cache_file = cls.get_cache_dir() / filename
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        is_today = (date_str == today_str)

        # 仅当查询历史日期（非今天）且未要求强制远程同步时，才允许直接命中本地缓存
        if not force_remote and not is_today and cache_file.exists() and cache_file.stat().st_size > 0:
            try:
                mtime_str = datetime.datetime.fromtimestamp(cache_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                with open(cache_file, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read(), f"本地历史缓存 ({cache_file.name}, 缓存于 {mtime_str})"
            except Exception:
                pass

        # 尝试通过 SSH 从路由器拉取（兼容 3MB 分片归档 archive/*.gz 与活跃 *.tsv 无缝拼接）
        remote_dir = cls.ROUTER_LOG_DIR
        remote_path = f"{remote_dir}/{filename}"
        remote_cmd = (
            f"for z in $(ls -1r {remote_dir}/archive/traffic-{clean_date}.*.tsv.gz 2>/dev/null); do zcat \"$z\" 2>/dev/null; done; "
            f"[ ! -f {remote_dir}/archive/{filename}.gz ] || zcat {remote_dir}/archive/{filename}.gz 2>/dev/null; "
            f"[ ! -f {remote_path} ] || cat {remote_path} 2>/dev/null"
        )

        cmd = f'ssh -p {cls.ROUTER_SSH_PORT} -o BatchMode=yes -o ConnectTimeout=4 {cls.ROUTER_SSH_USER}@{cls.ROUTER_IP} "{remote_cmd}"'
        try:
            ret = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
            if ret.returncode == 0 and len(ret.stdout.strip()) > 0:
                content = ret.stdout
                try:
                    with open(cache_file, "w", encoding="utf-8") as f:
                        f.write(content)
                except Exception:
                    pass
                return content, f"路由器实时同步 ({remote_path})"
        except Exception as e:
            if cache_file.exists():
                mtime_str = datetime.datetime.fromtimestamp(cache_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                with open(cache_file, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read(), f"路由器连接失败，降级读取本地缓存 (缓存于 {mtime_str}, 错误: {str(e)})"
            raise RuntimeError(f"无法从路由器拉取日志且本地无缓存: {e}")

        if cache_file.exists():
            mtime_str = datetime.datetime.fromtimestamp(cache_file.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            with open(cache_file, "r", encoding="utf-8", errors="ignore") as f:
                return f.read(), f"读取已有本地缓存 ({cache_file.name}, 缓存于 {mtime_str})"

        raise RuntimeError(f"路由器上未找到该日期的流量日志: {filename}")

    @classmethod
    def parse_and_analyze(cls, content: str) -> dict:
        """核心全量流量穿透算法（包含时间线、最新流量时刻与最近流水提取）"""
        total_down = 0
        total_up = 0
        total_direct = 0
        total_proxy = 0
        proxy_domain_bytes = defaultdict(int)

        first_record_ts = ""
        latest_record_ts = ""
        latest_flow_ts = ""

        # 分类统计 (bytes, conns, color, last_ts)
        categories = {
            "OpenAI (ChatGPT主接口)": {"bytes": 0, "conns": 0, "color": "#10a37f", "last_ts": ""},
            "OpenAI (前端静态资源 oaistatic)": {"bytes": 0, "conns": 0, "color": "#0d9488", "last_ts": ""},
            "Google Cloud Code & Antigravity": {"bytes": 0, "conns": 0, "color": "#4f46e5", "last_ts": ""},
            "Google 基础服务 (Play/Storage/API)": {"bytes": 0, "conns": 0, "color": "#0284c7", "last_ts": ""},
            "Twitter / X (社交浏览)": {"bytes": 0, "conns": 0, "color": "#0ea5e9", "last_ts": ""},
            "YouTube (视频流媒体)": {"bytes": 0, "conns": 0, "color": "#dc2626", "last_ts": ""},
            "开发依赖与工具 (VSCode/npm/GitHub)": {"bytes": 0, "conns": 0, "color": "#d97706", "last_ts": ""},
            "微软 / Office (代理流量)": {"bytes": 0, "conns": 0, "color": "#ef4444", "last_ts": ""},
            "其他代理流量": {"bytes": 0, "conns": 0, "color": "#8b5cf6", "last_ts": ""},
            "国内直连 (DIRECT)": {"bytes": 0, "conns": 0, "color": "#16a34a", "last_ts": ""}
        }

        # 域名聚合明细: {domain: [total_bytes, down_bytes, up_bytes, conns, chains_set, ips_set, is_proxy, last_ts]}
        domain_map = defaultdict(lambda: [0, 0, 0, 0, set(), set(), False, ""])
        # 微软/Office 专项审计: {domain: [bytes, conns, chains, ips, is_violation, last_ts]}
        ms_audit_map = defaultdict(lambda: [0, 0, set(), set(), False, ""])
        # 最近流量流水记录 (按日志顺序收集，末尾即最新)
        flow_events = []
        # TSV rows are thresholded byte samples, not requests or unique connections.
        # Keep the legacy `conns` fields for existing callers.
        timed_samples = []
        hourly_samples = defaultdict(lambda: [0, 0, 0])

        lines = content.splitlines()
        for line in lines:
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) < 8:
                continue

            ts, src_ip, domain, dst_ip, port, down_b, up_b, chain = parts[:8]
            if not first_record_ts:
                first_record_ts = ts
            if ts > latest_record_ts:
                latest_record_ts = ts

            if line.startswith("#TOTAL") or src_ip == "#TOTAL":
                continue

            try:
                down = int(down_b)
                up = int(up_b)
            except Exception:
                continue

            if ts > latest_flow_ts:
                latest_flow_ts = ts

            b = down + up
            try:
                # Python 3.9 fromisoformat requires a colon in the UTC offset.
                normalized_ts = re.sub(r'([+-]\d{2})(\d{2})$', r'\1:\2', ts)
                parsed_ts = datetime.datetime.fromisoformat(normalized_ts)
                sample_time = parsed_ts.timestamp()
            except (ValueError, OverflowError, OSError):
                sample_time = None
            if sample_time is not None:
                timed_samples.append((sample_time, src_ip, domain, b, ts))
                hour = parsed_ts.strftime('%Y-%m-%d %H:00')
                bucket = hourly_samples[(hour, src_ip, domain, chain)]
                bucket[0] += down
                bucket[1] += up
                bucket[2] += 1
            total_down += down
            total_up += up

            is_proxy = (chain != "DIRECT" and not chain.endswith(">DIRECT") and chain != "-")
            if is_proxy:
                total_proxy += b
                proxy_domain_bytes[domain] += b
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
            if ts >= item[7]:
                item[7] = ts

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
                if ts >= ms_audit_map[domain][5]:
                    ms_audit_map[domain][5] = ts

            # 业务大类分类
            if not is_proxy:
                cat_key = "国内直连 (DIRECT)"
            else:
                if "chatgpt.com" in d_lower:
                    cat_key = "OpenAI (ChatGPT主接口)"
                elif "oaistatic.com" in d_lower or "oaiusercontent.com" in d_lower:
                    cat_key = "OpenAI (前端静态资源 oaistatic)"
                elif any(k in d_lower for k in ["cloudcode", "aicode", "jetski-webchannel", "gemini"]):
                    cat_key = "Google Cloud Code & Antigravity"
                elif any(k in d_lower for k in ["play.googleapis.com", "storage.googleapis.com", "www.googleapis.com", "googleusercontent.com", "gstatic.com"]):
                    cat_key = "Google 基础服务 (Play/Storage/API)"
                elif any(k in d_lower for k in ["twimg.com", "x.com", "t.co"]):
                    cat_key = "Twitter / X (社交浏览)"
                elif any(k in d_lower for k in ["youtube.com", "googlevideo.com", "ytimg.com", "youtu.be"]):
                    cat_key = "YouTube (视频流媒体)"
                elif any(k in d_lower for k in ["visualstudio.com", "vsassets.io", "github", "npmjs.org", "mozilla.org", "kxcdn.com"]):
                    cat_key = "开发依赖与工具 (VSCode/npm/GitHub)"
                elif is_ms:
                    cat_key = "微软 / Office (代理流量)"
                else:
                    cat_key = "其他代理流量"

            categories[cat_key]["bytes"] += b
            categories[cat_key]["conns"] += 1
            if ts >= categories[cat_key]["last_ts"]:
                categories[cat_key]["last_ts"] = ts

            flow_events.append({
                "ts": ts,
                "src_ip": src_ip,
                "domain": domain,
                "dst_ip": dst_ip,
                "port": port,
                "down": down,
                "up": up,
                "bytes": b,
                "chain": chain,
                "is_proxy": is_proxy,
                "category": cat_key,
            })

        total_all = total_direct + total_proxy
        # 提取最近 300 条流量明细（按时间倒序，最新在最前）
        recent_events = list(reversed(flow_events[-300:]))

        # -------------------------------------------------------------
        # 异常流量与雷达告警识别 (Anomaly Detection)
        # -------------------------------------------------------------
        anomalies = []

        # 1. Evidence is sampled bytes within a fixed time window, never retry count.
        # Anchor to the latest valid sample in the selected data, including history.
        if timed_samples:
            window_end = max(row[0] for row in timed_samples)
            window_samples = defaultdict(lambda: [0, 0, ""])
            for sample_time, src_ip, dom, b, ts in timed_samples:
                if window_end - 300 < sample_time <= window_end:
                    window_samples[(src_ip, dom)][0] += b
                    window_samples[(src_ip, dom)][1] += 1
                    window_samples[(src_ip, dom)][2] = max(window_samples[(src_ip, dom)][2], ts)
            for (src_ip, dom), (b, cnt, last_ts) in window_samples.items():
                if b < 50 * (1024 ** 2):
                    continue
                anomalies.append({
                    "level": "MEDIUM",
                    "domain": dom,
                    "type": "数据末尾5分钟大流量（待核实）",
                    "traffic_mb": b / (1024 ** 2),
                    "conns": cnt,
                    "last_ts": last_ts,
                    "ips": [src_ip],
                    "desc": f"设备 {src_ip} 在所选数据末尾5分钟内记录 {b / (1024 ** 2):.2f} MiB、{cnt} 条采样；无法推断 HTTP 请求次数或重试。",
                    "action": "按同一时间段匹配本机进程字节计数及连接；核实下载用途"
                })

        # 2. 微软/Office 代理命中（策略核对）检测
        ms_violations = [item for item in ms_audit_map.items() if item[1][4]]
        if ms_violations:
            for dom, item in ms_violations:
                b, cnt, chains, ips, is_violation, last_ts = item
                anomalies.append({
                    "level": "MEDIUM",
                    "domain": dom,
                    "type": "微软/Office 代理命中（策略核对）",
                    "traffic_mb": b / (1024 ** 2),
                    "conns": cnt,
                    "last_ts": last_ts,
                    "ips": list(ips),
                    "desc": f"微软/Office 域名命中代理策略组 [{', '.join(list(chains)[:2])}]；需核对该域名的直连要求，不代表安全事件。",
                    "action": "核对域名策略与源设备；确认后再调整规则"
                })

        # 3. 累计高占比流量提示，不据此推断瞬时突增或重试。
        if total_proxy > 0:
            for dom, item in domain_map.items():
                b, down, up, cnt, chains, ips, is_px, last_ts = item
                proxy_bytes = proxy_domain_bytes[dom]
                pct = (proxy_bytes / total_proxy) * 100
                is_media = any(k in dom.lower() for k in ["video", "youtube", "googlevideo", "twimg", "storage.googleapis.com"])
                if is_px and proxy_bytes > 500 * (1024 ** 2) and pct >= 20.0 and not is_media:
                    if not any(a["domain"] == dom for a in anomalies):
                        anomalies.append({
                            "level": "MEDIUM",
                            "domain": dom,
                            "type": "累计高占比代理流量（待核实）",
                            "traffic_mb": proxy_bytes / (1024 ** 2),
                            "conns": cnt,
                            "last_ts": last_ts,
                            "ips": list(ips),
                            "desc": f"所选数据累计代理流量 {(proxy_bytes/(1024**3)):.2f} GiB，占已采样代理流量 {pct:.1f}%；域名源设备 {', '.join(sorted(ips))}。累计值不代表当前速度或重试。",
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
            "first_record_ts": first_record_ts,
            "latest_record_ts": latest_record_ts,
            "latest_flow_ts": latest_flow_ts or latest_record_ts,
            "total_flow_records": len(flow_events),
            "hourly_samples": dict(hourly_samples),
            "recent_events": recent_events,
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

    def __init__(self, date_str: str, force_remote: bool = False, trigger_collect: bool = False, parent=None):
        super().__init__(parent)
        self.date_str = date_str
        self.force_remote = force_remote
        self.trigger_collect = trigger_collect

    def run(self):
        try:
            self.sig_status.emit(f"正在从路由器同步 {self.date_str} 流量日志...")
            content, source_desc = ClashTrafficEngine.fetch_log_content(
                self.date_str,
                force_remote=self.force_remote,
                trigger_collect=self.trigger_collect
            )
            self.sig_status.emit("正在执行多维穿透分析与异常雷达诊断...")
            result = ClashTrafficEngine.parse_and_analyze(content)
            result["source_desc"] = source_desc
            result["date_str"] = self.date_str
            result["sync_time_str"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.sig_finished.emit(result)
        except Exception as e:
            self.sig_error.emit(str(e))


# ==============================================================================
# UI 主界面弹窗
# ==============================================================================
class ClashTrafficAnalyzerDialog(QDialog):
    """路由器与 Clash 流量穿透分析及异常捕捉大屏"""

    def __init__(self, parent=None):
        # 顶层独立窗口使用 None 作为 OS 父窗口句柄，确保在 Windows 任务栏拥有独立图标与 Alt+Tab 缩略图以便快速切换
        super().__init__(None)
        self._owner_window = parent
        self.setWindowTitle("🌐 路由器与 Clash 流量穿透分析及异常雷达")
        self.resize(1180, 800)
        self.setMinimumSize(980, 660)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        try:
            if parent is not None and hasattr(parent, "windowIcon") and not parent.windowIcon().isNull():
                self.setWindowIcon(parent.windowIcon())
            else:
                self.setWindowIcon(self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_DriveNetIcon))
        except Exception:
            pass

        self._worker = None
        self._current_result = None
        self._last_known_today = datetime.date.today().strftime("%Y-%m-%d")

        self._build_ui()
        self._apply_dark_style()
        self._load_dates_and_refresh()

    def _build_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(16, 14, 16, 14)
        main_layout.setSpacing(10)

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
        self.btn_refresh.setToolTip("强制连接路由器 192.168.50.1 抓取最新细粒度日志（跨零点自动切换到今日最新日期）")
        self.btn_refresh.clicked.connect(self.on_manual_sync_clicked)
        top_bar.addWidget(self.btn_refresh)

        # Clash API 连通性指示
        self.lbl_api_status = QLabel("探测中...")
        self.lbl_api_status.setStyleSheet("color: #94a3b8; font-size: 12px; margin-left: 4px;")
        top_bar.addWidget(self.lbl_api_status)

        # 显眼的【数据同步时间】与【最新流量时间】状态胶囊
        self.lbl_sync_meta = QLabel("⏱️ 同步时间: 待同步 | 📡 最新流量时间: --")
        self.lbl_sync_meta.setStyleSheet(
            "background-color: #1e293b; border: 1px solid #334155; border-radius: 4px; "
            "padding: 4px 10px; color: #38bdf8; font-size: 12px; font-weight: bold;"
        )
        top_bar.addWidget(self.lbl_sync_meta)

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

        self.btn_minimize = QPushButton("🗕 最小化")
        self.btn_minimize.setStyleSheet("background-color: #1e293b; color: #cbd5e1; padding: 5px 10px;")
        self.btn_minimize.setToolTip("最小化异常雷达窗口至任务栏，方便随时快速切换")
        self.btn_minimize.clicked.connect(self.showMinimized)
        top_bar.addWidget(self.btn_minimize)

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
        self.card_anomalies = self._create_card("🛡️ 异常与风暴雷达", "-- 个", "采样数据待分析", "#fbbf24")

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

        # Tab 2: 最近实时流量流水
        self.tab_recent = self._build_recent_flows_tab()
        self.tab_widget.addTab(self.tab_recent, "⏱️ 最近实时流量流水")

        # Tab 3: 异常雷达与审计
        self.tab_anomalies = self._build_anomalies_tab()
        self.tab_widget.addTab(self.tab_anomalies, "🚨 异常雷达与诊断")

        # Tab 4: 全量域名排行与检索
        self.tab_domains = self._build_domains_tab()
        self.tab_widget.addTab(self.tab_domains, "📋 全量域名/设备透视")

        # Tab 5: 微软/Office 专项审计
        self.tab_ms_audit = self._build_ms_audit_tab()
        self.tab_widget.addTab(self.tab_ms_audit, "🛡️ 微软/Office 专项直连审计")

        self.tab_hourly = self._build_hourly_tab()
        self.tab_widget.addTab(self.tab_hourly, "🕒 小时流量定位")

        main_layout.addWidget(self.tab_widget)

        # 底部状态
        self.lbl_footer = QLabel("就绪")
        self.lbl_footer.setStyleSheet("color: #94a3b8; font-size: 12px;")
        main_layout.addWidget(self.lbl_footer)

    def _build_hourly_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        hint = QLabel("按选定日期的采样时间分小时；选择小时并输入设备 IP 或域名筛选。字节为采样增量，可能遗漏短连接；不包含进程、请求路径或请求次数。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        controls = QHBoxLayout()
        controls.addWidget(QLabel("小时"))
        self.hour_filter = QComboBox()
        self.hour_filter.addItem("全部小时", "")
        self.hour_filter.currentIndexChanged.connect(self._refresh_hourly)
        controls.addWidget(self.hour_filter)
        self.hour_search = QLineEdit()
        self.hour_search.setPlaceholderText("筛选设备 IP 或域名")
        self.hour_search.textChanged.connect(self._refresh_hourly)
        controls.addWidget(self.hour_search)
        layout.addLayout(controls)
        self.hour_summary = QLabel("等待采样数据")
        layout.addWidget(self.hour_summary)
        self.table_hourly = QTableWidget()
        self.table_hourly.setColumnCount(8)
        self.table_hourly.setHorizontalHeaderLabels(["小时", "源设备 IP", "目标域名", "下载 MiB", "上传 MiB", "合计 MiB", "采样记录数", "策略链"])
        self.table_hourly.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table_hourly.horizontalHeader().setStretchLastSection(True)
        self.table_hourly.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_hourly.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._enable_table_sorting(self.table_hourly)
        layout.addWidget(self.table_hourly)
        return w

    def _refresh_hourly(self, *_):
        if not hasattr(self, 'table_hourly'):
            return
        buckets = (self._current_result or {}).get('hourly_samples', {})
        selected = self.hour_filter.currentData() or ''
        query = self.hour_search.text().strip().lower()
        rows = [(key, value) for key, value in buckets.items()
                if (not selected or key[0] == selected)
                and (not query or query in key[1].lower() or query in key[2].lower())]
        self.table_hourly.setSortingEnabled(False)
        self.table_hourly.setRowCount(len(rows))
        for i, ((hour, ip, domain, chain), (down, up, count)) in enumerate(sorted(rows, key=lambda row: row[1][0] + row[1][1], reverse=True)):
            for col, value in enumerate((hour, ip, domain, down, up, down + up, count, chain)):
                shown = f'{value / (1024 ** 2):.2f}' if col in (3, 4, 5) else str(value)
                self.table_hourly.setItem(i, col, NumericSortTableWidgetItem(shown, value))
        self.table_hourly.setSortingEnabled(True)
        down = sum(value[0] for _, value in rows)
        up = sum(value[1] for _, value in rows)
        self.hour_summary.setText(f'当前筛选：下载 {down / (1024 ** 2):.2f} MiB，上传 {up / (1024 ** 2):.2f} MiB；{len(rows)} 组。')

    def _populate_hourly(self, result):
        selected = self.hour_filter.currentData() or ''
        hours = sorted({key[0] for key in result.get('hourly_samples', {})}, reverse=True)
        self.hour_filter.blockSignals(True)
        self.hour_filter.clear()
        self.hour_filter.addItem('全部小时', '')
        for hour in hours:
            self.hour_filter.addItem(hour, hour)
        self.hour_filter.setCurrentIndex(max(0, self.hour_filter.findData(selected)))
        self.hour_filter.blockSignals(False)
        self._refresh_hourly()

    def _enable_table_sorting(self, table: QTableWidget):
        """开启表格点击表头排序与排序指示箭头"""
        table.setSortingEnabled(True)
        header = table.horizontalHeader()
        header.setSortIndicatorShown(True)
        header.setSectionsClickable(True)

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
    # Tab 1: 业务分类透视 (支持点击表头按流量/连接数/最新时间排序)
    # -------------------------------------------------------------
    def _build_category_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        # 顶部新增：最近 5 条实时流量速览横幅 + 快捷排序按钮栏
        self.lbl_latest_flows_banner = QLabel("📡 最新流量动态: 正在从路由器同步最新流量记录...")
        self.lbl_latest_flows_banner.setWordWrap(True)
        self.lbl_latest_flows_banner.setStyleSheet(
            "background: #1e293b; border: 1px solid #334155; border-left: 3px solid #38bdf8; "
            "padding: 8px 12px; border-radius: 5px; font-size: 12px; color: #e2e8f0;"
        )
        layout.addWidget(self.lbl_latest_flows_banner)

        sort_bar = QHBoxLayout()
        lbl_sort_hint = QLabel("💡 提示: 点击下方任意表头列（如【总流量】、【采样记录数】、【最新流量时间】）可直接升序/降序排列")
        lbl_sort_hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
        sort_bar.addWidget(lbl_sort_hint)
        sort_bar.addStretch()

        btn_sort_traffic = QPushButton("⬇️ 按总流量排序")
        btn_sort_traffic.setStyleSheet("padding: 3px 10px;")
        btn_sort_traffic.clicked.connect(lambda: self.table_category.sortItems(1, Qt.SortOrder.DescendingOrder))
        sort_bar.addWidget(btn_sort_traffic)

        btn_sort_conns = QPushButton("⬇️ 按采样数排序")
        btn_sort_conns.setStyleSheet("padding: 3px 10px;")
        btn_sort_conns.clicked.connect(lambda: self.table_category.sortItems(3, Qt.SortOrder.DescendingOrder))
        sort_bar.addWidget(btn_sort_conns)

        btn_sort_time = QPushButton("⬇️ 按最新时间排序")
        btn_sort_time.setStyleSheet("padding: 3px 10px;")
        btn_sort_time.clicked.connect(lambda: self.table_category.sortItems(4, Qt.SortOrder.DescendingOrder))
        sort_bar.addWidget(btn_sort_time)
        layout.addLayout(sort_bar)

        self.table_category = QTableWidget()
        self.table_category.setColumnCount(7)
        self.table_category.setHorizontalHeaderLabels([
            "业务分类与生态", "总流量 (MB/GB)", "在代理中占比", "采样记录数", "最新流量时间", "主要特征域名", "合规/状态"
        ])
        self.table_category.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table_category.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table_category.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_category.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._enable_table_sorting(self.table_category)
        layout.addWidget(self.table_category)
        return w

    # -------------------------------------------------------------
    # Tab 2: 最近实时流量流水
    # -------------------------------------------------------------
    def _build_recent_flows_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        filter_bar = QHBoxLayout()
        self.lbl_recent_summary = QLabel("📡 显示最近 300 条流量记录（支持点击表头按时间或流量大小排序）")
        self.lbl_recent_summary.setStyleSheet("color: #38bdf8; font-weight: bold; font-size: 12px;")
        filter_bar.addWidget(self.lbl_recent_summary)
        filter_bar.addStretch()

        btn_recent_sort_time = QPushButton("⬇️ 按最新时间")
        btn_recent_sort_time.setStyleSheet("padding: 4px 8px;")
        btn_recent_sort_time.clicked.connect(lambda: self.table_recent.sortItems(0, Qt.SortOrder.DescendingOrder))
        filter_bar.addWidget(btn_recent_sort_time)

        btn_recent_sort_size = QPushButton("⬇️ 按单笔流量")
        btn_recent_sort_size.setStyleSheet("padding: 4px 8px;")
        btn_recent_sort_size.clicked.connect(lambda: self.table_recent.sortItems(4, Qt.SortOrder.DescendingOrder))
        filter_bar.addWidget(btn_recent_sort_size)

        filter_bar.addWidget(QLabel("🔍 过滤流水:"))
        self.edit_recent_filter = QLineEdit()
        self.edit_recent_filter.setPlaceholderText("输入域名、IP 或策略关键字过滤最近流量...")
        self.edit_recent_filter.setMinimumWidth(220)
        self.edit_recent_filter.textChanged.connect(self._apply_recent_flows_filter)
        filter_bar.addWidget(self.edit_recent_filter)

        self.btn_recent_proxy_only = QPushButton("仅看走代理流水")
        self.btn_recent_proxy_only.setCheckable(True)
        self.btn_recent_proxy_only.setChecked(False)
        self.btn_recent_proxy_only.setStyleSheet("padding: 4px 10px;")
        self.btn_recent_proxy_only.toggled.connect(self._apply_recent_flows_filter)
        filter_bar.addWidget(self.btn_recent_proxy_only)

        layout.addLayout(filter_bar)

        self.table_recent = QTableWidget()
        self.table_recent.setColumnCount(8)
        self.table_recent.setHorizontalHeaderLabels([
            "发生时间", "分流类型", "目标域名", "业务归属", "总流量 (MB/KB)", "下行 / 上行", "源设备 IP", "命中策略链"
        ])
        self.table_recent.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_recent.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_recent.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table_recent.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_recent.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_recent.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table_recent.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table_recent.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.table_recent.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_recent.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._enable_table_sorting(self.table_recent)
        layout.addWidget(self.table_recent)
        return w

    # -------------------------------------------------------------
    # Tab 3: 异常雷达与诊断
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
        self.table_anomalies.setColumnCount(7)
        self.table_anomalies.setHorizontalHeaderLabels([
            "风险等级", "异常类型", "目标域名", "统计流量", "采样记录数", "最后活跃时间", "诊断说明与处置建议"
        ])
        self.table_anomalies.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table_anomalies.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.Stretch)
        self.table_anomalies.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_anomalies.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._enable_table_sorting(self.table_anomalies)
        layout.addWidget(self.table_anomalies)
        return w

    # -------------------------------------------------------------
    # Tab 4: 全量域名排行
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

        btn_dom_sort_traffic = QPushButton("⬇️ 按总流量")
        btn_dom_sort_traffic.setStyleSheet("padding: 4px 8px;")
        btn_dom_sort_traffic.clicked.connect(lambda: self.table_domains.sortItems(2, Qt.SortOrder.DescendingOrder))
        filter_bar.addWidget(btn_dom_sort_traffic)

        btn_dom_sort_conns = QPushButton("⬇️ 按采样记录数")
        btn_dom_sort_conns.setStyleSheet("padding: 4px 8px;")
        btn_dom_sort_conns.clicked.connect(lambda: self.table_domains.sortItems(5, Qt.SortOrder.DescendingOrder))
        filter_bar.addWidget(btn_dom_sort_conns)

        btn_dom_sort_time = QPushButton("⬇️ 按最新时间")
        btn_dom_sort_time.setStyleSheet("padding: 4px 8px;")
        btn_dom_sort_time.clicked.connect(lambda: self.table_domains.sortItems(6, Qt.SortOrder.DescendingOrder))
        filter_bar.addWidget(btn_dom_sort_time)

        self.btn_toggle_proxy_only = QPushButton("仅看走代理域名")
        self.btn_toggle_proxy_only.setCheckable(True)
        self.btn_toggle_proxy_only.setChecked(True)
        self.btn_toggle_proxy_only.setStyleSheet("padding: 4px 10px;")
        self.btn_toggle_proxy_only.toggled.connect(self._apply_domain_filter)
        filter_bar.addWidget(self.btn_toggle_proxy_only)

        layout.addLayout(filter_bar)

        self.table_domains = QTableWidget()
        self.table_domains.setColumnCount(8)
        self.table_domains.setHorizontalHeaderLabels([
            "域名", "走代理", "总流量 (MB)", "下行 (MB)", "上行 (MB)", "采样记录数", "最新流量时间", "命中策略链"
        ])
        self.table_domains.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table_domains.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table_domains.horizontalHeader().setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        self.table_domains.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_domains.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._enable_table_sorting(self.table_domains)
        layout.addWidget(self.table_domains)
        return w

    # -------------------------------------------------------------
    # Tab 5: 微软/Office 专项审计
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
        self.table_ms.setColumnCount(7)
        self.table_ms.setHorizontalHeaderLabels([
            "微软/Office 目标域名", "合规状态", "实际流量 (MB)", "采样记录数", "最新流量时间", "命中策略链", "发起设备源 IP"
        ])
        self.table_ms.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table_ms.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table_ms.horizontalHeader().setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table_ms.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_ms.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._enable_table_sorting(self.table_ms)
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

    def _sync_date_combo_with_rollover(self, prefer_today: bool = False) -> str:
        """
        同步更新日期下拉框并处理跨零点自动切换：
        - 若系统日期已从 _last_known_today 跨入新的一天（如从 2026-11-07 跨入 2026-11-08），
          或 prefer_today=True，自动将选中日期切换为今日最新日期。
        """
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        rolled_over = (today_str != self._last_known_today)
        prev_selected = self.combo_date.currentText()

        dates = ClashTrafficEngine.get_available_dates()
        self.combo_date.blockSignals(True)
        self.combo_date.clear()
        for d in dates:
            self.combo_date.addItem(d)

        # 如果发生了跨日、或者之前选中的本来就是上一天的“今天”、或者显式要求切到今天，则选中最新今天
        if prefer_today or rolled_over or not prev_selected or prev_selected == self._last_known_today:
            target_date = today_str if today_str in dates else (dates[0] if dates else "")
        else:
            target_date = prev_selected if prev_selected in dates else (dates[0] if dates else "")

        idx = self.combo_date.findText(target_date)
        if idx >= 0:
            self.combo_date.setCurrentIndex(idx)
        self.combo_date.blockSignals(False)
        self._last_known_today = today_str
        return self.combo_date.currentText()

    def _load_dates_and_refresh(self):
        # 探测 Clash API
        api_res = ClashTrafficEngine.check_clash_api_status()
        if api_res["online"]:
            self.lbl_api_status.setText(f"🟢 Clash 在线 ({api_res['version']})")
            self.lbl_api_status.setStyleSheet("color: #4ade80; font-size: 12px; font-weight: bold;")
        else:
            self.lbl_api_status.setText("🔴 路由器 API 离线/需密钥")
            self.lbl_api_status.setStyleSheet("color: #f87171; font-size: 12px;")

        selected_date = self._sync_date_combo_with_rollover(prefer_today=True)
        if selected_date:
            self.fetch_data(force_remote=True, trigger_collect=True)

    def on_manual_sync_clicked(self):
        """点击『🔄 强制从路由同步』按钮：若跨零点或当前停留在昨日，自动刷新日期列表并同步最新数据"""
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        existing_dates = [self.combo_date.itemText(i) for i in range(self.combo_date.count())]
        # 如果列表里还没有今天（刚过 00:00 跨日），自动重刷日期列表并自动切到今天
        if today_str not in existing_dates or today_str != self._last_known_today:
            self._sync_date_combo_with_rollover(prefer_today=True)
        self.fetch_data(force_remote=True, trigger_collect=True)

    def on_date_changed(self):
        date_str = self.combo_date.currentText()
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        # 切回今日时强制拉取路由器最新数据，历史日期可利用缓存
        self.fetch_data(force_remote=(date_str == today_str), trigger_collect=False)

    def fetch_data(self, force_remote: bool = True, trigger_collect: bool = False, check_rollover: bool = True):
        if check_rollover:
            today_str = datetime.date.today().strftime("%Y-%m-%d")
            existing_dates = [self.combo_date.itemText(i) for i in range(self.combo_date.count())]
            if today_str not in existing_dates or today_str != self._last_known_today:
                self._sync_date_combo_with_rollover(prefer_today=True)

        date_str = self.combo_date.currentText()
        if not date_str:
            return
        if self._worker is not None and self._worker.isRunning():
            return

        self.progress_bar.setVisible(True)
        self.btn_refresh.setEnabled(False)
        self.lbl_footer.setText(f"正在从路由器同步 {date_str} 最新流量日志...")
        self.lbl_sync_meta.setText(f"⏱️ 正在同步 {date_str} 最新数据...")

        self._worker = ClashTrafficFetchWorker(
            date_str,
            force_remote=force_remote,
            trigger_collect=trigger_collect,
            parent=self
        )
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

        sync_time_str = result.get("sync_time_str") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        latest_flow_full = ClashTrafficEngine.format_iso_ts(result.get("latest_flow_ts", ""), short=False)
        first_flow_short = ClashTrafficEngine.format_iso_ts(result.get("first_record_ts", ""), short=True)
        latest_flow_short = ClashTrafficEngine.format_iso_ts(result.get("latest_flow_ts", ""), short=True)

        # 更新顶部显眼同步时间与最新数据时间胶囊
        self.lbl_sync_meta.setText(
            f"⏱️ 同步时间: {sync_time_str}  |  📡 最新流量时间: {latest_flow_full}"
        )

        # 更新卡片（在全天总流量副标题附带数据时间跨度）
        self._update_card(
            self.card_total,
            f"{tot_gb:.2f} GB",
            f"下行: {down_gb:.2f}G | 上行: {up_gb:.2f}G · 时段 {first_flow_short}~{latest_flow_short}"
        )
        self._update_card(self.card_direct, f"{dir_gb:.2f} GB", f"占比 {dir_pct:.1f}% · 100% 国内物理直连")
        self._update_card(self.card_proxy, f"{prx_gb:.2f} GB", f"占比 {prx_pct:.1f}% · 消耗境外代理配额")

        anom_cnt = len(result["anomalies"])
        if anom_cnt == 0:
            self._update_card(self.card_anomalies, "0 个告警", "未达到告警阈值；采样不能判定请求或重试", "#4ade80")
        else:
            crit_cnt = sum(1 for a in result["anomalies"] if a["level"] in ["CRITICAL", "HIGH"])
            color = "#ef4444" if crit_cnt > 0 else "#fbbf24"
            self._update_card(self.card_anomalies, f"{anom_cnt} 个告警", f"包含 {crit_cnt} 个高危异常！点击查看", color)

        # 填充表格与最近流量速览
        self._populate_latest_banner(result)
        self._populate_category_table(result)
        self._populate_recent_flows_table(result)
        self._populate_anomalies_table(result)
        self._populate_domains_table(result)
        self._populate_ms_audit_table(result)
        self._populate_hourly(result)

        self.lbl_footer.setText(
            f"审计完成 · 数据来源: {result['source_desc']} · "
            f"同步时间: {sync_time_str} · 最新流量记录时间: {latest_flow_full} "
            f"(共 {result.get('total_flow_records', 0)} 条流量采样)"
        )

    def _on_data_error(self, err_msg: str):
        self.progress_bar.setVisible(False)
        self.btn_refresh.setEnabled(True)
        self.lbl_footer.setText(f"拉取失败: {err_msg}")
        self.lbl_sync_meta.setText("⏱️ 同步失败，请检查路由器连接")
        QMessageBox.warning(self, "流量日志获取失败", f"无法获取路由器日志:\n{err_msg}\n\n请检查路由器 SSH (192.168.50.1:1022) 是否开启。")

    def _populate_latest_banner(self, res: dict):
        """在首页顶部展示最近 5 条实时流量记录，让用户一眼看清当前最近的流量数据是哪些"""
        recent = res.get("recent_events", [])
        latest_ts = ClashTrafficEngine.format_iso_ts(res.get("latest_flow_ts", ""), short=False)
        date_str = res.get("date_str", "")
        today_str = datetime.date.today().strftime("%Y-%m-%d")
        is_hist = bool(date_str and date_str != today_str)
        hist_prefix = f"⚠️ <b>当前正在查看历史审计日期 ({date_str})</b> · " if is_hist else ""

        if not recent:
            self.lbl_latest_flows_banner.setText(f"{hist_prefix}📡 <b>最新流量动态</b>: 当前日期暂无明细流量记录。")
            return

        snippets = []
        for ev in recent[:5]:
            t_short = ClashTrafficEngine.format_iso_ts(ev["ts"], short=True)
            kb_or_mb = (
                f"{(ev['bytes'] / (1024 ** 2)):.2f}MB"
                if ev["bytes"] >= 1024 * 512
                else f"{(ev['bytes'] / 1024):.0f}KB"
            )
            tag_color = "#818cf8" if ev["is_proxy"] else "#4ade80"
            tag_txt = "代理" if ev["is_proxy"] else "直连"
            snippets.append(
                f"<span style='color:#94a3b8;'>[{t_short}]</span> "
                f"<b style='color:#f8fafc;'>{ev['domain']}</b> "
                f"<span style='color:{tag_color};'>({tag_txt} {kb_or_mb})</span>"
            )

        joined = " &nbsp;│&nbsp; ".join(snippets)
        self.lbl_latest_flows_banner.setText(
            f"{hist_prefix}📡 <b>最新流量时刻 ({latest_ts}) 最近 5 条流量采样</b> (点击【⏱️ 最近实时流量流水】标签查看全部):<br/>{joined}"
        )

    # -------------------------------------------------------------
    # 填充表格逻辑 (使用 NumericSortTableWidgetItem 支持精确排序)
    # -------------------------------------------------------------
    def _populate_category_table(self, res: dict):
        cats = res["categories"]
        tot_proxy = res["total_proxy"]
        self.table_category.setSortingEnabled(False)
        self.table_category.setRowCount(0)

        # 默认初始排序：按总流量降序
        sorted_cats = sorted(
            cats.items(),
            key=lambda x: x[1]["bytes"],
            reverse=True
        )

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
            raw_last_ts = data.get("last_ts", "")
            last_ts_str = ClashTrafficEngine.format_iso_ts(raw_last_ts, short=True)
            if b >= 1024 ** 3:
                val_str = f"{(b / (1024**3)):.2f} GB"
            else:
                val_str = f"{(b / (1024**2)):.2f} MB"

            pct = -1.0
            pct_str = "-"
            if name != "国内直连 (DIRECT)":
                pct = (b / tot_proxy * 100) if tot_proxy > 0 else 0.0
                pct_str = f"{pct:.1f}%"

            item_name = NumericSortTableWidgetItem(name, name)
            item_name.setForeground(QColor(data.get("color", "#ffffff")))
            item_name.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))

            item_val = NumericSortTableWidgetItem(val_str, b)
            item_val.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_pct = NumericSortTableWidgetItem(pct_str, pct)
            item_pct.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_cnt = NumericSortTableWidgetItem(f"{cnt} 次", cnt)
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_ts = NumericSortTableWidgetItem(last_ts_str, raw_last_ts or "")
            item_ts.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_ts.setForeground(QColor("#38bdf8" if last_ts_str != "-" else "#64748b"))

            item_feat = NumericSortTableWidgetItem(feature_domains.get(name, "-"), feature_domains.get(name, "-"))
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

            item_status = NumericSortTableWidgetItem(status_str, status_str)
            item_status.setForeground(QColor(status_color))
            item_status.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))

            self.table_category.setItem(row, 0, item_name)
            self.table_category.setItem(row, 1, item_val)
            self.table_category.setItem(row, 2, item_pct)
            self.table_category.setItem(row, 3, item_cnt)
            self.table_category.setItem(row, 4, item_ts)
            self.table_category.setItem(row, 5, item_feat)
            self.table_category.setItem(row, 6, item_status)

        self.table_category.setSortingEnabled(True)

    def _populate_recent_flows_table(self, res: dict):
        self._apply_recent_flows_filter()

    def _apply_recent_flows_filter(self):
        if not self._current_result:
            return
        recent_events = self._current_result.get("recent_events", [])
        filter_text = self.edit_recent_filter.text().strip().lower()
        proxy_only = self.btn_recent_proxy_only.isChecked()

        latest_full = ClashTrafficEngine.format_iso_ts(self._current_result.get("latest_flow_ts", ""), short=False)
        self.lbl_recent_summary.setText(
            f"📡 最新流量时间: {latest_full} · 显示最近 {len(recent_events)} 条实时流量流水（可点击表头按发生时间或流量排序）"
        )

        self.table_recent.setSortingEnabled(False)
        self.table_recent.setRowCount(0)
        row = 0
        for ev in recent_events:
            if proxy_only and not ev["is_proxy"]:
                continue
            if filter_text:
                haystack = f"{ev['domain']} {ev['src_ip']} {ev['chain']} {ev['category']}".lower()
                if filter_text not in haystack:
                    continue

            self.table_recent.insertRow(row)
            ts_str = ClashTrafficEngine.format_iso_ts(ev["ts"], short=False)
            item_ts = NumericSortTableWidgetItem(ts_str, ev["ts"])
            item_ts.setForeground(QColor("#38bdf8"))
            item_ts.setFont(QFont("Consolas", 9))

            is_px = ev["is_proxy"]
            item_px = NumericSortTableWidgetItem("🔵 代理" if is_px else "🟢 直连", 1 if is_px else 0)
            item_px.setForeground(QColor("#818cf8" if is_px else "#4ade80"))
            item_px.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_dom = NumericSortTableWidgetItem(ev["domain"], ev["domain"])
            item_dom.setFont(QFont("Consolas", 9, QFont.Weight.Bold))

            item_cat = NumericSortTableWidgetItem(ev["category"], ev["category"])
            item_cat.setForeground(QColor("#cbd5e1"))

            b = ev["bytes"]
            val_str = f"{(b / (1024 ** 2)):.2f} MB" if b >= 1024 * 1024 else f"{(b / 1024):.1f} KB"
            item_tot = NumericSortTableWidgetItem(val_str, b)
            item_tot.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            down_kb = ev["down"] / 1024
            up_kb = ev["up"] / 1024
            du_str = f"↓{down_kb:.0f}K / ↑{up_kb:.0f}K"
            item_du = NumericSortTableWidgetItem(du_str, ev["down"])
            item_du.setForeground(QColor("#94a3b8"))
            item_du.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_ip = NumericSortTableWidgetItem(ev["src_ip"], ev["src_ip"])
            item_ip.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_ch = NumericSortTableWidgetItem(ev["chain"], ev["chain"])
            item_ch.setForeground(QColor("#94a3b8"))

            self.table_recent.setItem(row, 0, item_ts)
            self.table_recent.setItem(row, 1, item_px)
            self.table_recent.setItem(row, 2, item_dom)
            self.table_recent.setItem(row, 3, item_cat)
            self.table_recent.setItem(row, 4, item_tot)
            self.table_recent.setItem(row, 5, item_du)
            self.table_recent.setItem(row, 6, item_ip)
            self.table_recent.setItem(row, 7, item_ch)
            row += 1
            if row >= 250:
                break

        self.table_recent.setSortingEnabled(True)

    def _populate_anomalies_table(self, res: dict):
        anomalies = res["anomalies"]
        self.table_anomalies.setSortingEnabled(False)
        self.table_anomalies.setRowCount(0)

        if not anomalies:
            self.lbl_radar_summary.setText("🛡️ <b>雷达智能诊断</b>: 所选采样未达到已配置告警条件；采样不能覆盖全部流量，也不能判定请求次数或重试。")
            self.lbl_radar_summary.setStyleSheet("background: #14532d; border: 1px solid #16a34a; padding: 10px; border-radius: 6px; font-size: 13px; color: #bbf7d0;")
            self.table_anomalies.setSortingEnabled(True)
            return

        crit_cnt = sum(1 for a in anomalies if a["level"] in ["CRITICAL", "HIGH"])
        summary_text = f"🚨 <b>雷达智能诊断</b>: 共捕捉到 <b>{len(anomalies)}</b> 项流量与策略提示（其中 <b>{crit_cnt}</b> 起高危/严重），详见下方处置建议："
        self.lbl_radar_summary.setText(summary_text)
        self.lbl_radar_summary.setStyleSheet("background: #450a0a; border: 1px solid #dc2626; padding: 10px; border-radius: 6px; font-size: 13px; color: #fecaca;")

        level_weight = {"CRITICAL": 3, "HIGH": 2, "MEDIUM": 1, "LOW": 0}
        for row, a in enumerate(anomalies):
            self.table_anomalies.insertRow(row)

            level = a["level"]
            level_color = "#ef4444" if level in ["CRITICAL", "HIGH"] else "#f59e0b"
            item_level = NumericSortTableWidgetItem(f"● {level}", level_weight.get(level, 0))
            item_level.setForeground(QColor(level_color))
            item_level.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))

            item_type = NumericSortTableWidgetItem(a["type"], a["type"])
            item_dom = NumericSortTableWidgetItem(a["domain"], a["domain"])
            item_dom.setFont(QFont("Consolas", 9, QFont.Weight.Bold))

            mb = a["traffic_mb"]
            val_str = f"{(mb/1024):.2f} GB" if mb >= 1024 else f"{mb:.2f} MB"
            item_val = NumericSortTableWidgetItem(val_str, mb)
            item_val.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_cnt = NumericSortTableWidgetItem(f"{a['conns']} 次", a["conns"])
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            raw_last_ts = a.get("last_ts", "")
            last_ts_str = ClashTrafficEngine.format_iso_ts(raw_last_ts, short=True)
            item_ts = NumericSortTableWidgetItem(last_ts_str, raw_last_ts)
            item_ts.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_ts.setForeground(QColor("#38bdf8"))

            full_desc = f"{a['desc']} ➔ 建议: {a['action']}"
            item_desc = NumericSortTableWidgetItem(full_desc, full_desc)

            self.table_anomalies.setItem(row, 0, item_level)
            self.table_anomalies.setItem(row, 1, item_type)
            self.table_anomalies.setItem(row, 2, item_dom)
            self.table_anomalies.setItem(row, 3, item_val)
            self.table_anomalies.setItem(row, 4, item_cnt)
            self.table_anomalies.setItem(row, 5, item_ts)
            self.table_anomalies.setItem(row, 6, item_desc)

        self.table_anomalies.setSortingEnabled(True)

    def _populate_domains_table(self, res: dict):
        self._apply_domain_filter()

    def _apply_domain_filter(self):
        if not self._current_result:
            return
        domain_map = self._current_result["domain_map"]
        filter_text = self.edit_filter.text().strip().lower()
        proxy_only = self.btn_toggle_proxy_only.isChecked()

        # 默认按总流量降序
        sorted_domains = sorted(domain_map.items(), key=lambda x: x[1][0], reverse=True)

        self.table_domains.setSortingEnabled(False)
        self.table_domains.setRowCount(0)
        row = 0
        for dom, item in sorted_domains:
            b, down, up, cnt, chains, ips, is_px, last_ts = item
            if proxy_only and not is_px:
                continue

            if filter_text:
                match = (filter_text in dom.lower()) or any(filter_text in ip for ip in ips)
                if not match:
                    continue

            self.table_domains.insertRow(row)
            item_dom = NumericSortTableWidgetItem(dom, dom)
            item_dom.setFont(QFont("Consolas", 9))

            item_px = NumericSortTableWidgetItem("🔵 代理" if is_px else "🟢 直连", 1 if is_px else 0)
            item_px.setForeground(QColor("#818cf8" if is_px else "#4ade80"))
            item_px.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_tot = NumericSortTableWidgetItem(f"{(b / (1024**2)):.2f}", b)
            item_tot.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_down = NumericSortTableWidgetItem(f"{(down / (1024**2)):.2f}", down)
            item_down.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_up = NumericSortTableWidgetItem(f"{(up / (1024**2)):.2f}", up)
            item_up.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_cnt = NumericSortTableWidgetItem(str(cnt), cnt)
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            last_ts_str = ClashTrafficEngine.format_iso_ts(last_ts, short=True)
            item_ts = NumericSortTableWidgetItem(last_ts_str, last_ts or "")
            item_ts.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_ts.setForeground(QColor("#38bdf8"))

            chain_str = ", ".join(list(chains)[:2])
            item_ch = NumericSortTableWidgetItem(chain_str, chain_str)
            item_ch.setForeground(QColor("#94a3b8"))

            self.table_domains.setItem(row, 0, item_dom)
            self.table_domains.setItem(row, 1, item_px)
            self.table_domains.setItem(row, 2, item_tot)
            self.table_domains.setItem(row, 3, item_down)
            self.table_domains.setItem(row, 4, item_up)
            self.table_domains.setItem(row, 5, item_cnt)
            self.table_domains.setItem(row, 6, item_ts)
            self.table_domains.setItem(row, 7, item_ch)
            row += 1
            if row >= 200:  # 限制展示前 200 条保持丝滑
                break

        self.table_domains.setSortingEnabled(True)

    def _populate_ms_audit_table(self, res: dict):
        ms_map = res["ms_audit_map"]
        self.table_ms.setSortingEnabled(False)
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
        for row, (dom, (b, cnt, chains, ips, is_violation, last_ts)) in enumerate(sorted_ms):
            self.table_ms.insertRow(row)

            item_dom = NumericSortTableWidgetItem(dom, dom)
            item_dom.setFont(QFont("Consolas", 9))

            if is_violation:
                item_st = NumericSortTableWidgetItem("🚨 违规走代理", 1)
                item_st.setForeground(QColor("#ef4444"))
            else:
                item_st = NumericSortTableWidgetItem("🛡️ 100% 直连", 0)
                item_st.setForeground(QColor("#4ade80"))
            item_st.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
            item_st.setTextAlignment(Qt.AlignmentFlag.AlignCenter)

            item_val = NumericSortTableWidgetItem(f"{(b / (1024**2)):.2f}", b)
            item_val.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            item_cnt = NumericSortTableWidgetItem(f"{cnt} 次", cnt)
            item_cnt.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            last_ts_str = ClashTrafficEngine.format_iso_ts(last_ts, short=True)
            item_ts = NumericSortTableWidgetItem(last_ts_str, last_ts or "")
            item_ts.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            item_ts.setForeground(QColor("#38bdf8"))

            item_ch = NumericSortTableWidgetItem(", ".join(list(chains)), ", ".join(list(chains)))
            item_ch.setForeground(QColor("#94a3b8"))

            item_ips = NumericSortTableWidgetItem(", ".join(list(ips)), ", ".join(list(ips)))
            item_ips.setForeground(QColor("#cbd5e1"))

            self.table_ms.setItem(row, 0, item_dom)
            self.table_ms.setItem(row, 1, item_st)
            self.table_ms.setItem(row, 2, item_val)
            self.table_ms.setItem(row, 3, item_cnt)
            self.table_ms.setItem(row, 4, item_ts)
            self.table_ms.setItem(row, 5, item_ch)
            self.table_ms.setItem(row, 6, item_ips)

        self.table_ms.setSortingEnabled(True)
