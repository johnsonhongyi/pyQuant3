import re
import pandas as pd
import numpy as np
from datetime import datetime
from typing import Any, Optional, Union, Callable
from typing import Tuple,List,Dict
from JohnsonUtil import LoggerFactory
import logging
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
import threading

try:
    from tk_gui_modules.window_mixin import WindowMixin
except ImportError:
    WindowMixin = None

from query_engine_util import query_engine, PandasQueryEngine

# 获取或创建日志记录器
logger: logging.Logger = LoggerFactory.getLogger("instock_TK.StockLogic")

def safe_values(val: Any) -> Any:
    """
    获取 Series 或 DataFrame 类似对象的 values 属性 (numpy.ndarray)。
    如果输入已经是 numpy.ndarray 或其他无 values 属性的对象，则直接返回自身。
    """
    if hasattr(val, 'values'):
        return val.values
    return val

# === 全系统统一概念与板块黑名单过滤系统 (整合 popularity_resonance, bidding_momentum, signal_dashboard 等各模块规则) ===
SYSTEM_SECTOR_BLACKLIST: set[str] = {
    # 互联互通与交易通道
    "深股通", "港股通", "沪股通", "北向资金", "南向资金", "融资融券", "转融券", "转融通", "转融券标的", 
    "含可转债", "高股息", "红利低波", "微盘股", "破净股", "破发股", "低价股", "百元股", "中字头", "中字头股票", "中特估", "同花顺中特估100", "中特估100",
    # 汇率与宏观贸易泛标签（非实体产业主线，重点过滤）
    "人民币贬值受益", "人民币贬值受益概念", "人民币升值受益", "外贸受益", "出口退税", "外贸概念",
    # 机构持仓与主力分类
    "机构重仓", "基金重仓", "基金新增", "社保重仓", "QFII重仓", "险资重仓", "外资背景", "外资持股", 
    "证金持股", "汇金持股", "国家队持股", "地方政府平台", "央企控股", "券商重仓", "核心资产",
    # 资本运作、金融操作与所有制泛属性
    "国企改革", "央企国企改革", "央企改革", "地方国资", "地方国企改革", "地方国资委", "国资委", "国企", "央企",
    "地方国企", "上海国企改革", "深圳国企改革", "地方国资平台", "央企国资改革",
    "军工改革", "壳资源", "股权激励", "股权转让", "资产重组", "债转股", "混改", "员工持股",
    "回购增持再贷款", "回购增持", "股份回购", "股票回购", "回购股份", "增持回购", "回购", "增持",
    # 大盘指数与成分股分类
    "MSCI", "MSCI中国", "MSCI概念", "富时罗素", "富时概念", "富时罗素概念股", "标普概念", "标普道琼斯", 
    "标普道琼斯A股", "标普道琼斯纳指", "剔除纳斯", "沪深300", "沪深300股", "中证500", "中证800", "中证1000", 
    "中证2000", "上证180", "上证180股", "上证50", "上证50股", "上证380", "深证成指", "深成指", "深成指股", 
    "深成500", "创业板综", "创业板设", "创业板50", "创业300股", "科创板", "科创50", "含HS300", "新三板", 
    "参股新三板", "成分股", "成份股", "A股", "B股", "AH股", "茅指数", "宁组合",
    "同花顺漂亮100", "漂亮100", "同花顺果链", "同花顺出海50", "出海50", "出海概念", "同花顺微盘股", "同花顺精选",
    # 参股金融与泛投资
    "参股金融", "参股银行", "参股券商", "参股保险",
    # 行情状态与历史表现
    "昨日涨停", "昨日触板", "昨日首板", "昨日连板", "昨日大涨", "前期强势", "超跌反弹", "创历史新高", 
    "近期新高", "次新股", "新股与次新股", "高送转", "送转", "送转股份", "业绩补偿",
    # 业绩周期与财报预告
    "预盈预增", "预亏预减", "业绩预增", "预增", "预亏", "预降预亏", "半年报预增", "年报预增", 
    "一季报预增", "三季报预增", "中报", "中报送转", "季报", "年报", "一季报", "三季报", "扭亏为盈", 
    # 纯地理区域与行政规划泛属性 (非产业主线，杜绝海峡两岸/西部大开发等由于个股异动误冲主线)
    "海峡两岸", "两岸自贸", "平潭发展", "福建自贸区", "西部大开发", "东北振兴", "成渝特区", "成渝经济区", "成渝自贸区",
    "雄安新区", "京津冀一体化", "京津冀", "长三角一体化", "长三角", "珠三角", "粤港澳大湾区", "粤港澳",
    "海南自贸港", "海南自贸区", "北部湾自贸区", "自贸区", "一带一路", "中俄贸易", "中韩自贸", "中日韩自贸",
    # ST、风险警示与退市监管
    "ST板块", "退市整理", "*ST板块", "ST股", "*ST股", "ST", "*ST", "摘帽", "风险警示", "退市风险", "退市",
    # 通用无意义占位符
    "其它", "其他", "未知", "未分类", "默认", "综合", "概念", "板块", "0", "0.0", "--", "-"
}

# 兼容历史命名
NOISE_CONCEPTS = SYSTEM_SECTOR_BLACKLIST
SECTOR_BLACKLIST = SYSTEM_SECTOR_BLACKLIST
GENERIC_KEYWORDS = list(SYSTEM_SECTOR_BLACKLIST)

# 泛概念特征关键词 (模糊匹配)
NOISE_KEYWORDS = (
    "改革", "股通", "成指", "重仓", "持股", "融资", "昨日", "送转", "转债", 
    "指数", "成分", "中报", "预增", "业绩", "季报", "年报", "预盈", "预亏", "主题", "计划", 
    "战略", "预期", "回购", "增持", "退市", "警示", "摘帽", "破净", "微盘", "低价股", 
    "国资", "央企", "融通", "融券", "中特估", "两岸", "自贸区", "自贸港", "大开发",
    "贬值受益", "升值受益", "漂亮100", "出海50"
)

# 真实产业与主线题材保护白名单 (优先保护，绝不误杀)
REAL_CONCEPT_KEYWORDS = [
    "半导体", "AI", "人工智能", "机器人", "光伏", "锂电", "固态电池", "医药", "创新药", "芯片", "5G", "储能",
    "新能源", "军工", "卫星", "商业航天", "航天", "汽车", "智能驾驶", "车联网", "算力", "氢能", "量子", "云计算",
    "电商", "跨境电商", "游戏", "消费电子", "数据要素", "数据安全", "网络安全", "信息安全", "大模型", "信创",
    "华为", "苹果", "特斯拉", "电网", "智能电网", "特高压", "柔性直流输电", "风电", "核电", "新材料", "超硬材料", 
    "培育钻石", "金刚石", "低空经济", "光刻机", "光刻胶", "服务器", "液冷", "光模块", "CPO", "PCB",
    "先进封装", "存储芯片", "铜缆高速连接", "人造肉", "流感", "中药", "化学制药", "医疗器械",
    "调味品", "食品饮料", "新型烟草", "电子烟", "香精香料", "水泥建材", "包装印刷",
    "减速器", "无人驾驶", "毫米波雷达", "激光雷达", "汽车零部件", "汽车电子", "新能源汽车", "华为汽车",
    "智能座舱", "一体化压铸", "人形机器人", "具身智能", "机器视觉", "脑机接口", "飞行汽车", "可控核聚变",
    "超导概念", "MR", "混合现实", "虚拟现实", "苹果概念", "小米概念", "比亚迪概念"
]

def is_generic_concept(concept_name: Any) -> bool:
    """识别是否为泛概念（需过滤）"""
    if concept_name is None:
        return True
    s = str(concept_name).strip()
    if not s or len(s) < 2 or len(s) > 25 or s.isdigit():
        return True

    # 1. 绝对 ST / 退市识别 (包括 *ST, ST, ST板块, *ST板块, 前缀或后缀ST)
    s_upper = s.upper()
    if s_upper in ("ST", "*ST", "SST", "S*ST", "ST板块", "*ST板块", "ST股", "*ST股"):
        return True
    if s_upper.startswith(("*ST", "ST", "SST", "S*ST")):
        return True

    # 2. 精确命中黑名单
    if s in SYSTEM_SECTOR_BLACKLIST or s_upper in SYSTEM_SECTOR_BLACKLIST:
        return True

    # 3. 强噪声复合关键词拦截 (回购增持、国企改革衍生、区域规划、监管标签、汇率被动概念等绝对泛概念，不予豁免)
    strong_noise_patterns = (
        "国企改革", "央企改革", "国资改革", "回购增持", "增持再贷款", "股份回购",
        "深股通", "沪股通", "港股通", "融资融券", "转融通", "破净股", "微盘股", "退市整理",
        "海峡两岸", "西部大开发", "长三角", "珠三角", "一带一路", "雄安新区", "自贸区", "自贸港",
        "人民币贬值", "人民币升值", "贬值受益", "升值受益", "漂亮100", "出海50", "出口退税"
    )
    if any(snp in s for snp in strong_noise_patterns):
        return True

    # 4. 白名单保护 (仅当未命中强噪声时生效)
    for k in REAL_CONCEPT_KEYWORDS:
        if k in s:
            return False

    # 5. 关键字模糊判定
    if any(k in s for k in NOISE_KEYWORDS):
        return True

    # 6. 黑名单词根判定
    for bad in SYSTEM_SECTOR_BLACKLIST:
        if len(bad) >= 3 and bad in s:
            return True

    return False

# 统一别名
is_noise_concept = is_generic_concept
is_noise_sector = is_generic_concept


def combine_industry_and_category(category: Any, industry: Any) -> str:
    """
    将个股的行业分类 (industry) 与真实概念 (category) 深度融合为统一的板块字符串 (SSOT)
    让真实的实体行业（如 '调味品', '光伏设备', '半导体', '水泥建材'）优先置顶，与高价值概念互补共振
    :param category: 概念标签字符串 (如 '人造肉;烟草概念;新型烟草')
    :param industry: 行业名称 (如 '调味品' 或 '食品饮料-调味品')
    :return: 规范的分号分隔板块字符串 (如 '调味品;人造肉;新型烟草')
    """
    ind_name = ""
    if industry:
        s_ind = str(industry).strip()
        if s_ind and s_ind.lower() not in ('0', '0.0', 'none', 'nan', 'null', '--', '-', '未知', '其它', '其他'):
            # 处理行业层级 (如 "食品饮料-调味发酵品" 取 "调味品" 或末级)
            if '-' in s_ind:
                s_ind = s_ind.split('-')[-1].strip()
            elif '>' in s_ind:
                s_ind = s_ind.split('>')[-1].strip()
            # 规范化调味发酵品 -> 调味品
            if "调味" in s_ind:
                s_ind = "调味品"
            if s_ind and not is_generic_concept(s_ind):
                ind_name = s_ind

    valid_cats = extract_meaningful_sectors(category)
    combined = []
    seen = set()
    if ind_name and ind_name not in seen:
        combined.append(ind_name)
        seen.add(ind_name)
    for c in valid_cats:
        # 若 c 中含有概念二字，剥离或规范化
        if c not in seen:
            combined.append(c)
            seen.add(c)
    return ";".join(combined)


def extract_meaningful_sectors(sec_str: Any) -> List[str]:
    """
    从复合概念/板块字符串中清洗并提取所有具备明确产业题材价值的实体板块列表 (SSOT)
    彻底过滤 "国企改革", "ST板块", "深股通", "回购增持再贷款" 等无明确信息的泛概念/噪声概念
    :param sec_str: 原始板块概念字符串 (如 "ST板块;深股通;网络安全;信息安全;华为概念")
    :return: 有序的有效实体板块列表 (如 ["网络安全", "信息安全", "华为概念"])
    """
    if not sec_str:
        return []
    s = str(sec_str).strip()
    if not s or s.lower() in ('0', '0.0', 'none', 'nan', 'null', '--', '-', '未知', '其它', '其他'):
        return []

    # 兼容分号、逗号、顿号、加号、竖线等多种分隔符
    delimiters = [';', '；', ',', '，', '、', '+', '|']
    norm_s = s
    for d in delimiters[1:]:
        norm_s = norm_s.replace(d, ';')

    raw_list = [item.strip() for item in norm_s.split(';') if item.strip()]
    meaningful = []
    seen = set()
    for item in raw_list:
        if item in seen:
            continue
        seen.add(item)
        if not is_generic_concept(item):
            meaningful.append(item)
    return meaningful


def get_most_valuable_sector(
    sec_str: Any,
    top_sectors: Optional[List[Union[str, Dict[str, Any]]]] = None,
    industry: str = "",
    is_index: bool = False,
    default: str = "主流活跃"
) -> str:
    """
    为个股或标的智能选定最具有代表性的明确高价值板块名称 (SSOT)
    层层优选机制：
    1. 大盘综合指数/ETF 优先判定 -> 返回 "综合指数/ETF"
    2. 从复合概念中提取有效实体概念列表 (彻底剔除国企改革、ST板块、深股通等泛概念)
    3. 核心主线共振优先：若有效概念命中了当前的 Top 核心主线，优先返回命中的核心主线板块
    4. 实体产业白名单优先：若未命中核心主线，优先返回命中实体产业白名单的细分赛道 (如芯片、光伏、低空经济、网络安全等)
    5. 概念首选：返回首个有效的实体概念
    6. 细分行业兜底：若概念全为泛概念或为空，且有明确细分行业 (industry)，返回细分行业 (过滤后)
    7. 最终兜底：返回 default (默认 "主流活跃")
    绝对绝不返回 "国企改革"、"ST板块"、"回购增持再贷款" 等泛概念！
    """
    if is_index:
        return "综合指数/ETF"

    # 提取有效概念列表
    valid_secs = extract_meaningful_sectors(sec_str)

    # 规范化 top_sectors 列表
    top_names: List[str] = []
    if top_sectors:
        for item in top_sectors:
            if isinstance(item, str):
                t_name = item.strip()
            elif isinstance(item, dict):
                t_name = str(item.get("name", "")).strip()
            else:
                t_name = ""
            if t_name and not is_generic_concept(t_name):
                top_names.append(t_name)

    # 1. 核心主线共振优先匹配
    if top_names and valid_secs:
        for tn in top_names:
            for vs in valid_secs:
                if tn == vs or tn in vs or vs in tn:
                    return tn

    # 2. 实体产业题材白名单优先匹配
    if valid_secs:
        for vs in valid_secs:
            for kw in REAL_CONCEPT_KEYWORDS:
                if kw in vs:
                    return vs
        # 若未命中白名单，返回第 1 个有效实体概念
        return valid_secs[0]

    # 3. 细分行业兜底 (申万/通达信行业，如 "软件开发", "光学光电子", "专用设备")
    if industry:
        ind_clean = str(industry).strip()
        if ind_clean and not is_generic_concept(ind_clean) and ind_clean not in ('0', '0.0', 'none', 'nan', '--'):
            # 若行业名包含层级（如 "信息技术-软件开发"），取末级细分行业
            if '-' in ind_clean:
                ind_clean = ind_clean.split('-')[-1].strip()
            elif '>' in ind_clean:
                ind_clean = ind_clean.split('>')[-1].strip()
            if ind_clean and not is_generic_concept(ind_clean):
                return ind_clean

    return default


def filter_concepts(cat_dict: dict[str, Any]) -> dict[str, Any]:
    """批量过滤概念字典，仅保留真实产业题材"""
    res: dict[str, Any] = {}
    for k, v in cat_dict.items():
        if is_generic_concept(k):
            continue
        if isinstance(v, (list, set, tuple)) and (len(v) > 500 or len(v) < 2):
            continue
        res[k] = v
    return res

def ensure_parentheses_balanced(expr: str) -> str:
    """自动补齐括号并确保外层有括号"""
    expr = expr.strip()
    left_count = expr.count("(")
    right_count = expr.count(")")

    if left_count > right_count:
        expr += ")" * (left_count - right_count)
    elif right_count > left_count:
        expr = "(" * (right_count - left_count) + expr

    if not (expr.startswith("(") and expr.endswith(")")):
        expr = f"({expr})"
    return expr

def remove_invalid_conditions(query: str, invalid_cols: list[str]) -> str:
    """从 query 表达式中剔除包含无效列的条件"""
    query = re.sub(r'\s+', ' ', query).strip()
    for col in invalid_cols:
        pattern: str = (
            rf'(\b(and|or)\s+[^()]*\b{col}\b[^()]*?)'
            rf'|(\([^()]*\b{col}\b[^()]*\))'
            rf'|([^()]*\b{col}\b[^()]*\s+(and|or))'
            rf'|([^()]*\b{col}\b[^()]*)'
        )
        query = re.sub(pattern, lambda m: "", query, flags=re.IGNORECASE)

    query = re.sub(r'\s+(and|or)\s+(\)|$)', ' ', query)
    query = re.sub(r'(\(|^)\s*(and|or)\s+', ' ', query)
    query = re.sub(r'\s{2,}', ' ', query).strip()

    open_count: int = query.count("(")
    close_count: int = query.count(")")
    if open_count > close_count:
        query += ")" * (open_count - close_count)
    elif close_count > open_count:
        query = "(" * (close_count - open_count) + query
    return query


# def extract_columns(expr: str) -> set[str]:
#     """
#     从条件表达式中提取列名
#     """
#     tokens = re.findall(r"[A-Za-z_]\w*", expr)
#     keywords = {
#         "and", "or", "not", "True", "False"
#     }
#     return {t for t in tokens if not t.isupper() and t not in keywords}

RESERVED_SQL_FUNCS = {
    "GREATEST", "LEAST", "MAX", "MIN", "ABS", 
    "greatest", "least", "max", "min", "abs",
    "np", "pd", "df", "self"
}




def extract_columns(expr: str) -> list:
    """
    从条件表达式中提取列名，保持出现顺序并去重。
    """
    tokens = re.findall(r"\b[a-zA-Z_][a-zA-Z0-9_]*\b", expr)
    keywords = {"and", "or", "not", "True", "False"}
    # 保持顺序去重
    seen = set()
    res = []
    for t in tokens:
        if t not in keywords and t not in RESERVED_SQL_FUNCS and not re.fullmatch(r"e\d+", t):
            if t not in seen:
                res.append(t)
                seen.add(t)
    return res

def eval_condition(row: dict, expr: str) -> Tuple[bool, Optional[str]]:
    # 构建执行上下文，支持 SQL 风格函数
    def _greatest(*args): return np.maximum.reduce(args) if args else None
    def _least(*args): return np.minimum.reduce(args) if args else None
    
    eval_ctx = {
        'GREATEST': _greatest, 'LEAST': _least, 'MAX': _greatest, 'MIN': _least, 'ABS': np.abs,
        'greatest': _greatest, 'least': _least, 'max': _greatest, 'min': _least, 'abs': np.abs,
        'np': np, 'pd': pd
    }
    try:
        # 在 eval 时，row 会作为 locals 被搜索，eval_ctx 作为 globals
        return bool(eval(expr, eval_ctx, row)), None
    except Exception as e:
        return False, str(e)

def test_code_query(df_code: Any, queries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    results = []
    if df_code.empty:
        return [{"error": "df_code is empty"}]

    ctx = query_engine._prepare_context(df_code)
    row = {}
    for k, v in ctx.items():
        if isinstance(v, pd.Series):
            if not v.empty:
                val = v.iloc[-1]
                row[k] = val.item() if hasattr(val, 'item') and not isinstance(val, (str, bytes)) else val
        elif isinstance(v, pd.DataFrame):
            if not v.empty:
                val = v.iloc[-1, 0]
                row[k] = val.item() if hasattr(val, 'item') and not isinstance(val, (str, bytes)) else val
        else:
            row[k] = v

    for col in df_code.columns:
        val = df_code[col].iloc[-1]
        val_clean = val.item() if hasattr(val, 'item') and not isinstance(val, (str, bytes)) else val
        row[str(col)] = val_clean
        if isinstance(col, tuple):
            row[f"{col[0]}_{col[1]}"] = val_clean
            row[f"{col[1]}_{col[0]}"] = val_clean

    if isinstance(queries, str):
        queries = [{"expr": queries}]
    for que in queries:
        logger.debug(f'que: {que}')
        # 🚀 [NEW] 对原始表达式进行预处理，确保支持 ( "a" "b" ) 结构及剥离注释
        expr = query_engine._preprocess_query(que["expr"])
        cols = extract_columns(expr)
        missing_cols = [c for c in cols if c not in row]

        if missing_cols:
            res_item = {
                "expr": expr,
                "ok": False,
                "reason": "missing_columns",
                "missing": missing_cols
            }
            if isinstance(que, dict):
                if "name" in que:
                    res_item["name"] = que["name"]
                if "period" in que:
                    res_item["period"] = que["period"]
            results.append(res_item)
            continue

        # 逐子条件拆分 (使用 query_engine 统一的智慧拆分逻辑，确保括号嵌套与 OR 分支能平铺展示)
        sub_conditions = query_engine.split_sub_conditions(expr)
        sub_results = []
        
        # [NEW] 整体判定分离：总判定由原始表达式直接 eval 得到，详情列表仅由拆分器生成的子块构成
        all_ok, _ = eval_condition(row, expr)
        
        for cond in sub_conditions:
            ok, err = eval_condition(row, cond)
            sub_results.append({
                "condition": cond,
                "ok": ok,
                "values": {c: row[c] for c in extract_columns(cond)}
            })

        res_item = {
            "expr": expr,
            "ok": all_ok,
            "reason": "pass" if all_ok else "condition_failed",
            "sub_conditions": sub_results,
            "full_data": row
        }
        if isinstance(que, dict):
            if "name" in que:
                res_item["name"] = que["name"]
            if "period" in que:
                res_item["period"] = que["period"]
        results.append(res_item)

    return results

def generate_channel_strategy_text(row: Union[dict, pd.Series], df_code: Optional[pd.DataFrame] = None) -> str:
    """
    根据股票数据行的自动通道指标，自动生成实盘具体操作指引 (策略执行标准)
    可以直接利用 df_all / row 中自带的全部通道数据切片进行读取与生成，无需重新计算。
    【多周期支持】：优先按从小到大周期 ('d' -> '2d' -> '3d' -> 'w' -> 'm') 匹配有效通道数据（使用最小周期做通道策略）。
    """
    if isinstance(row, pd.Series):
        row = row.to_dict()
    elif not isinstance(row, dict):
        row = {}

    # 如果 row 里完全没有通道数据，尝试从 df_code 的最后一行中提取（无需重算）
    if df_code is not None and not df_code.empty:
        last_c = df_code.iloc[-1]
        for col in ['close', 'ch_upper', 'ch_mid', 'ch_lower', 'ch_slope', 'ch_slope_deg', 'ch_pos', 'ch_pattern', 'ch_anchor_high_price', 'ch_anchor_low_price', 'ch_tc2', 'ch_bc2', 'ch_nod']:
            cur_v = row.get(col)
            is_cur_invalid = (cur_v is None) or (pd.isna(cur_v)) or (col == 'ch_upper' and float(cur_v or 0) <= 0.05)
            if col in last_c and (col not in row or is_cur_invalid):
                val = last_c[col]
                row[col] = val.item() if hasattr(val, 'item') and not isinstance(val, (str, bytes)) else val

    # 寻找包含有效通道数据的最小周期后缀 ('', 'd', '2d', '3d', 'w', 'm', '3m', '45d', '3M')
    period_candidates = ['', 'd', '2d', '3d', 'w', 'm', '3m', '45d', '3M']
    selected_suffix = None
    
    for suf in period_candidates:
        key_up = f"ch_upper_{suf}" if suf else "ch_upper"
        key_lo = f"ch_lower_{suf}" if suf else "ch_lower"
        val_up = row.get(key_up, 0.0)
        val_lo = row.get(key_lo, 0.0)
        try:
            up_f = float(val_up) if val_up is not None and not pd.isna(val_up) else 0.0
            lo_f = float(val_lo) if val_lo is not None and not pd.isna(val_lo) else 0.0
        except Exception:
            up_f, lo_f = 0.0, 0.0
        if up_f > 0.05 and lo_f > 0.01 and up_f > lo_f:
            selected_suffix = suf
            break

    # 🛡️ 自愈降级：若各周期通道指标均无效，但具备股票代码，尝试读取日线实时重算
    if selected_suffix is None:
        code_val = row.get('code')
        if code_val:
            try:
                from JSONData.tdx_data_Day import get_tdx_Exp_day_to_df
                code_str = str(code_val).strip().zfill(6)
                df_calc = get_tdx_Exp_day_to_df(code_str)
                if df_calc is not None and not df_calc.empty and 'ch_upper' in df_calc.columns:
                    last_calc = df_calc.iloc[-1]
                    if float(last_calc.get('ch_upper', 0.0)) > 0.05:
                        for col in ['close', 'ch_upper', 'ch_mid', 'ch_lower', 'ch_slope', 'ch_slope_deg', 'ch_pos', 'ch_pattern', 'ch_anchor_high_price', 'ch_anchor_low_price', 'ch_tc2', 'ch_bc2', 'ch_nod']:
                            if col in last_calc:
                                row[col] = last_calc[col]
                        selected_suffix = ''
            except Exception:
                pass

    # 🛡️ 外推停画自愈降级：若通道因向右外推超出范围停画 (NaN)，但具备有效极值锚定价格与通道方向
    if selected_suffix is None:
        try:
            ah = float(row.get('ch_anchor_high_price', row.get('ch_upper_price', 0.0)) or 0.0)
            al = float(row.get('ch_anchor_low_price', row.get('ch_lower_price', 0.0)) or 0.0)
            cd = row.get('ch_dir')
            if ah > al > 0.01 and cd is not None and not pd.isna(cd):
                selected_suffix = ''
        except Exception:
            pass

    if selected_suffix is None:
        return ""

    def get_val(base_col, default=0.0):
        key = f"{base_col}_{selected_suffix}" if selected_suffix else base_col
        v = row.get(key)
        if v is None:
            v = row.get(base_col, default)
        try:
            return float(v) if v is not None else float(default)
        except Exception:
            return float(default)

    close_p = get_val('close', row.get('now', row.get('trade', 0.0)))
    upper_p = get_val('ch_upper', 0.0)
    mid_p = get_val('ch_mid', 0.0)
    lower_p = get_val('ch_lower', 0.0)

    # 🛡️ 通达信停画自愈：若通道线由于向右外推超出限制而停画 (NaN / <=0.05)，使用通道波段锚定极值价格自愈
    anchor_h = get_val('ch_anchor_high_price', get_val('ch_upper_price', 0.0))
    anchor_l = get_val('ch_anchor_low_price', get_val('ch_lower_price', 0.0))
    if (upper_p <= 0.05 or lower_p <= 0.01) and (anchor_h > anchor_l > 0.01):
        upper_p = anchor_h
        lower_p = anchor_l
        mid_p = (upper_p + lower_p) / 2.0

    # 🛡️ 通达信停画自愈：当中轨跌破最低限制而在主图停画 (NaN / <=0.05) 时，若上轨与下轨有效，使用几何中轴 (upper + lower) / 2
    if mid_p <= 0.05 and upper_p > lower_p > 0.01:
        mid_p = (upper_p + lower_p) / 2.0
    
    # 动态实时重算通道百分位 (杜绝因静态缓存导致的盘中涨停/大跌位置失真)
    if upper_p > lower_p and (upper_p - lower_p) > 0.01 and close_p > 0:
        pos = (close_p - lower_p) / (upper_p - lower_p) * 100.0
    else:
        pos = get_val('ch_pos', 0.0)

    # 提取通达信权威通道方向与支撑线指标
    ch_dir = int(get_val('ch_dir', 1))
    supp_p = get_val('ch_supp_price', 0.0)
    supp_slope_deg = get_val('ch_supp_slope_deg', 0.0)
    pattern = 1 if ch_dir == 1 else -1

    # 🛡️ 严格的通道三轨与指标健康防呆校验 (彻底杜绝除零溢出、0.01塌缩及严重脱节坏数据)
    if upper_p <= 0.05 or mid_p <= 0.05 or lower_p <= 0.01:
        return ""
    if upper_p <= lower_p or (upper_p - lower_p) <= 0.01:
        return ""
    # 相对位置数值溢出拦截 (正常范围为 -100% ~ 200%)
    if pos > 500.0 or pos < -500.0:
        return ""
    # 价格与三轨脱节拦截 (通道轨不应偏离当前股价超过合理范围)
    if close_p > 0.5:
        if upper_p < close_p * 0.25 or lower_p > close_p * 4.0:
            return ""

    p_tag = selected_suffix.upper() if selected_suffix else "日线"
    lines = []
    lines.append("==================================================")
    lines.append(f"=== 🎯 自动通道实战策略计划与操作指引 ({p_tag}最小周期) ===")
    lines.append("==================================================")
    lines.append(f"最新收盘价: {close_p:.2f} 元 (ch_pos = {pos:.1f}%)")
    lines.append(f"通道三轨: 上轨 = {upper_p:.2f} 元 | 中轨 = {mid_p:.2f} 元 | 下轨 = {lower_p:.2f} 元")
    if supp_p > 0.05:
        is_broken = close_p < supp_p * 0.985
        status_icon = "⚠️ 已跌破" if is_broken else ("🟢 站稳" if close_p >= supp_p else "🟡 临界")
        deg_str = f"+{supp_slope_deg:.1f}°" if supp_slope_deg > 0 else f"{supp_slope_deg:.1f}°"
        res_info = f"上涨支撑线: {supp_p:.2f} 元 (角度: {deg_str}) | 状态: {status_icon}"
        if not is_broken and ch_dir == 1 and abs(lower_p - supp_p) / max(lower_p, 0.01) < 0.05:
            res_info += " ★ 下轨双共振!"
        lines.append(res_info)
    lines.append("-" * 50)

    if pos > 100.0:
        lines.append("【多空方向】: 🔥 强多头 (突破上轨加速浪)")
        lines.append("【操作选择】: 【做多 - 突破加速单 / 回踩上轨低吸】")
        lines.append("\n【实盘路线图指引】:")
        lines.append(f"  ├─ 低吸/买入: 回踩上轨 {upper_p:.2f} ~ {upper_p*1.02:.2f} 元附近企稳建仓")
        lines.append(f"  ├─ 持股/观望: 上不设限，目标看前高 (ch_pos > 100%)")
        lines.append(f"  └─ 止损/离场: 有效跌破上轨 {upper_p*0.98:.2f} 元 (跌幅>2%) 严格止损")
        lines.append("\n🟢 ① 买入 / 加仓策略 (低吸/突破机会)")
        lines.append(f"  • 上轨回踩买点：若盘中股价回调至通道上轨附近（{upper_p:.2f} 元 ~ {upper_p*1.02:.2f} 元）且呈现缩量企稳，是极佳的突破回踩低吸做多买点。")
        lines.append(f"  • 突破追击买点：若后续放量大阳线强行冲高（即 ch_pos > 100%），表明开启主升浪爆起行情，可跟进打板/追击加速单。")
        lines.append("\n🔴 ② 止盈 / 卖出策略 (减仓节点)")
        lines.append(f"  • 阶段逢高止盈：当股价快速冲高远离上轨，若无强封涨停迹象，宜分批减仓落袋为安。")
        lines.append(f"  • 上轨破位止损：若收盘价重新有效跌破上轨 {upper_p:.2f} 元（防守位 {upper_p*0.98:.2f} 元），说明突破假拉升，需严格止损离场观望。")
    elif pattern == 1 and pos >= 50.0:
        lines.append("【多空方向】: 🟢 多头控盘 (中轨上方安全上升通道)")
        lines.append("【操作选择】: 【做多 - 中轨低吸 / 持股观望】")
        lines.append("\n【实盘路线图指引】:")
        lines.append(f"  ├─ 低吸/买入: 回踩中轨 {mid_p:.2f} ~ {mid_p*1.02:.2f} 元附近企稳建仓")
        lines.append(f"  ├─ 持股/观望: 目标上看上轨 {upper_p:.2f} 元 (ch_pos -> 90%~100%)")
        lines.append(f"  └─ 止损/离场: 有效跌破中轨 {mid_p*0.98:.2f} 元 (ch_pos < 50%) 严格止损")
        lines.append("\n🟢 ① 买入 / 加仓策略 (低吸机会)")
        lines.append(f"  • 中轨回踩买点：若盘中股价回调至通道中轨附近（{mid_p:.2f} 元 ~ {mid_p*1.02:.2f} 元）且呈现缩量企稳，是极佳的低吸做多买点。")
        lines.append(f"  • 突破追击买点：若后续放量大阳线强行突破上轨 {upper_p:.2f} 元（即 ch_pos > 100%），表明开启主升浪爆起行情，可跟进打板/追击加速单。")
        lines.append("\n🔴 ② 止盈 / 卖出策略 (减仓节点)")
        lines.append(f"  • 上轨逢高止盈：当股价推升至通道上轨附近（{upper_p*0.96:.2f} 元 ~ {upper_p:.2f} 元，即 ch_pos 达到 90%~100%），若无强封涨停迹象，宜分批减仓落袋为安。")
        lines.append(f"  • 中轨破位止损：若收盘价重新有效跌破中轨 {mid_p:.2f} 元（ch_pos < 50%），说明反弹受阻失败，需严格止损离场观望。")
    elif pattern == 1 and pos < 50.0:
        lines.append("【多空方向】: 🟡 多头蓄势 (低位企稳筑底)")
        lines.append("【操作选择】: 【做多 - 下轨企稳试错 / 突破中轨跟进】")
        lines.append("\n【实盘路线图指引】:")
        lines.append(f"  ├─ 低吸/买入: 贴近下轨 {lower_p:.2f} ~ {lower_p*1.03:.2f} 元企稳试错建仓")
        lines.append(f"  ├─ 持股/观望: 目标上看中轨 {mid_p:.2f} 元 (ch_pos -> 50%)")
        lines.append(f"  └─ 止损/离场: 有效跌破下轨支撑 {lower_p*0.98:.2f} 元 严格止损")
        lines.append("\n🟢 ① 买入 / 加仓策略 (企稳试错)")
        lines.append(f"  • 下轨企稳买点：若盘中股价回调至通道下轨附近（{lower_p:.2f} 元 ~ {lower_p*1.03:.2f} 元）且极度缩量干涸，是逢低试错做多买点。")
        lines.append(f"  • 站稳中轨加仓：若放量大阳线突破中轨 {mid_p:.2f} 元（ch_pos > 50%），确认突破成功，可跟进加仓。")
        lines.append("\n🔴 ② 止盈 / 卖出策略 (减仓节点)")
        lines.append(f"  • 中轨逢高止盈：当股价推升至通道中轨附近（{mid_p:.2f} 元），若跟随量能不足，先分批减仓落袋。")
        lines.append(f"  • 创新低止损：若跌破下轨支撑 {lower_p*0.98:.2f} 元，说明筑底失败，需严格止损离场观望。")
    else:
        lines.append("【多空方向】: 🔴 空头占优 (触顶回落 / 阴跌通道)")
        lines.append("【操作选择】: 【观望 - 严禁盲目抄底 / 离场避险】")
        lines.append("\n【实盘路线图指引】:")
        lines.append(f"  ├─ 观望/避险: 空头通道严禁盲目抄底")
        lines.append(f"  └─ 止损/离场: 跌破下轨 {lower_p:.2f} 元 离场避险")
        lines.append("\n🔴 空头避险与止损策略")
        lines.append(f"  • 空头控盘中，价格整体受制于中轨 {mid_p:.2f} 元，不宜贸然做多；仅在回落至下轨 {lower_p:.2f} 元极度地量时考虑快进快出超跌反弹。")

    lines.append("==================================================\n")
    return "\n".join(lines)


def format_check_result(results: List[Dict[str, Any]]) -> str:
    lines = []
    for i, r in enumerate(results, 1):
        period_tag = f" - {r['period']}" if r.get('period') else (f" - {r['name']}" if r.get('name') else "")
        lines.append(f"[条件 {i}{period_tag}]")
        lines.append(f"  表达式: {r['expr']}")
        pending = bool(r.get("pending"))
        if pending:
            lines.append("  实时策略判定: 待评估")
        else:
            lines.append(f"  是否通过: {'✅ 是' if r['ok'] else '❌ 否'}")

        if "missing" in r:
            lines.append("  缺失字段:")
            for c in r["missing"]:
                lines.append(f"    - {c}")
        elif "sub_conditions" in r:
            # 1. 显示该表达式中涉及的所有字段当前数值 (保持出现在表达式中的顺序)
            involved_cols = extract_columns(r['expr'])
            if involved_cols and "full_data" in r:
                label = "  待评估行情字段值 (仅供排查):" if pending else "  当前涉及字段数值:"
                lines.append(label)
                row_data = r["full_data"]
                for col in involved_cols:
                    val = row_data.get(col, "N/A")
                    lines.append(f"    - {col}: {val}")
            
            # 2. 显示子条件执行详情
            detail_label = "  待评估行情子条件 (仅供排查):" if pending else "  子条件执行详情:"
            lines.append(detail_label)
            for sub in r["sub_conditions"]:
                status = "✅" if sub["ok"] else "❌"
                lines.append(f"    {status} {sub['condition']} → 当前值: {sub['values']}")
        
        lines.append("-" * 30)
        lines.append("")

    return "\n".join(lines)



def apply_colored_text_tk(st_widget, text: str):
    """
    为 Tkinter ScrolledText 控件应用暗黑高对比度彩色高亮解析 (跟 PyQt6 界面 100% 精准对齐)
    """
    st_widget.config(state=tk.NORMAL)
    st_widget.delete("1.0", tk.END)

    # 1. 配置高对比度彩色 Style 标签
    st_widget.tag_configure("title", foreground="#FFD54F", font=("Consolas", 10, "bold"))
    st_widget.tag_configure("divider", foreground="#546E7A", font=("Consolas", 9))
    st_widget.tag_configure("success", foreground="#00E676", font=("Consolas", 10, "bold"))
    st_widget.tag_configure("danger", foreground="#FF5252", font=("Consolas", 10, "bold"))
    st_widget.tag_configure("info_key", foreground="#FFB74D", font=("Consolas", 10, "bold"))
    st_widget.tag_configure("sub_key", foreground="#81D4FA", font=("Consolas", 9, "bold"))
    st_widget.tag_configure("val_highlight", foreground="#FFF176", font=("Consolas", 9, "bold"))
    st_widget.tag_configure("normal", foreground="#E2E2E5", font=("Consolas", 9))

    lines = text.split("\n")
    for line in lines:
        if line.startswith("===") or line.startswith("📊") or line.startswith("=== 🎯"):
            st_widget.insert(tk.END, line + "\n", "title")
        elif line.startswith("---") or line.startswith("=================="):
            st_widget.insert(tk.END, line + "\n", "divider")
        elif "✅ 是" in line or "✅ 全部通过" in line or "✅ 命中" in line:
            parts = line.split("✅")
            st_widget.insert(tk.END, parts[0], "normal")
            st_widget.insert(tk.END, "✅" + parts[1], "success")
            st_widget.insert(tk.END, "\n")
        elif "❌ 否" in line or "❌ 未能" in line or "❌ 未命中" in line:
            parts = line.split("❌")
            st_widget.insert(tk.END, parts[0], "normal")
            st_widget.insert(tk.END, "❌" + parts[1], "danger")
            st_widget.insert(tk.END, "\n")
        elif line.strip().startswith("【多空方向】"):
            st_widget.insert(tk.END, "【多空方向】: ", "info_key")
            rest = line.split("【多空方向】:", 1)[-1]
            if "🔥" in rest or "🟢" in rest or "突破" in rest or "控盘" in rest:
                st_widget.insert(tk.END, rest + "\n", "success")
            elif "🔴" in rest or "空头" in rest or "避险" in rest:
                st_widget.insert(tk.END, rest + "\n", "danger")
            else:
                st_widget.insert(tk.END, rest + "\n", "val_highlight")
        elif line.strip().startswith("【操作选择】"):
            st_widget.insert(tk.END, "【操作选择】: ", "info_key")
            rest = line.split("【操作选择】:", 1)[-1]
            st_widget.insert(tk.END, rest + "\n", "val_highlight")
        elif line.strip().startswith("【实盘路线图指引】"):
            st_widget.insert(tk.END, line + "\n", "info_key")
        elif "🟢 ① 买入" in line or "买入 / 加仓" in line:
            st_widget.insert(tk.END, line + "\n", "success")
        elif "🔴 ② 止盈" in line or "止盈 / 卖出" in line or "止损" in line:
            st_widget.insert(tk.END, line + "\n", "danger")
        elif "  ├─ 低吸/买入" in line:
            st_widget.insert(tk.END, line + "\n", "success")
        elif "  ├─ 持股/观望" in line:
            st_widget.insert(tk.END, line + "\n", "val_highlight")
        elif "  └─ 止损/离场" in line:
            st_widget.insert(tk.END, line + "\n", "danger")
        elif "是否通过:" in line:
            st_widget.insert(tk.END, "  是否通过: ", "sub_key")
            rest = line.split("是否通过:", 1)[-1]
            tag = "success" if "✅" in rest else ("danger" if "❌" in rest else "normal")
            st_widget.insert(tk.END, rest + "\n", tag)
        elif line.strip().startswith("- ") and ":" in line:
            k_part, v_part = line.split(":", 1)
            st_widget.insert(tk.END, k_part + ":", "sub_key")
            st_widget.insert(tk.END, v_part + "\n", "val_highlight")
        else:
            st_widget.insert(tk.END, line + "\n", "normal")

    st_widget.config(state=tk.DISABLED)


def check_code(
    df: pd.DataFrame,
    code: str,
    queries: List[Dict[str, Any]],
    parent=None
) -> Any:
    """
    使用 Tk 自定义弹窗显示股票检查报告，并支持显示字段详情（暗黑彩色高亮主题）。
    """
    if code not in df.index:
        messagebox.showwarning(
            "股票检查",
            f"股票代码 {code} 不在当前 DataFrame 中",
            parent=parent
        )
        return None
    df_code = df.loc[[code]]
    name = df.at[code, 'name'] if 'name' in df.columns else ""
    # 使用 test_code_query 获取拆分后的结果
    report = test_code_query(df_code, queries)
    
    header = f"股票: {code} {name}\n" + "="*40 + "\n"
    first_row = report[0].get("full_data", {}) if report else {}
    channel_strat_text = generate_channel_strategy_text(first_row, df_code)
    
    summary_text = header + (channel_strat_text + "\n\n" if channel_strat_text else "") + format_check_result(report)
    
    # 智能检查环境并做安全隔离。如果是在非 Tk (如 PyQt) 环境调用 check_code，
    # 我们创建一个隐藏的 tk.Tk() 主窗口，防止多出一个丑陋的空白小 Tk 窗口，
    # 并且通过 mainloop() 使其能在非 Tk 环境下流畅渲染且不卡死。
    is_standalone_tk = False
    current_root = None
    try:
        current_root = tk._default_root
    except Exception:
        pass

    if parent is None and current_root is None:
        main_root = tk.Tk()
        main_root.withdraw() # 隐藏最丑陋的空白主窗口！
        win = tk.Toplevel(main_root)
        is_standalone_tk = True
    else:
        win = tk.Toplevel(parent or current_root)
    win.title(f"股票检查报告 - {code} {name}")
    bg_color = "#0c0d14"  # 暗黑专业主背景
    win.configure(bg=bg_color)
    report_win_name = "check_report_win"
    w_win, h_win = 750, 500
    # 尝试加载上次保存的位置大小
    loaded = False
    scale_factor = getattr(parent, 'scale_factor', 1.0)
    if parent and hasattr(parent, 'load_window_position'):
        _, _, lx, ly = parent.load_window_position(win, report_win_name, default_width=w_win, default_height=h_win)
        if lx is not None:
            loaded = True
    elif WindowMixin:
        helper = WindowMixin()
        helper.scale_factor = scale_factor
        _, _, lx, ly = helper.load_window_position(win, report_win_name, default_width=w_win, default_height=h_win)
        if lx is not None:
            loaded = True
    if not loaded:
        # 如果没有保存的位置，则按之前要求：使右下角对齐鼠标指针
        mx, my = win.winfo_pointerx(), win.winfo_pointery()
        win.geometry(f"{w_win}x{h_win}+{max(0, mx - w_win)}+{max(0, my - h_win)}")
    if parent:
        win.transient(parent)
    def on_close_report():
        """关闭时保存位置"""
        if parent and hasattr(parent, 'save_window_position'):
            parent.save_window_position(win, report_win_name)
        elif WindowMixin:
            helper = WindowMixin()
            helper.scale_factor = scale_factor
            helper.save_window_position(win, report_win_name)
        win.destroy()
        if is_standalone_tk:
            try:
                main_root.destroy()
            except Exception:
                pass
    win.protocol("WM_DELETE_WINDOW", on_close_report)
    
    # [FIX] ESC 关闭报告
    win.bind("<Escape>", lambda e: on_close_report())
    win.lift()
    win.focus_force()
    # 结果显示区域 (暗黑主题与彩色高亮)
    tk.Label(win, text="[ 检查结果摘要 ]", font=("微软雅黑", 10, "bold"), bg=bg_color, fg="#e2e2e5").pack(anchor="w", padx=10, pady=5)
    st = scrolledtext.ScrolledText(win, wrap=tk.WORD, height=15, bg="#12131a", fg="#e2e2e5", insertbackground="#ffffff", selectbackground="#264f78")
    st.pack(fill="both", expand=True, padx=10, pady=5)
    apply_colored_text_tk(st, summary_text)
    def show_all_details():
        """显示所有字段的值 (按顺序 col: 值)"""
        details_win = tk.Toplevel(win)
        details_win.title(f"数据详情内容 - {code} {name}")
        details_win.configure(bg=bg_color)
        detail_win_name = "check_details_win"
        w_det, h_det = 500, 800
        # 尝试加载位置
        loaded_det = False
        if parent and hasattr(parent, 'load_window_position'):
            _, _, lx, ly = parent.load_window_position(details_win, detail_win_name, default_width=w_det, default_height=h_det)
            if lx is not None:
                loaded_det = True
        elif WindowMixin:
            helper = WindowMixin()
            helper.scale_factor = scale_factor
            _, _, lx, ly = helper.load_window_position(details_win, detail_win_name, default_width=w_det, default_height=h_det)
            if lx is not None:
                loaded_det = True
        if not loaded_det:
            # 调整位置：使右下角对齐鼠标指针
            mx, my = details_win.winfo_pointerx(), details_win.winfo_pointery()
            details_win.geometry(f"{w_det}x{h_det}+{max(0, mx - w_det)}+{max(0, my - h_det)}")
        def on_close_details():
            if parent and hasattr(parent, 'save_window_position'):
                parent.save_window_position(details_win, detail_win_name)
            elif WindowMixin:
                helper = WindowMixin()
                helper.scale_factor = scale_factor
                helper.save_window_position(details_win, detail_win_name)
            details_win.destroy()
        details_win.protocol("WM_DELETE_WINDOW", on_close_details)
        
        # [FIX] ESC 关闭详情
        details_win.bind("<Escape>", lambda e: on_close_details())
        details_win.lift()
        details_win.focus_force()
        row_dict = df.loc[code].to_dict()
        from query_engine_util import query_engine, PandasQueryEngine
        ctx = query_engine._prepare_context(df)
        full_row_dict = dict(row_dict)
        for k, v in ctx.items():
            if k in ('df', 'pd', 'np', 'result', 'signal') or callable(v):
                continue
            if isinstance(v, pd.Series) and code in v.index:
                val = v.loc[code]
                full_row_dict[k] = val.item() if hasattr(val, 'item') and not isinstance(val, (str, bytes)) else val

        # 提取查询中涉及的列以便高亮或优先显示
        used_cols = set()
        for r in report:
            if 'expr' in r:
                used_cols.update(extract_columns(r['expr']))

        total_queries = len(report) if report else 0
        pass_queries = sum(1 for r in report if r.get('ok')) if total_queries > 0 else 0
        pass_ratio = (pass_queries / total_queries * 100) if total_queries > 0 else 0.0
        all_ok = (pass_queries == total_queries) if total_queries > 0 else False
        total_fields_cnt = len(df.columns)

        lines = []
        lines.append("==================================================")
        lines.append("📊 诊断与字段统计摘要")
        lines.append("--------------------------------------------------")
        lines.append(f"  • 检查股票: {code} {name}")
        lines.append(f"  • 综合结果: {'✅ 全部通过' if all_ok else '❌ 未能完全通过'}")
        lines.append(f"  • 条件通过率: {pass_queries} / {total_queries} ({pass_ratio:.1f}%)")
        lines.append(f"  • 查询涉及关键字段: {len(used_cols)} 个")
        lines.append(f"  • 全量数据字段总数: {total_fields_cnt} 个")
        lines.append("==================================================")
        lines.append("")

        if used_cols:
            lines.append(">>> 查询涉及的关键字段:")
            for c in sorted(list(used_cols)):
                lines.append(f"  {c}: {full_row_dict.get(c, 'N/A')}")
            lines.append("-" * 40)
        lines.append(">>> 所有字段列表 (DataFrame 顺序):")
        for c in df.columns:
            lines.append(f"  {c}: {row_dict.get(c, 'N/A')}")
        detail_text = "\n".join(lines)
        dst = scrolledtext.ScrolledText(details_win, wrap=tk.WORD, bg="#12131a", fg="#e2e2e5", insertbackground="#ffffff", selectbackground="#264f78")
        dst.pack(fill="both", expand=True, padx=10, pady=10)
        apply_colored_text_tk(dst, detail_text)
        # 增加一个简单的查找/过滤功能
        filter_frame = tk.Frame(details_win, bg=bg_color)
        filter_frame.pack(fill="x", padx=10, pady=5)
        tk.Label(filter_frame, text="过滤字段:", bg=bg_color, fg="#e2e2e5").pack(side="left")
        search_var = tk.StringVar()
        search_entry = tk.Entry(filter_frame, textvariable=search_var, bg="#12131a", fg="#ffffff", insertbackground="#ffffff")
        search_entry.pack(side="left", fill="x", expand=True, padx=5)
        def on_search(*args):
            query = search_var.get().lower()
            filtered_lines = [line for line in lines if query in line.lower()]
            apply_colored_text_tk(dst, "\n".join(filtered_lines))
        search_var.trace_add("write", on_search)
        search_entry.focus_set()
    # 按钮栏
    # 按钮栏布局重构：增加历史选择与手动测试
    btn_frame = tk.Frame(win, bg=bg_color)
    btn_frame.pack(fill="x", pady=10, side="bottom") # 显式设置在底部
    
    # [NEW] 优先 pack 左右两端的固定按钮，确保它们可见
    btn_close = tk.Button(btn_frame, text="关闭窗口", command=on_close_report, bg="#2d2e3b", fg="#ffffff", font=("微软雅黑", 9))
    btn_close.pack(side="right", padx=20)

    btn_details = tk.Button(btn_frame, text="显示详情", command=show_all_details, 
                            bg="#2196F3", fg="white", font=("微软雅黑", 9, "bold"))
    btn_details.pack(side="left", padx=20)

    # 2. 中间交互区域 (历史驱动 + 手动输入)
    manual_frame = tk.Frame(btn_frame, bg=bg_color)
    manual_frame.pack(side="left", fill="x", expand=True)

    tk.Label(manual_frame, text="历史:", bg=bg_color, fg="#e2e2e5").pack(side="left")
    
    # 构建历史选项列表
    history_options = []
    _queries_list = queries if isinstance(queries, list) else [queries]
    for i, q in enumerate(_queries_list):
        if isinstance(q, dict):
            q_name = q.get("name") or q.get("expr", "")[:15]
            history_options.append(f"H{i+1}: {q_name}")
        elif isinstance(q, str):
            history_options.append(f"H{i+1}: {q[:15]}")
    
    if not history_options:
        history_options = ["(无历史查询)"]
    
    # 使用 tk.OptionMenu 替代 ttk.Combobox 提升稳定性
    selected_hist = tk.StringVar(manual_frame)
    selected_hist.set("选择历史...")
    
    def on_history_change(*args):
        val = selected_hist.get()
        if ":" in val:
            try:
                idx = int(val.split(":")[0][1:]) - 1
                expr = _queries_list[idx]
                if isinstance(expr, dict): expr = expr.get("expr", "")
                manual_expr_var.set(expr)
                run_manual_test(expr)
            except: pass

    opt_menu = tk.OptionMenu(manual_frame, selected_hist, *history_options, command=on_history_change)
    opt_menu.config(width=12, bg="#12131a", fg="#e2e2e5", highlightthickness=0)
    opt_menu.pack(side="left", padx=5)

    tk.Label(manual_frame, text="手动测试:", bg=bg_color, fg="#e2e2e5").pack(side="left", padx=(10, 0))
    manual_expr_var = tk.StringVar()
    manual_entry = tk.Entry(manual_frame, textvariable=manual_expr_var, bg="#12131a", fg="#ffffff", insertbackground="#ffffff")
    manual_entry.pack(side="left", fill="x", expand=True, padx=5)

    def run_manual_test(expr=None):
        """执行手动测试逻辑并追加到报告"""
        target_expr = expr or manual_expr_var.get().strip()
        if not target_expr or target_expr == "选择历史...": return
        
        # 实时评估
        res = test_code_query(df_code, [{"expr": target_expr}])
        summary = format_check_result(res)
        
        # 追加彩文内容
        append_header = f"\n{'='*20} 手动测试: {datetime.now().strftime('%H:%M:%S')} {'='*20}\n"
        current_text = st.get("1.0", tk.END).rstrip("\n")
        full_text_to_append = current_text + "\n" + append_header + summary
        apply_colored_text_tk(st, full_text_to_append)
        st.config(state=tk.NORMAL)
        st.see(tk.END) # 自动滚动到底部
        st.config(state=tk.DISABLED)

    # 绑定回车事件
    manual_entry.bind("<Return>", lambda e: run_manual_test())

    btn_test = tk.Button(manual_frame, text="执行测试", command=run_manual_test, 
                         bg="#4CAF50", fg="white", font=("微软雅黑", 8, "bold"))
    btn_test.pack(side="left", padx=5)

    try:
        win.update_idletasks()
        win.update()
    except Exception as e:
        pass

    if is_standalone_tk:
        try:
            main_root.mainloop()
        except Exception:
            pass

    return report
def test_code_against_queries(df_code: pd.DataFrame, queries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    测试单只股票（或小型数据集/全市场）是否符合多个查询条件。
    使用 PandasQueryEngine 执行，保证同义词映射与多行/单行公式精准命中统计。
    """
    if not isinstance(df_code, pd.DataFrame) or df_code.empty:
        return []
    results: list[dict[str, Any]] = []
    for q in queries:
        if isinstance(q, dict):
            expr = q.get("query", "")
            note = q.get("note", "")
            starred = q.get("starred", 0)
        else:
            expr = str(q)
            note = ""
            starred = 0
            
        if not isinstance(expr, str) or not expr.strip():
            results.append({
                "query": expr,
                "note": note,
                "starred": starred,
                "hit": 0
            })
            continue
            
        hit_count: int = 0
        try:
            res = query_engine.execute(df_code, expr)
            if isinstance(res, pd.DataFrame):
                hit_count = len(res)
            elif isinstance(res, (pd.Series, np.ndarray, list)):
                hit_count = len(res)
            elif isinstance(res, (bool, np.bool_)):
                hit_count = 1 if res else 0
            else:
                hit_count = 1 if res else 0
        except Exception as e:
            logger.debug(f"test_code_against_queries failed for query [{expr}]: {e}")
            hit_count = 0
            
        results.append({
            "query": expr,
            "note": note,
            "starred": starred,
            "hit": hit_count
        })
    return results
def estimate_virtual_volume_simple(now=None):
    """估算当前时间已完成的成交量比例"""
    if now is None:
        now = datetime.now()
    t = now.time()
    minutes = t.hour * 60 + t.minute
    segments = [
        (9*60+30, 10*60, 0.25),
        (10*60, 11*60, 0.50),
        (11*60, 11*60+30, 0.60),
        (13*60, 14*60, 0.78),
        (14*60, 15*60, 1.00),
    ]
    passed_ratio = 0.0
    prev_ratio = 0.0
    for start, end, ratio in segments:
        if minutes <= start:
            passed_ratio = prev_ratio
            break
        elif start < minutes <= end:
            seg_progress = (minutes - start) / (end - start)
            passed_ratio = prev_ratio + (ratio - prev_ratio) * seg_progress
            break
        prev_ratio = ratio
    else:
        passed_ratio = 1.0
    return max(passed_ratio, 0.05)
def get_row_tags(latest_row: Union[pd.Series, dict[str, Any]]) -> list[str]:
    """
    根据最新行情数据返回 Treeview 行标签列表
    """
    row_tags: list[str] = []
    low: Any = latest_row.get("low")
    lastp1d: Any = latest_row.get("lastp1d")
    high: Any = latest_row.get("high")
    high4: Any = latest_row.get("high4")
    ma5d: Any = latest_row.get("ma5d")
    ma20d: Any = latest_row.get("ma20d")
    ma60d: Any = latest_row.get("ma60d") # [NEW] 引入趋势基准
    close: Any = latest_row.get("close", latest_row.get("trade", 0))
    percent_val: Any = latest_row.get("percent", latest_row.get("per1d", 0))

    # 🚀 [TREND] 强势结构识别：均线顺向排列 MA5 > MA20 > MA60 且价格在 60 日线上
    if pd.notna(ma5d) and pd.notna(ma20d) and pd.notna(ma60d):
        if ma5d > ma20d > ma60d and close > ma60d:
            row_tags.append("bullish_trend")

    # 1️⃣ 红色：低点 > 昨收
    if pd.notna(low) and pd.notna(lastp1d):
        if low > lastp1d:
            row_tags.append("red_row")
    # 2️⃣ 橙色：高点或低点突破 high4
    if pd.notna(high) and pd.notna(high4):
        if high > high4 or (pd.notna(low) and low > high4):
            row_tags.append("orange_row")
    # 3️⃣ 紫色：弱势，低于 ma5d
    if pd.notna(high) and pd.notna(ma5d):
        if high < ma5d:
            row_tags.append("purple_row")
    # 4️⃣ 黄色：临界或预警，低于 ma20d
    if pd.notna(low) and pd.notna(ma20d):
        if low < ma20d:
            row_tags.append("yellow_row")
    # 5️⃣ 绿色：跌幅明显 <2% 且低于昨收
    if pd.notna(percent_val) and pd.notna(low) and pd.notna(lastp1d):
        if percent_val < 2 and low < lastp1d:
            row_tags.append("green_row")
    return row_tags
def safe_prev_signal_array(df: Optional[pd.DataFrame]) -> np.ndarray:
    """
    生成 prev_signal_arr，确保不会因为 df 异常、空值、结构错误而崩溃。
    """
    if df is None or df.empty:
        return np.array([])
    if 'prev_signal' not in df.columns:
        df.loc[:, 'prev_signal'] = None
    raw_vals: list[Any] = df['prev_signal'].tolist()
    safe_vals: list[int] = []
    for v in raw_vals:
        if isinstance(v, (pd.Series, np.ndarray, list, tuple, dict)):
            safe_vals.append(0)
            continue
        if isinstance(v, str):
            safe_vals.append(1 if v in ('BUY_N', 'BUY_S') else 0)
            continue
        if v is None or (isinstance(v, float) and np.isnan(v)):
            safe_vals.append(0)
            continue
        safe_vals.append(0)
    return np.array(safe_vals)
def toast_message(master, text, duration=1500):
    """短暂提示信息（浮层，不阻塞，线程安全）"""
    if master is None:
        return

    def _safe_toast():
        try:
            # 确认 master 是否还健在
            if hasattr(master, 'winfo_exists') and not master.winfo_exists():
                return
        except Exception:
            return

        try:
            toast = tk.Toplevel(master)
            toast.overrideredirect(True)
            toast.attributes("-topmost", True)
            label = tk.Label(toast, text=text, bg="black", fg="white", padx=10, pady=1)
            label.pack()
            try:
                master.update_idletasks()
                master_x = master.winfo_rootx()
                master_y = master.winfo_rooty()
                master_w = master.winfo_width()
            except Exception:
                master_x, master_y, master_w = 100, 100, 400
            
            try:
                toast.update_idletasks()
                toast_w = toast.winfo_width()
                toast_h = toast.winfo_height()
                toast.geometry(f"{toast_w}x{toast_h}+{master_x + (master_w-toast_w)//2}+{master_y + 50}")
            except Exception:
                pass
            
            toast.after(duration, lambda: _safe_destroy(toast))
        except Exception as e:
            logger.debug(f"[toast_message] Tkinter layout exception: {e}")

    def _safe_destroy(widget):
        try:
            if widget and widget.winfo_exists():
                widget.destroy()
        except Exception:
            pass

    try:
        master.after(0, _safe_toast)
    except Exception as e:
        logger.debug(f"[toast_message] Failed to schedule toast via after: {e}")


def toast_messageQT(parent, text, duration=1500):
    """PyQt6 专用的非阻塞气泡提示，供 Qt6 环境复用 (KISS/SRP 原则)"""
    try:
        from PyQt6.QtWidgets import QFrame, QLabel, QHBoxLayout
        from PyQt6.QtCore import Qt, QTimer, QPoint
        
        if parent is None:
            return
            
        # 🛡️ 绝不能以嵌套子控件作为 parent 创建带有 WindowType.ToolTip 的原生窗口！
        # 否则 Win32 底层会破坏父级控件树的 HWND 层次，导致宿主主窗口全屏重绘与白色闪烁！
        # 规范做法：独立 TopLevel 无父级窗口 (parent=None)，绝不打扰任何既有宿主窗口！
        toast = QFrame(None)
        toast.setWindowFlags(
            Qt.WindowType.ToolTip | 
            Qt.WindowType.FramelessWindowHint | 
            Qt.WindowType.WindowDoesNotAcceptFocus |
            Qt.WindowType.WindowStaysOnTopHint
        )
        toast.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        toast.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        toast.setStyleSheet("background-color: rgba(15, 15, 15, 230); border-radius: 4px; border: 1px solid #444;")
        
        lbl = QLabel(text, toast)
        lbl.setStyleSheet("color: #00FF00; font-size: 11px; font-family: 'Microsoft YaHei'; padding: 5px 10px;")
        
        lay = QHBoxLayout(toast)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(lbl)
        
        # 居中定位在 parent 上方
        toast.adjustSize()
        try:
            if hasattr(parent, 'mapToGlobal'):
                px = (parent.width() - toast.width()) // 2
                py = 50
                g_pos = parent.mapToGlobal(QPoint(max(0, px), py))
                toast.move(g_pos)
        except Exception:
            pass
        
        toast.show()
        
        # 自动销毁
        QTimer.singleShot(duration, toast.deleteLater)
    except Exception as ex:
        logger.debug(f"[toast_messageQT] Failed to show toast: {ex}")


class RealtimeSignalManager:
    def __init__(self) -> None:
        # [FIX] 增加线程锁，确保跨线程计算信号时的状态一致性，防止 GIL 冲突
        self._lock = threading.RLock()
        self.vol_cols = ['vol_h0', 'vol_h1', 'vol_h2', 'vol_h3', 'vol_h4']
        # 统一使用按周期 (resample) 隔离的 state_df
        self._state_dfs = {}
        self._cached_data = {}

        # 兼容旧代码直接访问 self.state_df，默认指向日线 'd'
        self._state_dfs['d'] = pd.DataFrame(columns=[
            'prev_now', 'today_high', 'today_low', 'prev_signal', 'down_streak',
            'vol_h0', 'vol_h1', 'vol_h2', 'vol_h3', 'vol_h4', 'vol_ptr'
        ])
        
    @property
    def state_df(self):
        # 兼容旧属性访问，指向日线状态
        return self._state_dfs.setdefault('d', pd.DataFrame(columns=[
            'prev_now', 'today_high', 'today_low', 'prev_signal', 'down_streak',
            'vol_h0', 'vol_h1', 'vol_h2', 'vol_h3', 'vol_h4', 'vol_ptr'
        ]))

    @state_df.setter
    def state_df(self, value):
        self._state_dfs['d'] = value

    def update_signals(self, df: pd.DataFrame) -> pd.DataFrame:
        # 状态读取、计算和提交必须由同一写者串行推进。
        with self._lock:
            return self._update_signals_locked(df)

    def _update_signals_locked(self, df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return df
            
        # [FIX] 处理重复索引，防止 reindex/loc 报错
        if df.index.duplicated().any():
            df = df[~df.index.duplicated(keep='first')]
            
        # [FIX] 兼容不同的现价列名 (now, trade, price, close)
        price_col = 'now'
        for col in ['now', 'trade', 'price', 'close']:
            if col in df.columns:
                price_col = col
                break

        # 确保 code 是索引且存在列中
        if 'code' not in df.columns:
            df['code'] = df.index.astype(str).str.zfill(6)
        if df.index.name != 'code':
            df.set_index('code', inplace=True, drop=False)

        # 提取当前周期 resample 标识，默认为 'd'
        resample = df.attrs.get('quote_track', 'd')
        if 'quote_track' not in df.attrs and 'resample' in df.columns and len(df) > 0:
            resample = str(df['resample'].iloc[0]).strip()

        cache = self._cached_data.setdefault(resample, {
            'last_hash': None,
            'cached_signal_strength': None,
            'cached_signal': None
        })

        # 仅复用同一源批次的完整结果；无身份时保守地重新计算。
        batch_id = df.attrs.get('quote_batch_id')
        if batch_id is None:
            cache.pop('batch_id', None)
            cache.pop('batch_result', None)
        elif isinstance(batch_id, tuple) and len(batch_id) == 4:
            watermark = cache.get('batch_watermark')
            if (watermark is not None and watermark[0] == batch_id[0]
                    and batch_id[3] < watermark[3]):
                raise ValueError(f'out-of-order signal batch: {batch_id}, watermark={watermark}')
        cached_result = cache.get('batch_result')
        if batch_id is not None and cache.get('batch_id') == batch_id and cached_result is not None:
            known = df.index.isin(cached_result.index)
            if known.any():
                if not known.all():
                    self._update_signals_locked(df.loc[~known].copy())
                    cached_result = cache['batch_result']
                aligned = cached_result.reindex(df.index)
                df['signal_strength'] = aligned['signal_strength'].to_numpy()
                df['signal'] = aligned['signal'].to_numpy()
                return df

        codes = df.index
        
        with self._lock:
            # 提取或初始化当前周期的 state_df
            state_df = self._state_dfs.get(resample)
            if state_df is None:
                state_df = pd.DataFrame(columns=[
                    'prev_now', 'today_high', 'today_low', 'prev_signal', 'down_streak',
                    'vol_h0', 'vol_h1', 'vol_h2', 'vol_h3', 'vol_h4', 'vol_ptr'
                ])
                self._state_dfs[resample] = state_df

            # 快速更新 state_df，补齐缺失的股票
            missing_codes = codes.difference(state_df.index)
            if not missing_codes.empty:
                new_states = pd.DataFrame({
                    'prev_now': df.loc[missing_codes, price_col],
                    'today_high': df.loc[missing_codes, 'high'],
                    'today_low': df.loc[missing_codes, 'low'],
                    'prev_signal': None,
                    'down_streak': 0,
                    'vol_h0': df.loc[missing_codes, 'volume'],
                    'vol_h1': np.nan,
                    'vol_h2': np.nan,
                    'vol_h3': np.nan,
                    'vol_h4': np.nan,
                    'vol_ptr': 1
                }, index=missing_codes)
                state_df = pd.concat([state_df, new_states])
                self._state_dfs[resample] = state_df
    
            # 提取历史状态数据
            state = state_df.loc[codes]
            # 提取成交量历史并计算均值
            avg_vol_arr = np.nanmean(safe_values(state[self.vol_cols]).astype(float), axis=1)
        
        # [FIX] 重新提取当前价格数组，用于后续向量化计算
        now_arr = safe_values(df[price_col])
        
        high_arr = safe_values(df['high'])
        low_arr = safe_values(df['low'])
        volume_arr = safe_values(df['volume'])
        
        # 向量化计算当前最高的/最低的价格
        updated_today_high = np.maximum(safe_values(state['today_high']), high_arr)
        updated_today_low = np.minimum(safe_values(state['today_low']), low_arr)
        
        # 计算辅助指标
        ma51d = safe_values(df.get('ma51d', now_arr)) if 'ma51d' in df.columns else now_arr
        ma10d = safe_values(df.get('ma10d', now_arr)) if 'ma10d' in df.columns else now_arr
        lastp1d = safe_values(df.get('lastp1d', now_arr)) if 'lastp1d' in df.columns else now_arr
        lastp2d = safe_values(df.get('lastp2d', now_arr)) if 'lastp2d' in df.columns else now_arr
        lastp3d = safe_values(df.get('lastp3d', now_arr)) if 'lastp3d' in df.columns else now_arr
        macddif = safe_values(df.get('macddif', 0)) if 'macddif' in df.columns else np.zeros(len(df))
        macddea = safe_values(df.get('macddea', 0)) if 'macddea' in df.columns else np.zeros(len(df))
        macd = safe_values(df.get('macd', 0)) if 'macd' in df.columns else np.zeros(len(df))
        macdlast1 = safe_values(df.get('macdlast1', 0)) if 'macdlast1' in df.columns else np.zeros(len(df))
        macdlast2 = safe_values(df.get('macdlast2', 0)) if 'macdlast2' in df.columns else np.zeros(len(df))
        macdlast3 = safe_values(df.get('macdlast3', 0)) if 'macdlast3' in df.columns else np.zeros(len(df))
        rsi = safe_values(df.get('rsi', 50)) if 'rsi' in df.columns else np.full(len(df), 50.0)
        kdj_j = safe_values(df.get('kdj_j', 50)) if 'kdj_j' in df.columns else np.full(len(df), 50.0)
        kdj_k = safe_values(df.get('kdj_k', 50)) if 'kdj_k' in df.columns else np.full(len(df), 50.0)
        kdj_d = safe_values(df.get('kdj_d', 50)) if 'kdj_d' in df.columns else np.full(len(df), 50.0)
        open_arr = safe_values(df.get('open', now_arr)) if 'open' in df.columns else now_arr

        # 向量化成交量异常判断
        vol_boom_now = volume_arr > avg_vol_arr

        # 向量化逻辑判断
        trend_up = ma51d > ma10d
        price_rise = (lastp1d > lastp2d) & (lastp2d > lastp3d)
        macd_bull = (macddif > macddea) & (macd > 0)
        macd_accel = (macdlast1 > macdlast2) & (macdlast2 > macdlast3)
        rsi_mid = (rsi > 45) & (rsi < 75)
        kdj_bull = (kdj_j > kdj_k) & (kdj_k > kdj_d)
        kdj_strong = kdj_j > 60
        morning_gap_up = open_arr <= low_arr * 1.001
        intraday_up = now_arr > safe_values(state['prev_now'])
        intraday_high_break = now_arr > updated_today_high
        intraday_low_break = now_arr < updated_today_low

        # 更新连跌天数
        updated_down_streak = np.where(now_arr < safe_values(state['prev_now']), safe_values(state['down_streak']) + 1, 0)

        # 评分系统
        score = np.zeros(len(df))
        score += trend_up * 2
        score += price_rise * 1
        score += macd_bull * 1
        score += macd_accel * 2
        score += rsi_mid * 1
        score += np.nan_to_num(rsi - 50) * 0.05
        score += kdj_bull * 1
        score += kdj_strong * 1
        score += morning_gap_up * 2
        score += intraday_up * 1
        score += intraday_high_break * 2
        score += vol_boom_now * 1
        score += ((updated_down_streak >= 2) & (now_arr > safe_values(state['prev_now']) * 1.005)) * 2

        # [NEW] 低开高走且开盘即最低 (Low-Open-Go-High & Open-Is-Lowest Intraday Surges)
        avg_price_val = df.get('avg_price', df.get('average', now_arr))
        avg_price_arr = avg_price_val.values if hasattr(avg_price_val, 'values') else avg_price_val
        avg_price_arr = np.nan_to_num(avg_price_arr.astype(float), nan=now_arr)
        
        open_is_lowest = (low_arr > 0) & ((open_arr - low_arr) / np.maximum(open_arr, 0.001) < 0.005)
        is_low_or_flat_open = open_arr <= lastp1d * 1.015
        is_pullup = now_arr > open_arr * 1.02
        above_vwap = (avg_price_arr > 0) & (now_arr > avg_price_arr)
        
        ratio_val = df.get('ratio', np.zeros(len(df)))
        ratio_arr = ratio_val.values if hasattr(ratio_val, 'values') else ratio_val
        ratio_arr = np.nan_to_num(ratio_arr.astype(float), nan=0.0)
        vol_confirmed = (ratio_arr > 0.8) | (volume_arr > avg_vol_arr * 1.2)
        
        low_open_go_high_buy = open_is_lowest & is_low_or_flat_open & is_pullup & above_vwap & vol_confirmed
        score += low_open_go_high_buy * 4

        # 信号逻辑
        prev_signal_arr = safe_prev_signal_array(df)
        score += prev_signal_arr
        df['signal_strength'] = score
        
        # 计算实时涨幅与高位回撤幅度
        percent_arr = np.zeros(len(df))
        pullback_arr = np.zeros(len(df))
        
        valid_lastp = (lastp1d > 0.0)
        percent_arr[valid_lastp] = (now_arr[valid_lastp] - lastp1d[valid_lastp]) / lastp1d[valid_lastp] * 100.0
        pullback_arr[valid_lastp] = (updated_today_high[valid_lastp] - now_arr[valid_lastp]) / lastp1d[valid_lastp] * 100.0
        
        # 1. 涨幅限制：防追高阈值 7.5%
        too_high_mask = (percent_arr >= 7.5)
        # 2. 冲高回落限制：高位回吐幅度 >= 3.0%
        too_much_pullback_mask = (pullback_arr >= 3.0)
        
        block_mask = too_high_mask | too_much_pullback_mask
        
        signal_col = np.full(len(df), '', dtype=object)
        
        # 只有在未被拦截的情况下才生成买入信号
        signal_col[(score >= 9) & ~block_mask] = 'BUY_S'
        signal_col[(score >= 6) & (score < 9) & ~block_mask] = 'BUY_N'
        signal_col[(score < 6) & (macd < 0)] = 'SELL_WEAK'

        # [NEW] 冲高破均价线下杀 (Surge & Break VWAP Downwards)
        has_surged = (updated_today_high >= lastp1d * 1.015) | ((avg_price_arr > 0) & (updated_today_high >= avg_price_arr * 1.008))
        break_vwap_sell = has_surged & (avg_price_arr > 0) & (now_arr < avg_price_arr * 0.998) & (now_arr < updated_today_high * 0.995)

        sell_cond = ((macddif < macddea) & (macd < 0)) | ((rsi < 45) & (kdj_j < kdj_k)) | \
                    ((now_arr < ma51d) & (macdlast1 < macdlast2)) | intraday_low_break | break_vwap_sell
        signal_col[sell_cond] = 'SELL'
        
        df['signal'] = signal_col
        cache['cached_signal_strength'] = score.copy()
        cache['cached_signal'] = signal_col.copy()

        # ⚡ 批量同步回 state_df
        with self._lock:
            state_df.loc[codes, 'prev_now'] = now_arr
            state_df.loc[codes, 'today_high'] = updated_today_high
            state_df.loc[codes, 'today_low'] = updated_today_low
            state_df.loc[codes, 'down_streak'] = updated_down_streak
            state_df.loc[codes, 'prev_signal'] = signal_col
            
            # 处理成交量历史 (完全向量化)
            ptrs = safe_values(state_df.loc[codes, 'vol_ptr']).astype(int) % 5
            for i in range(5):
                mask = (ptrs == i)
                if mask.any():
                    state_df.loc[codes[mask], f'vol_h{i}'] = volume_arr[mask]
            
            state_df.loc[codes, 'vol_ptr'] += 1
            
            self._state_dfs[resample] = state_df

        if batch_id is not None:
            result = df[['signal_strength', 'signal']].copy()
            if cache.get('batch_id') == batch_id and cache.get('batch_result') is not None:
                result = pd.concat([cache['batch_result'], result])
            cache['batch_id'] = batch_id
            cache['batch_result'] = result
            if isinstance(batch_id, tuple) and len(batch_id) == 4:
                cache['batch_watermark'] = batch_id
        return df

def calc_support_resistance(df: pd.DataFrame) -> pd.DataFrame:
    """
    根据通达信逻辑计算撑压位（压力）和支撑位
    """
    LLV: Callable[[pd.Series, int], pd.Series] = lambda x, n: x.rolling(n, min_periods=1).min()
    HHV: Callable[[pd.Series, int], pd.Series] = lambda x, n: x.rolling(n, min_periods=1).max()
    SMA: Callable[[pd.Series, int, int], pd.Series] = lambda x, n, m: x.ewm(alpha=m/n, adjust=False).mean()

    RSV13: pd.Series = (df['close'] - LLV(df['low'], 13)) / (HHV(df['high'], 13) - LLV(df['low'], 13)) * 100
    ARSV: pd.Series = SMA(RSV13, 3, 1)
    AK: pd.Series = SMA(ARSV, 3, 1)
    AD: pd.Series = 3 * ARSV - 2 * AK

    RSV55: pd.Series = (df['close'] - LLV(df['low'], 55)) / (HHV(df['high'], 55) - LLV(df['low'], 55)) * 100
    ARSV24: pd.Series = SMA(RSV55, 3, 1)
    AK24: pd.Series = SMA(ARSV24, 3, 1)
    AD24: pd.Series = 3 * ARSV24 - 2 * AK24

    cross_up: pd.Series = (AD24 > AD) & (AD24.shift(1) <= AD.shift(1))

    pressure: list[Optional[float]] = []
    last_high: Optional[float] = None
    for i in range(len(df)):
        if cross_up.iloc[i]:
            last_high = float(df['high'].iloc[i])
        pressure.append(last_high)
    df.loc[:, 'pressure'] = pressure
    df.loc[:, 'support'] = LLV(df['high'], 30)
    return df

def calc_breakout_signals(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["signal_strength"] = 0
    df["signal"] = ""

    ma_short = safe_values(df.get('ma51d', df['close']))
    ma_mid = safe_values(df.get('ma10d', df['close']))

    cond_trend_up = (df['close'] > ma_short) & (ma_short > ma_mid)
    cond_trend_turn = (df['close'] > ma_short) & (df['ma51d'].diff() > 0)
    cond_price_rise = (df['lastp1d'] > df['lastp2d']) & (df['lastp2d'] > df['lastp3d'])

    cond_macd_bull = (df['macddif'] > df['macddea']) & (df['macd'] > 0)
    cond_macd_accel = (df['macdlast1'] > df['macdlast2']) & (df['macdlast2'] > df['macdlast3'])

    cond_rsi_mid = (df['rsi'] > 45) & (df['rsi'] < 75)
    cond_rsi_up = df['rsi'].diff() > 2

    cond_kdj_bull = (df['kdj_j'] > df['kdj_k']) & (df['kdj_k'] > df['kdj_d'])
    cond_kdj_strong = (df['kdj_j'] > 60)

    cond_break_high = df['close'] > df['lasth3d']
    cond_break_mid = df['close'] > df.get('max5', df['close'])

    cond_vol_boom = df['volume'] > 1

    score = 0
    score += cond_trend_up * 2
    score += cond_trend_turn * 1
    score += cond_price_rise * 1
    score += cond_macd_bull * 1
    score += cond_macd_accel * 2
    score += cond_rsi_mid * 1
    score += cond_rsi_up * 1
    score += cond_kdj_bull * 1
    score += cond_kdj_strong * 1
    score += cond_break_high * 2
    score += cond_break_mid * 1
    score += cond_vol_boom * 1

    df['signal_strength'] = score
    df.loc[df['signal_strength'] >= 8, 'signal'] = 'BUY_S'
    df.loc[(df['signal_strength'] >= 5) & (df['signal_strength'] < 8), 'signal'] = 'BUY_N'
    df.loc[(df['signal_strength'] < 5) & (df['macd'] < 0), 'signal'] = 'SELL_WEAK'

    sell_cond = (
        ((df['macddif'] < df['macddea']) & (df['macd'] < 0)) |
        ((df['rsi'] < 45) & (df['kdj_j'] < df['kdj_k'])) |
        ((df['close'] < ma_short) & (df['macdlast1'] < df['macdlast2']))
    )
    df.loc[sell_cond, "signal"] = "SELL"
    return df

# 管理器实例
signal_manager = RealtimeSignalManager()

def detect_signals(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df

    # 🌟 强行进行防身独立拷贝，阻断并发对全局共享内存的原位修改，彻底根治 Access Violation 闪退
    df = df.copy()

    if "code" not in df.columns:
        df["code"] = df.index.astype(str).str.zfill(6)

    # 这里的 df 已经是一个安全的本地拷贝副本，可以安全地在底层进行各种属性与信号填充
    df = signal_manager.update_signals(df)

    df["emotion"] = "中性"
    df.loc[df.get("volume", 0) > 1.2, "emotion"] = "乐观"
    df.loc[df.get("volume", 0) < 0.8, "emotion"] = "悲观"
    return df

def calc_platform_breakout(df: pd.DataFrame, lookback: int = 120) -> pd.DataFrame:
    """
    基于日K线数据计算平台突破（Platform Breakout）形态。
    
    核心设计与逻辑：
    1. 【确定历史平台顶底】：在历史 lookback 天内寻找价格相近（在 ±3% 容忍度内）的两个局部极值点（收盘价）。
       - 平台顶（ptop）：基于局部高点（Peak），寻找两两差距在 3% 以内的最高一对，将其均值作为阻力，以最高收盘价为兜底。
       - 平台底（pbottom）：基于局部低点（Valley），寻找两两差距在 3% 以内的次低点，以最低收盘价为兜底。
       - 无未来函数：阻力与支撑仅基于当前日期 $t$ 前的数据计算，完全消除未来泄露。
    2. 【右侧有效突破】：当日内最高价突破平台顶（high > platform_top * 1.01），且前一日收盘在平台阻力下方时，触发突破信号。
    3. 【持续趋势跟踪与破位】：一旦突破成立，持续累加 `pdays`。只要最低价守住平台支撑（low > platform_top * 0.97）且在 MA20 上方，持续有效。
    """
    if df is None or len(df) < lookback:
        df = df.copy() if df is not None else pd.DataFrame()
        df['ptop'] = np.nan
        df['pbottom'] = np.nan
        df['pbreak'] = 0
        df['pdays'] = 0
        return df

    df = df.copy()
    # 统一进行小写与标准字段映射，保证绝对健壮性
    mapping = {'vol': 'volume', 'Vol': 'volume', 'amount': 'amount', 'Amount': 'amount'}
    df = df.rename(columns=mapping)
    df.columns = [c.lower() for c in df.columns]
    
    n = len(df)
    
    # 确保基础指标存在，优先直接引用 ma5d 和 ma20d，避免中转
    if 'ma5d' in df.columns:
        ma5_series = df['ma5d']
    else:
        ma5_series = df['close'].rolling(5).mean()

    if 'ma20d' in df.columns:
        ma20_series = df['ma20d']
    else:
        ma20_series = df['close'].rolling(20).mean()
        
    vol_ma5 = df['volume'].rolling(5).mean().fillna(df['volume'])
    
    # 提取底层 NumPy 数组，彻底摆脱 Pandas 对象的循环内开销
    high_arr = safe_values(df['high'])
    low_arr = safe_values(df['low'])
    close_arr = safe_values(df['close'])
    volume_arr = safe_values(df['volume'])
    vol_ma5_arr = safe_values(vol_ma5)
    ma20_arr = safe_values(ma20_series)
    
    platform_tops = [np.nan] * n
    platform_bottoms = [np.nan] * n  # 💥 新增 platform_bottoms 容器
    breakouts = [0] * n
    trend_days = [0] * n
    
    active_breakout_top = None
    active_trend_count = 0
    
    # 寻找局部高点（11天中心最大值，使用收盘价确定平台以过滤冲高试盘噪声）
    is_local_max = (df['close'] == df['close'].rolling(11, center=True, min_periods=1).max())
    is_local_max_arr = safe_values(is_local_max)
    
    # 1. 向量化预计算所有区间的全局最高收盘价以消除循环内 rolling.max() 开销
    highest_high_series = df['close'].rolling(lookback - 3, min_periods=1).max().shift(4)
    highest_high_arr = safe_values(highest_high_series)
    
    # 2. 向量化提取所有局部高点的索引，利用 np.searchsorted 在 O(log P) 时间内快速切片
    peak_indices = np.where(is_local_max_arr)[0]
    
    # 寻找局部低点（11天中心最小值，使用收盘价确定平台底中枢）
    is_local_min = (df['close'] == df['close'].rolling(11, center=True, min_periods=1).min())
    is_local_min_arr = safe_values(is_local_min)
    
    # 1. 向量化预计算所有区间的全局最低收盘价以消除循环内 rolling.min() 开销
    lowest_low_series = df['close'].rolling(lookback - 3, min_periods=1).min().shift(4)
    lowest_low_arr = safe_values(lowest_low_series)
    
    # 2. 向量化提取所有局部低点的索引
    valley_indices = np.where(is_local_min_arr)[0]
    
    # 3. 极速 NumPy 局部主循环
    for idx in range(lookback, n):
        # 确定历史平台阻力位的索引区间 [start_idx, end_idx)
        start_idx = idx - lookback
        if start_idx < 0:
            start_idx = 0
        end_idx = idx - 3
        if end_idx <= start_idx:
            end_idx = start_idx + 1
            
        # ==================== 平台顶计算 (Platform Top) ====================
        left_idx = np.searchsorted(peak_indices, start_idx, side='left')
        right_idx = np.searchsorted(peak_indices, end_idx, side='left')
        
        peak_prices = close_arr[peak_indices[left_idx:right_idx]]
        highest_high = highest_high_arr[idx]
        
        if len(peak_prices) > 0 and not np.isnan(highest_high):
            peak_prices = peak_prices[peak_prices >= highest_high * 0.7]
            
        platform_top = np.nan
        if len(peak_prices) >= 2:
            sorted_peaks = np.sort(peak_prices)[::-1]
            found_pair = False
            for i in range(len(sorted_peaks) - 1):
                p1 = sorted_peaks[i]
                p2 = sorted_peaks[i+1]
                if p2 > 0 and (p1 - p2) / p2 <= 0.03:
                    platform_top = (p1 + p2) / 2.0
                    found_pair = True
                    break
            
            if not found_pair:
                platform_top = highest_high
        else:
            platform_top = highest_high
            
        platform_tops[idx] = platform_top
        
        # ==================== 平台底计算 (Platform Bottom / 次低点) ====================
        left_val_idx = np.searchsorted(valley_indices, start_idx, side='left')
        right_val_idx = np.searchsorted(valley_indices, end_idx, side='left')
        
        valley_prices = close_arr[valley_indices[left_val_idx:right_val_idx]]
        lowest_low = lowest_low_arr[idx]
        
        if len(valley_prices) > 0 and not np.isnan(lowest_low):
            valley_prices = valley_prices[valley_prices <= lowest_low * 1.3]
            
        platform_bottom = np.nan
        if len(valley_prices) >= 2:
            sorted_valleys = np.sort(valley_prices)
            found_pair = False
            for i in range(len(sorted_valleys) - 1):
                p1 = sorted_valleys[i]
                p2 = sorted_valleys[i+1]
                if p1 > 0 and (p2 - p1) / p1 <= 0.03:
                    platform_bottom = p2
                    found_pair = True
                    break
            
            if not found_pair:
                platform_bottom = sorted_valleys[1]
        else:
            platform_bottom = lowest_low
            
        platform_bottoms[idx] = platform_bottom
        
        # ==================== 突破判定与主升跟踪 ====================
        if np.isnan(platform_top):
            continue
            
        close_curr = close_arr[idx]
        close_prev = close_arr[idx - 1]
        high_curr = high_arr[idx]
        low_curr = low_arr[idx]
        vol_curr = volume_arr[idx]
        vol_ma5_curr = vol_ma5_arr[idx]
        ma20_curr = ma20_arr[idx]
        
        is_break = (high_curr > platform_top * 1.01) and (close_prev <= platform_top * 1.01)
        
        if is_break:
            breakouts[idx] = 1
            if active_breakout_top is None:
                active_trend_count = 1
            else:
                active_trend_count += 1
            active_breakout_top = platform_top
            trend_days[idx] = active_trend_count
            logger.debug(f"🚀 [Platform Breakout] {df['code'].iloc[idx] if 'code' in df.columns else ''} "
                        f"breakout (High: {high_curr:.2f}) above close platform {platform_top:.2f}")
        elif active_breakout_top is not None:
            if low_curr > active_breakout_top * 0.97 and low_curr > ma20_curr:
                active_trend_count += 1
                trend_days[idx] = active_trend_count
                breakouts[idx] = 1
            else:
                active_breakout_top = None
                active_trend_count = 0
                
    df['ptop'] = platform_tops
    df['pbottom'] = platform_bottoms
    df['pbreak'] = breakouts
    df['pdays'] = trend_days
    return df

if __name__ == '__main__':
    from JSONData import tdx_data_Day as tdd
    code = '920088'
    df = tdd.get_tdx_append_now_df_api(code)

    queries = [
        {
            "name": "main_rule",
            "expr": "(vol > 1e8 or volume > 2) and (open <= nlow or (open > lasth1d and low >= lastp1d)) "
                    "and close > lastp1d and a1_v > 10 and percent > 3 and close > nclose and win > 2"
        }
    ]

    result = test_code_query(df, queries)
    print(f'test_code_query: {(format_check_result(result))}')
