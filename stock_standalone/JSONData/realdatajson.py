#encoding: utf-8
# !/usr/bin/python
from __future__ import annotations
"""
交易数据接口
Created on 2014/07/31
@author: Jimmy Liu
@group : waditu
@contact: jimmysoa@sina.cn
"""


import json
import math
import re
import sys
import time
import os
# import pandas as pd
import asyncio
import random
import threading
import requests
# from pandas.compat import StringIO
# 而python2还是
# from StringIO import StringIO

sys.path.append("..")
import JohnsonUtil.johnson_cons as ct
from JohnsonUtil import LoggerFactory
# from JSONData.prettytable import *
from JohnsonUtil import commonTips as cct
from sys_utils import get_app_root, get_conf_path
# from JSONData import tdx_hdf5_api as h5a

try:
    from typing import TYPE_CHECKING
except ImportError:
    TYPE_CHECKING = False

if TYPE_CHECKING:
    import pandas as pd
    from JSONData import tdx_hdf5_api as h5a

import importlib
class LazyModule:
    def __init__(self, key, package=None):
        self._key = key
        self._package = package
        self._module = None

    @property
    def module(self):
        if self._module is None:
            self._module = importlib.import_module(self._key, self._package)
        return self._module

    def __getattr__(self, name):
        return getattr(self.module, name)

    def __call__(self, *args, **kwargs):
        return self.module(*args, **kwargs)

pd = LazyModule('pandas')
h5a = LazyModule('JSONData.tdx_hdf5_api')

try:
    from urllib.request import urlopen, Request
except ImportError:
    from urllib.request import urlopen, Request

# log=LoggerFactory.getLogger('Realdata')
log = LoggerFactory.getLogger()
# log.setLevel(LoggerFactory.INFO)
# log=LoggerFactory.JohnsonLoger('Realdata')

sinaheader = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Referer': 'https://finance.sina.com.cn/',
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Connection': 'keep-alive',
}

# sinaheader = {
#     'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:84.0) Gecko/20100101 Firefox/84.0',
#     'referer': 'http://finance.sina.com.cn',
#     'Connection': 'keep-alive',
# }

def _parsing_Market_price_json_src(url):
    """
           处理当日行情分页数据，格式为json
     Parameters
     ------
        pageNum:页码
     return
     -------
        DataFrame 当日所有股票交易数据(DataFrame)
    """
    # ct._write_console()
    # url="http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=50&sort=changepercent&asc=0&node=sh_a&symbol="
    # request = Request(ct.SINA_DAY_PRICE_URL%(ct.P_TYPE['http'], ct.DOMAINS['vsf'],
    #                              ct.PAGES['jv'], pageNum))
    # url='http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=20&sort=changepercent&asc=0&node=cyb&symbol='
    text = cct.get_url_data_R(url,headers=sinaheader)
    # text = cct.get_url_data(url)
    log.debug(f'url:{url},text:{text[:10]}')

    if text == 'null':
        return None
    elif text.find('IP') > 0:
        log.error("IP error:%s"%(text))
        return ''

    # text = text.replace('"{symbol', '{"symbol')
    # text = text.replace('{symbol', '{"symbol"')
    text = text.replace('changepercent', 'percent')
    text = text.replace('turnoverratio', 'ratio')
    # text.decode('unicode-escape')
    # js=json.loads(text,encoding='GBK')
    # df = pd.DataFrame(pd.read_json(js, dtype={'code':object}),columns=ct.MARKET_COLUMNS)
    js=json.loads(text)
    log.debug("Market json:%s count:%s"%(js[0],len(js)))
    df = pd.DataFrame(js,columns=ct.SINA_Market_COLUMNS)

    ### 20200422 problem : pd
    '''
    reg = re.compile(r'\,(.*?)\:')
    text = reg.sub(r',"\1":', text.decode('gbk') if ct.PY3 else text)
    text = text.replace('"{symbol', '{"symbol')
    text = text.replace('{symbol', '{"symbol"')
    text = text.replace('changepercent', 'percent')
    text = text.replace('turnoverratio', 'ratio')
    # print text
    if ct.PY3:
        jstr = json.dumps(text)
    else:
        # jstr = json.dumps(text, encoding='GBK')
        jstr = json.dumps(text,encoding='GBK')
    js = json.loads(jstr)
    # df = pd.DataFrame(pd.read_json(js, dtype={'code':object}),columns=ct.MARKET_COLUMNS)
    # log.debug("Market json:%s"%js[:1])
    df = pd.DataFrame(pd.read_json(js, dtype={'code': object}),
                      columns=ct.SINA_Market_COLUMNS)

    '''
    df = df.loc[df.volume >= 0]
    df = cct.filter_delisted_stocks(df)
    return df


config_ini = cct.get_ramdisk_dir() + os.path.sep+ 'h5config.txt'
jsonfname = 'jsonlimit'
json_time = cct.get_config_value_wencai(config_ini,jsonfname,currvalue=time.time(),xtype='time',update=False)


def get_sina_Market_json_src(market='all', showtime=True, num='100', retry_count=3, pause=0.001):
    start_t = time.time()
#   qq stock api
#    http://qt.gtimg.cn/q=sz000858,sh600199
#    http://blog.csdn.net/ustbhacker/article/details/8365756
    # url="http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=50&sort=changepercent&asc=0&node=sh_a&symbol="
    # SINA_REAL_PRICE_DD = '%s%s/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=%s&sort=changepercent&asc=0&node=%s&symbol=%s'
    """
        一次性获取最近一个日交易日所有股票的交易数据
    return
    -------
      DataFrame
           属性：代码，名称，涨跌幅，现价，开盘价，最高价，最低价，最日收盘价，成交量，换手率
    """
    # ct._write_head()

    h5_fname = 'get_sina_all_ratio'
    # h5_table = 'all'
    h5_table = 'all'+'_'+str(num)
    # if market == 'all':
    limit_time = cct.sina_dd_limit_time
    h5 = h5a.load_hdf_db(h5_fname, table=h5_table,limit_time=limit_time)
    if h5 is not None and len(h5) > 0 and 'timel' in h5.columns:
        o_time = h5[h5.timel != 0].timel
        if len(h5) < 2000:
            log.error("h5 not full data")
            o_time = []
        if len(o_time) > 0:
            o_time = o_time[0]
            l_time = time.time() - o_time
            return_hdf_status = not cct.get_work_time() or (cct.get_work_time() and l_time < limit_time)
            if return_hdf_status:
                log.info("load hdf data:%s %s %s"%(h5_fname,h5_table,len(h5)))
                dd = None
                if market == 'all':
                    # co_inx = [inx for inx in h5.index if str(inx).startswith(('6','30','00','688','43','83','87','92'))]
                    co_inx = [inx for inx in h5.index if str(inx).startswith(cct.code_startswith)]
                elif market == 'sh':
                    co_inx = [inx for inx in h5.index if str(inx).startswith(('6'))]
                elif market == 'sz':
                    co_inx = [inx for inx in h5.index if str(inx).startswith(('00'))]
                elif market == 'cyb':
                    co_inx = [inx for inx in h5.index if str(inx).startswith(('30'))]
                elif market == 'kcb':
                    co_inx = [inx for inx in h5.index if str(inx).startswith(('688'))]
                elif market == 'bj':  
                    co_inx = [inx for inx in h5.index if str(inx).startswith(('43','83','87','92'))]
                else:
                    log.error('market is not Find:%s'%(market))
                    codel = cct.read_to_blocknew(market)
                    co_inx = [inx for inx in codel if inx in h5.index]
                dd = h5.loc[co_inx]
                if len(dd) > 100:
                    log.info("return sina_ratio:%s"%(len(dd)))
                    return dd

    if h5 is None or market=='all':
        url_list=[]
        for m in ['sh_a','sz_a','hs_bjs']:
            mlist=_get_sina_Market_url(m, num=num)
            for l in mlist:url_list.append(l)
    else:
        url_list=_get_sina_Market_url(ct.SINA_Market_KEY[market], num=num)
    df = pd.DataFrame()
    # data['code'] = symbol
    # df = df.append(data, ignore_index=True)
    # results = cct.to_mp_run(_parsing_Market_price_json, url_list)
    # urltest ='http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=100&sort=changepercent&asc=0&node=sh_a&symbol='
    if len(url_list) > 0:
        log.debug("cct.to_asyncio_run:_parsing_Market_price_json:%s"%(url_list[0]))
        results = cct.to_asyncio_run(url_list, _parsing_Market_price_json)
    else:
        results = []
    if len(results)>0:

        df = pd.concat(results, ignore_index=True)
        if 'ratio' in df.columns:
            df['ratio']=df['ratio'].apply(lambda x:round(float(x),2))
        df['percent']=df['percent'].apply(lambda x:round(float(x),2))
        if 'amount' in df.columns:
            df['amount'] = pd.to_numeric(df['amount'], errors='coerce').fillna(0.0)

    if df is not None and len(df) > 0:
        if 'code' in df.columns:
            df=df.drop_duplicates('code')
            df = df.set_index('code')
        if market=='all':
            h5 = h5a.write_hdf_db(h5_fname, df, table=h5_table,append=False)
        else:
            h5 = h5a.write_hdf_db(h5_fname, df, table=h5_table,append=True)
        if showtime: print(("Market-df:%s %s" % (format((time.time() - start_t), '.1f'), len(df))), end=' ')

        if market == 'all':
            co_inx = [inx for inx in df.index if str(inx).startswith(cct.code_startswith)]
            df = df.loc[co_inx]            
        elif market == 'sh':
            co_inx = [inx for inx in df.index if str(inx).startswith(('6'))]
            df = df.loc[co_inx]            
        elif market == 'sz':
            co_inx = [inx for inx in df.index if str(inx).startswith(('00'))]
            df = df.loc[co_inx]            
        elif market == 'cyb':
            co_inx = [inx for inx in df.index if str(inx).startswith(('30'))]
            df = df.loc[co_inx]
        df = cct.filter_delisted_stocks(df)
        return df
    else:
        if showtime:print(("no data Market-df:%s" % (format((time.time() - start_t), '.2f'))))
        log.error("no data Market-df:%s"%(url_list[0]))
        return []


def get_base_path():
    """
    获取程序基准路径。在 Windows 打包环境 (Nuitka/PyInstaller) 中，
    使用 Win32 API 优先获取真实的 EXE 目录。
    """
    
    # 检查是否为 Python 解释器运行
    is_interpreter = os.path.basename(sys.executable).lower() in ('python.exe', 'pythonw.exe')
    
    # 🚀 Nuitka 专属定制局部修复：如果是由 Nuitka 打包编译，强行将 is_interpreter 设为 False，避免误入脚本模式
    if "__compiled__" in globals() or "NUITKA_ONEFILE_DIRECTORY" in os.environ:
        is_interpreter = False
    
    # 1. 普通 Python 脚本模式
    if is_interpreter and not getattr(sys, "frozen", False):
        # 只有当它是 python.exe 运行 且 没有 frozen 标志时，才进入脚本模式
        try:
            # 此时 __file__ 是可靠的
            path = os.path.dirname(os.path.abspath(__file__))
            log.info(f"[DEBUG] Path Mode: Python Script (__file__). Path: {path}")
            return path
        except NameError:
             pass # 忽略交互模式
    
    # 2. Windows 打包模式 (Nuitka/PyInstaller EXE 模式)
    # 只要不是解释器运行，或者 sys.frozen 被设置，我们就认为是打包模式
    if sys.platform.startswith('win'):
        try:
            # 无论是否 Onefile，Win32 API 都会返回真实 EXE 路径
            real_path = cct._get_win32_exe_path()
            
            # 核心：确保我们返回的是 EXE 的真实目录
            if real_path != os.path.dirname(os.path.abspath(sys.executable)):
                 # 这是一个强烈信号：sys.executable 被欺骗了 (例如 Nuitka Onefile 启动器)，
                 # 或者程序被从其他地方调用，我们信任 Win32 API。
                 log.info(f"[DEBUG] Path Mode: WinAPI (Override). Path: {real_path}")
                 return real_path
            
            # 如果 Win32 API 结果与 sys.executable 目录一致，且我们处于打包状态
            if not is_interpreter:
                 log.info(f"[DEBUG] Path Mode: WinAPI (Standalone). Path: {real_path}")
                 return real_path

        except Exception:
            pass 

    # 3. 最终回退（适用于所有打包模式，包括 Linux/macOS）
    if getattr(sys, "frozen", False) or not is_interpreter:
        path = os.path.dirname(os.path.abspath(sys.executable))
        log.info(f"[DEBUG] Path Mode: Final Fallback. Path: {path}")
        return path

    # 4. 极端脚本回退
    log.info(f"[DEBUG] Path Mode: Final Script Fallback.")
    return os.path.dirname(os.path.abspath(sys.argv[0]))

BASE_DIR = get_app_root()

# --------------------------------------
# STOCK_CODE_PATH 专用逻辑 (统一从 sys_utils 导入 get_conf_path)
# --------------------------------------


from configobj import ConfigObj
import datetime
import os
# http://www.cnblogs.com/qq78292959/archive/2013/07/25/3213939.html

_BIGCOUNT_LOCK = threading.RLock()
_BIGCOUNT_MEM_CACHE = {}


def _bigcount_safe_int(val, default=0):
    try:
        if val is None or val == "":
            return default
        return int(float(str(val).strip()))
    except (TypeError, ValueError):
        return default


def _bigcount_safe_float(val, default=0.0):
    try:
        if val is None or val == "":
            return default
        v = float(str(val).strip())
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except (TypeError, ValueError):
        return default


def _resolve_bigcount_trade_dates(now_dt):
    """解析大单统计当前对应的有效交易日与上一交易日。"""
    today_str = now_dt.strftime("%Y-%m-%d")
    now_hm = now_dt.hour * 100 + now_dt.minute
    try:
        is_today_td = bool(cct.get_day_istrade_date(today_str))
    except Exception:
        is_today_td = now_dt.weekday() < 5

    def _prev_td(base_date_str):
        try:
            prev = cct.get_lastdays_trade_date(1, base_date_str)
            if prev:
                return str(prev)[:10]
        except Exception:
            pass
        dt = datetime.datetime.strptime(base_date_str, "%Y-%m-%d").date() - datetime.timedelta(days=1)
        while dt.weekday() >= 5:
            dt -= datetime.timedelta(days=1)
        return dt.strftime("%Y-%m-%d")

    is_pre_open = False
    if is_today_td:
        if now_hm >= 925:
            active_trade_date = today_str
            prev_trade_date = _prev_td(today_str)
        else:
            is_pre_open = True
            active_trade_date = _prev_td(today_str)
            prev_trade_date = _prev_td(active_trade_date)
    else:
        active_trade_date = _prev_td(today_str)
        prev_trade_date = _prev_td(active_trade_date)

    return today_str, now_hm, is_today_td, is_pre_open, active_trade_date, prev_trade_date


def get_big_count_info(
    count=None,
    write=False,
    force_refresh=False,
    max_age=None,
    now_dt=None,
    offline_only=False,
):
    """
    获取并维护全市场大单统计 ([BigCount])，对齐系统虚拟量比 (ratio_t) 并完整记录日期与昨日基准。

    count.ini [BigCount] 字段契约:
    - type2: 当前/最近交易日的大单数量（手/笔，原始整数）
    - date: type2 所属交易日 (YYYY-MM-DD)
    - ratio: 大单虚拟量比 (对齐 cct.get_work_time_ratio, 保留2位小数)
    - big_v: 虚拟全天预估大单总量 (big_now / ratio_t)
    - last_type2: 上一交易日收盘大单基准（盘中不可被覆盖）
    - last_date: last_type2 所属上一交易日 (YYYY-MM-DD)
    - updated_at: 最近更新时间戳
    """
    if now_dt is None:
        now_dt = datetime.datetime.now()

    today_str, now_hm, is_today_td, is_pre_open, active_trade_date, prev_trade_date = (
        _resolve_bigcount_trade_dates(now_dt)
    )

    try:
        ratio_t = float(cct.get_work_time_ratio(resample="d", now_time=now_dt))
    except Exception:
        ratio_t = 1.0
    ratio_t = max(0.05, min(ratio_t, 1.0))

    conf_ini = get_conf_path("count.ini")
    if not conf_ini:
        log.critical("count.ini 路径解析失败")
        return {
            "big_now": 0,
            "big_now_wan": 0.0,
            "ratio": 1.0,
            "big_v": 0,
            "big_v_wan": 0.0,
            "last_type2": 0,
            "last_type2_wan": 0.0,
            "date": "",
            "last_date": "",
            "active_trade_date": active_trade_date,
            "is_current_trade_date": False,
            "ratio_t": ratio_t,
            "is_intraday": False,
            "updated_at": "",
            "source": "missing",
        }

    ttl = float(max_age if max_age is not None else getattr(ct, "bigcount_logtime", 360) or 360)
    conf_key = (os.path.normcase(os.path.abspath(conf_ini)), active_trade_date)

    stored_type2 = 0
    stored_date = ""
    stored_ratio = 0.0
    stored_big_v = 0
    stored_last_type2 = 0
    stored_last_date = ""
    stored_updated_at = ""

    with _BIGCOUNT_LOCK:
        if os.path.exists(conf_ini) and os.path.getsize(conf_ini) > 0:
            try:
                cfg_read = ConfigObj(conf_ini, encoding="UTF8")
                sec = cfg_read.get("BigCount", {}) if isinstance(cfg_read, dict) else {}
                stored_type2 = _bigcount_safe_int(sec.get("type2", 0))
                stored_date = str(sec.get("date", "") or "").strip()[:10]
                stored_ratio = _bigcount_safe_float(sec.get("ratio", 0.0))
                stored_big_v = _bigcount_safe_int(sec.get("big_v", 0))
                stored_last_type2 = _bigcount_safe_int(sec.get("last_type2", 0))
                stored_last_date = str(sec.get("last_date", "") or "").strip()[:10]
                stored_updated_at = str(sec.get("updated_at", "") or "").strip()
            except Exception as exc:
                log.warning(f"读取 count.ini 异常: {exc}")

        mem_entry = _BIGCOUNT_MEM_CACHE.get(conf_key)
        mem_valid = bool(
            mem_entry
            and mem_entry.get("big_now", 0) > 0
            and (time.monotonic() - float(mem_entry.get("ts", 0.0))) < ttl
        )

    fetched_now = 0
    source = "ini"
    if count is not None:
        fetched_now = _bigcount_safe_int(count)
        source = "param"
    elif offline_only:
        fetched_now = 0
        source = "ini"
    elif is_pre_open and stored_date == active_trade_date and stored_type2 > 0:
        fetched_now = stored_type2
        source = "ini"
    elif (not force_refresh) and mem_valid:
        fetched_now = int(mem_entry["big_now"])
        source = "cache"
    else:
        # 锁外请求网络接口，避免阻塞并发读 ini 的调用方
        try:
            fetched_now = _bigcount_safe_int(sina_json_Big_Count())
        except Exception as exc:
            log.warning(f"获取新浪大单总数异常: {exc}")
            fetched_now = 0
        try:
            cct.get_config_value_ramfile("bigcount_logtime", currvalue=time.time(), xtype="time", update=True)
        except Exception:
            pass
        if fetched_now > 0:
            source = "sina"
            with _BIGCOUNT_LOCK:
                _BIGCOUNT_MEM_CACHE[conf_key] = {
                    "ts": time.monotonic(),
                    "big_now": fetched_now,
                }
        else:
            source = "fallback"

    with _BIGCOUNT_LOCK:
        cur_type2 = 0
        cur_date = ""
        last_type2 = 0
        last_date = ""

        if not stored_date:
            # 历史遗留无日期 count.ini 智能迁移
            if fetched_now > 0:
                if stored_type2 > 0 and stored_type2 == fetched_now:
                    cur_type2 = fetched_now
                    cur_date = active_trade_date
                    if stored_last_type2 > 0:
                        last_type2 = stored_last_type2
                        last_date = stored_last_date or prev_trade_date
                    elif stored_ratio > 0 and abs(stored_ratio - 1.0) > 1e-6:
                        last_type2 = max(1, int(round(stored_type2 / stored_ratio)))
                        last_date = prev_trade_date
                    else:
                        last_type2 = stored_type2
                        last_date = prev_trade_date
                elif stored_type2 > 0:
                    if (
                        count is None
                        and is_today_td
                        and 925 <= now_hm < 935
                        and now_hm < 931
                        and fetched_now > stored_type2 * 0.5
                    ):
                        cur_type2 = stored_type2
                        cur_date = prev_trade_date
                        last_type2 = stored_last_type2
                        last_date = stored_last_date
                        source = "stale_guard"
                    else:
                        last_type2 = stored_type2
                        last_date = prev_trade_date
                        cur_type2 = fetched_now
                        cur_date = active_trade_date
                else:
                    cur_type2 = fetched_now
                    cur_date = active_trade_date
            else:
                cur_type2 = stored_type2
                cur_date = active_trade_date if (stored_type2 > 0 and (is_pre_open or not is_today_td)) else ""
                last_type2 = stored_last_type2
                last_date = stored_last_date
        elif stored_date == active_trade_date:
            # 同交易日更新（严格锁定昨日基准 last_type2）
            last_type2 = stored_last_type2 if stored_last_type2 > 0 else stored_type2
            last_date = stored_last_date or prev_trade_date
            cur_date = active_trade_date
            if fetched_now > 0:
                if count is None and is_today_td and 925 <= now_hm < 1500:
                    cur_type2 = max(fetched_now, stored_type2)
                else:
                    cur_type2 = fetched_now
            else:
                cur_type2 = stored_type2
        elif stored_date < active_trade_date:
            # 跨交易日滚动：将上一有效记录晋升为 last_type2
            rolled_last_type2 = stored_type2 if stored_type2 > 0 else stored_last_type2
            rolled_last_date = stored_date if stored_type2 > 0 else stored_last_date

            stale_open = bool(
                count is None
                and is_today_td
                and 925 <= now_hm < 935
                and fetched_now > 0
                and rolled_last_type2 > 0
                and (fetched_now == rolled_last_type2 or (now_hm < 931 and fetched_now > rolled_last_type2 * 0.5))
            )
            if stale_open:
                fetched_now = 0
                source = "stale_guard"

            if fetched_now > 0:
                cur_type2 = fetched_now
                cur_date = active_trade_date
                last_type2 = rolled_last_type2
                last_date = rolled_last_date
            else:
                cur_type2 = stored_type2
                cur_date = stored_date
                last_type2 = stored_last_type2
                last_date = stored_last_date
        else:
            # stored_date > active_trade_date（如回测模拟早期时间点或时钟回拨）：只读保护不覆盖
            cur_type2 = stored_type2
            cur_date = stored_date
            last_type2 = stored_last_type2
            last_date = stored_last_date

        # 与系统虚拟量比对齐：仅当日有效盘中时段按 ratio_t 外推；非当日/盘后/休市基准比例为 1.0
        is_live_today = bool(cur_date == today_str and is_today_td and now_hm >= 925)
        effective_ratio_t = ratio_t if is_live_today else 1.0
        is_intraday = bool(is_live_today and 925 <= now_hm < 1500 and effective_ratio_t < 1.0)

        if cur_type2 > 0 and last_type2 > 0:
            raw_ratio = cur_type2 / (float(last_type2) * effective_ratio_t)
            bigRt = round(min(50.0, max(0.01, raw_ratio)), 2)
        elif cur_type2 > 0 and stored_ratio > 0 and cur_date == stored_date:
            bigRt = round(stored_ratio, 2)
        elif cur_type2 > 0:
            bigRt = 1.0
        else:
            bigRt = 0.0

        big_v = int(round(cur_type2 / effective_ratio_t)) if cur_type2 > 0 else 0
        updated_at = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        if write and cur_type2 > 0 and cur_date:
            should_write = (
                (not os.path.exists(conf_ini))
                or stored_date != cur_date
                or stored_type2 != cur_type2
                or stored_last_type2 != last_type2
                or stored_last_date != last_date
                or abs(stored_ratio - bigRt) >= 0.005
                or stored_big_v != big_v
            )
            if should_write:
                try:
                    conf_dir = os.path.dirname(os.path.abspath(conf_ini))
                    if conf_dir:
                        os.makedirs(conf_dir, exist_ok=True)
                    cfg_write = ConfigObj(encoding="UTF8")
                    cfg_write["BigCount"] = {
                        "type2": str(cur_type2),
                        "date": cur_date,
                        "ratio": f"{bigRt:.2f}",
                        "big_v": str(big_v),
                        "last_type2": str(last_type2),
                        "last_date": last_date,
                        "updated_at": updated_at,
                    }
                    tmp_path = f"{conf_ini}.tmp_{os.getpid()}_{threading.get_ident()}"
                    cfg_write.filename = tmp_path
                    cfg_write.write()
                    if os.path.exists(tmp_path):
                        os.replace(tmp_path, conf_ini)
                    stored_updated_at = updated_at
                    log.info(
                        f"[BigCount] 更新 count.ini: date={cur_date} type2={cur_type2} "
                        f"ratio={bigRt:.2f} big_v={big_v} last={last_type2}({last_date})"
                    )
                except Exception as exc:
                    log.warning(f"[BigCount] 写入 count.ini 失败: {exc}")

        return {
            "big_now": int(cur_type2),
            "big_now_wan": round(cur_type2 / 10000.0, 2) if cur_type2 > 0 else 0.0,
            "ratio": float(bigRt),
            "big_v": int(big_v),
            "big_v_wan": round(big_v / 10000.0, 2) if big_v > 0 else 0.0,
            "last_type2": int(last_type2),
            "last_type2_wan": round(last_type2 / 10000.0, 2) if last_type2 > 0 else 0.0,
            "date": cur_date,
            "last_date": last_date,
            "active_trade_date": active_trade_date,
            "is_current_trade_date": bool(cur_type2 > 0 and cur_date == active_trade_date),
            "ratio_t": float(effective_ratio_t),
            "is_intraday": is_intraday,
            "updated_at": stored_updated_at or updated_at,
            "source": source,
        }


def getconfigBigCount(count=None, write=False):
    info = get_big_count_info(count=count, write=write)
    return [info["big_now"], info["ratio"], info["big_v"]]


# =========================
# 新浪网络通信基础设施与自适应协议状态机
# =========================
_SINA_PROTOCOL_STATE = {
    'preferred': 'http',          # 🚀 新浪行情中心原生运行在 HTTP 上，优先使用以消除 SSL 握手延迟与 443 端口排队超时
    'degrade_until': 0.0,
    'consecutive_http_fails': 0,
}
_SINA_PROTOCOL_LOCK = threading.Lock()
_SINA_HTTP_LOCAL = threading.local()
_SINA_HDF_LOCK = threading.RLock()

sinaddheader = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Referer': 'https://vip.stock.finance.sina.com.cn/quotes_service/view/cn_bill_all.php',
    'Accept': '*/*',
}

def _get_active_url_by_protocol(url: str) -> str:
    """默认优先使用低延迟高可用的 HTTP 直通，仅在 HTTP 故障时自适应切换 HTTPS 保底"""
    now = time.time()
    with _SINA_PROTOCOL_LOCK:
        if now < _SINA_PROTOCOL_STATE['degrade_until']:
            # 处于 HTTPS 容灾期
            if url.startswith('http://'):
                return 'https://' + url[7:]
            return url
        else:
            # 正常优先走 HTTP 直通，消除握手与连接排队 ReadTimeout
            if url.startswith('https://'):
                return 'http://' + url[8:]
            return url

def _mark_http_failed():
    """记录 HTTP 失败，连续 2 次失败后开启 60s 的 HTTPS 容灾期"""
    with _SINA_PROTOCOL_LOCK:
        _SINA_PROTOCOL_STATE['consecutive_http_fails'] += 1
        if _SINA_PROTOCOL_STATE['consecutive_http_fails'] >= 2:
            _SINA_PROTOCOL_STATE['preferred'] = 'https'
            _SINA_PROTOCOL_STATE['degrade_until'] = time.time() + 60.0
            log.warning("[SINA-PROTOCOL-SWITCH] HTTP 连续异常，临时开启 60s HTTPS 容灾模式！")

def _mark_http_succeeded():
    """HTTP 成功时重置连续失败计数"""
    with _SINA_PROTOCOL_LOCK:
        _SINA_PROTOCOL_STATE['consecutive_http_fails'] = 0

def _get_worker_session():
    """为当前线程获取或创建带连接池复用的 Session"""
    session = getattr(_SINA_HTTP_LOCAL, 'session', None)
    if session is None:
        session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=0)
        session.mount('https://', adapter)
        session.mount('http://', adapter)
        _SINA_HTTP_LOCAL.session = session
    return session

def _read_sina_market_text(url, timeout=(1.5, 3.0)):
    """获取行情市场数据，默认优先 HTTP 直通（0.2s 极速），异常时自适应切 HTTPS 保底"""
    session = _get_worker_session()
    active_url = _get_active_url_by_protocol(url)
    try:
        response = session.get(active_url, headers=sinaheader, timeout=timeout)
        if active_url.startswith('http://'):
            _mark_http_succeeded()
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        is_http = active_url.startswith('http://')
        if is_http:
            _mark_http_failed()
            fallback_url = 'https://' + active_url[7:]
            log.info(f"[SINA-HTTP-FALLBACK] {type(exc).__name__}: {exc}; 回退尝试 HTTPS - URL {fallback_url}")
            response = session.get(fallback_url, headers=sinaheader, timeout=(1.5, 3.0))
        else:
            fallback_url = 'http://' + active_url[8:]
            log.info(f"[SINA-HTTPS-FALLBACK] {type(exc).__name__}: {exc}; 切换 HTTP 直通 - URL {fallback_url}")
            response = session.get(fallback_url, headers=sinaheader, timeout=(1.5, 3.0))
    with response:
        response.raise_for_status()
        response.encoding = 'utf-8'
        return response.text

def _read_sina_dd_text(url, timeout=(1.5, 3.0)):
    """获取大单数据，使用专用大单 Referer 头并自适应降级"""
    session = _get_worker_session()
    active_url = _get_active_url_by_protocol(url)
    try:
        response = session.get(active_url, headers=sinaddheader, timeout=timeout)
        if active_url.startswith('http://'):
            _mark_http_succeeded()
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        is_http = active_url.startswith('http://')
        if is_http:
            _mark_http_failed()
            fallback_url = 'https://' + active_url[7:]
            log.info(f"[SINA-DD-HTTP-FALLBACK] {type(exc).__name__}: {exc}; 回退尝试 HTTPS - URL {fallback_url}")
            response = session.get(fallback_url, headers=sinaddheader, timeout=(1.5, 3.0))
        else:
            fallback_url = 'http://' + active_url[8:]
            log.info(f"[SINA-DD-HTTPS-FALLBACK] {type(exc).__name__}: {exc}; 切换 HTTP 直通 - URL {fallback_url}")
            response = session.get(fallback_url, headers=sinaddheader, timeout=(1.5, 3.0))
    with response:
        response.raise_for_status()
        response.encoding = 'utf-8'
        return response.text


def sina_json_Big_Count(vol='1', type='0', num='10000'):
    """获取大单总量"""
    vol_str = str(vol)
    vol_val = ct.DD_VOL_List.get(vol_str, '40000')
    url = ct.JSON_DD_CountURL % (vol_val, type)
    log.info("Big_Count_url:%s" % url)
    try:
        data = _read_sina_dd_text(url, timeout=(2.0, 4.0))
        count = re.findall(r'(\d+)', data, re.S)
        log.debug("Big_Count_count:%s" % count)
        return int(count[0]) if count else 0
    except Exception as e:
        log.warning(f"Big_Count fetch error: {e}")
        return 0

def _get_sina_json_dd_url(vol='0', type='0', num='10000', count=None, max_pages=8):
    urllist = []
    vol = str(vol)
    type = str(type)
    num = str(num)
    vol_val = ct.DD_VOL_List.get(vol, '40000')
    if count is None:
        url = ct.JSON_DD_CountURL % (vol_val, type)
        log.info("_json_dd_url:%s" % url)
        try:
            data = _read_sina_dd_text(url, timeout=(2.0, 4.0))
            count_match = re.findall(r'(\d+)', data, re.S)
            count = count_match[0] if count_match else 0
        except Exception as e:
            log.warning(f"_json_dd_url count error: {e}")
            count = 0

        if count and int(count) > 0:
            bigcount = getconfigBigCount(count, write=False)
            print(("Big:%s V:%s " % (bigcount[0], bigcount[1])), end=' ')
            page_count = int(math.ceil(int(count) / int(num)))
            # 🚀 有界保护：限制抓取最新 max_pages 页（例如 8 页 = 80,000 条明细已涵盖全市场全部活跃股），避免 38 页 50MB 刷屏引发反爬限流
            target_pages = min(page_count, max_pages)
            for page in range(1, target_pages + 1):
                url = ct.JSON_DD_Data_URL_Page % (int(num), page, vol_val, type)
                urllist.append(url)
        else:
            log.error("url Count error:%s count:%s" % (url, count))
            return []
    else:
        page = int(math.ceil(int(count) / int(num)))
        target_pages = min(page, max_pages)
        for p in range(1, target_pages + 1):
            url = ct.JSON_DD_Data_URL_Page % (int(num), p, vol_val, type)
            urllist.append(url)
    return urllist


def _parsing_sina_dd_price_json(url):
    """
    处理当日大单分页数据，格式为json
    """
    ct._write_console()
    try:
        text = _read_sina_dd_text(url, timeout=(1.8, 3.5))
    except Exception as e:
        log.warning(f"大单拉取异常: {e} - URL {url}")
        return pd.DataFrame()

    if not text or len(text) < 10 or 'finproduct@staff.sina.com.cn' in text:
        return pd.DataFrame()

    text = text.replace('symbol', 'code')
    try:
        js = json.loads(text)
    except Exception as e:
        log.warning(f"大单 JSON 解析失败: {e}")
        return pd.DataFrame()

    if not isinstance(js, list) or not js:
        return pd.DataFrame()

    df = pd.DataFrame(js, columns=ct.DAY_REAL_DD_COLUMNS)
    df = df.drop('symbol', axis=1, errors='ignore')
    if 'volume' in df.columns:
        df = df.loc[df.volume.astype(str) > '0']
    return df


async def _fetch_with_dd_delay(url, pause_range):
    now = time.time()
    if now < g_sina_blocked.get('blocked_until', 0):
        wait = g_sina_blocked['blocked_until'] - now
        log.debug(f"[SINA-DD-COOLING-SKIP] 剩余 {wait:.1f}s，立即返回缓存，不等待")
        return None

    try:
        loop = asyncio.get_running_loop()
        df = await loop.run_in_executor(None, _parsing_sina_dd_price_json, url)
        if df is None or df.empty:
            df = None
    except Exception as e:
        log.warning(f"Fetch dd url error: {url}, {e}")
        df = None

    if df is not None and not df.empty:
        sleep_t = random.uniform(*pause_range)
        await asyncio.sleep(sleep_t)
    return df


def get_sina_all_json_dd(vol='0', type='0', num='10000', retry_count=3, pause=0.001, batch_size=5, pause_range=(0.1, 0.4)):
    """
    一次性获取最近一个交易日所有股票的大单交易数据并落盘 HDF5
    """
    start_t = time.time()
    h5_fname = 'get_sina_all_dd'
    vol_str = str(vol)
    vol_val = ct.DD_VOL_List.get(vol_str, '40000')
    h5_table = 'all' + '_' + vol_val + '_' + str(num)
    base_limit = cct.sina_dd_limit_time

    batch_size, pause_range, force_cache, limit_time = _get_dynamic_fetch_params(
        batch_size, pause_range, base_limit
    )

    # 🚀 磁盘 HDF 快照优先加载（timelimit=False 永不误判为 None）
    h5 = h5a.load_hdf_db(h5_fname, table=h5_table, timelimit=False)
    if (h5 is None or h5.empty) and h5_table != 'all':
        h5 = h5a.load_hdf_db(h5_fname, table='all', timelimit=False)

    has_cached = (h5 is not None and not h5.empty and len(h5) > 100)
    now_ts = time.time()

    # 1. 若处于退避/冷却期，直接返回可用缓存
    if now_ts < g_sina_blocked.get('blocked_until', 0) and has_cached:
        log.debug(f"[SINA-DD-CACHE-HIT] 系统处于API退避期，直接返回已有 HDF 缓存 ({len(h5)} 只股票)")
        return h5

    # 2. 检查缓存新鲜度
    if has_cached and 'timel' in h5.columns:
        o_time = h5[h5.timel != 0].timel
        if len(o_time) > 0:
            o_time = o_time.iloc[0] if hasattr(o_time, 'iloc') else o_time[0]
            l_time = now_ts - o_time
            if cct.get_work_time() and l_time < limit_time:
                log.info(f"load fresh hdf data:{h5_fname} {h5_table} {len(h5)} (l_time={l_time:.1f}s)")
                return h5

    # 3. 非交易日（周末/假期）极速拦截：已有合规缓存时 0 毫秒穿透返回
    is_trade_day = cct.get_trade_date_status() if hasattr(cct, 'get_trade_date_status') else True
    if not is_trade_day and has_cached and len(h5) >= 1000:
        log.debug(f"[HDF-WEEKEND-HIT] 非交易日，直接使用磁盘 HDF 大单缓存 ({len(h5)} 只股票)")
        return h5

    log.info(f"[SINA-DD-REFRESH] 开始在线刷新大单数据 vol={vol_val} num={num} limit_time={limit_time}")
    url_list = _get_sina_json_dd_url(vol, type, num, max_pages=8)
    if not url_list:
        log.warning(f"[SINA-DD-EMPTY-URL] 未能生成大单 URL，回退缓存 (has_cached={has_cached})")
        return h5 if has_cached else []

    df_list = []
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("event loop is closed")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    total_batches = (len(url_list) + batch_size - 1) // batch_size
    fetch_start = time.monotonic()
    max_wall_time = 25.0

    for i in range(0, len(url_list), batch_size):
        if time.monotonic() - fetch_start >= max_wall_time:
            log.warning(f"[SINA-DD-TIMEOUT] 大单抓取超过总时限 {max_wall_time}s，截断已获取数据")
            break

        tasks = [_fetch_with_dd_delay(u, pause_range) for u in url_list[i:i + batch_size]]
        try:
            rs = loop.run_until_complete(asyncio.gather(*tasks))
            for r in rs:
                if r is not None and not r.empty:
                    df_list.append(r)
        except Exception as e:
            log.warning(f"[SINA-DD-BATCH-FAIL] 批次拉取异常: {e}")
            break

    if not df_list:
        log.error("[SINA-DD-NO-DATA] 在线大单未获取到任何有效数据")
        return h5 if has_cached else []

    df = pd.concat(df_list, ignore_index=True)
    if len(df) > 50:
        time_drop = time.time()
        df['couts'] = df.groupby('code')['code'].transform('count')
        df = df.sort_values(by='couts', ascending=False)
        df = df.drop_duplicates('code')
        df['ticktime'] = df['ticktime'].astype(str)
        today_str = time.strftime('%Y-%m-%d')
        mask_short = df['ticktime'].str.len() == 8
        if mask_short.any():
            df.loc[mask_short, 'ticktime'] = today_str + ' ' + df.loc[mask_short, 'ticktime']

        df['ticktime'] = pd.to_datetime(df['ticktime'], errors='coerce')
        df['code'] = df['code'].astype(str).str.replace(r'^(sh|sz|bj)', '', regex=True)
        df['timel'] = int(time.time())

        if len(df) > 0:
            df = df.set_index('code')
            with _SINA_HDF_LOCK:
                h5a.write_hdf_db(h5_fname, df, table=h5_table, append=False)
                # 🚀 同时兼容落地 'all' 表，确保外部调用 load_hdf_db(table='all') 100% 成功
                h5a.write_hdf_db(h5_fname, df, table='all', append=False)
            log.info(f"get_sina_all_json_dd 成功写入 {len(df)} 只股票至 {h5_fname} (耗时 {time.time()-start_t:.2f}s)")
        print(f" dd-df:{time.time()-start_t:.2f}", end=' ')
        return df
    else:
        print(f"url:{url_list[0]} no data json-df:{time.time()-start_t:.2f}", end=' ')
        return h5 if has_cached else []


def get_sina_all_json_dd_old_2026(vol='0', type='0', num='10000', retry_count=3, pause=0.001):
    start_t = time.time()
    # url="http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=50&sort=changepercent&asc=0&node=sh_a&symbol="
    # SINA_REAL_PRICE_DD = '%s%s/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=%s&sort=changepercent&asc=0&node=%s&symbol=%s'
    #http://vip.stock.finance.sina.com.cn/quotes_service/view/cn_bill_sum.php
    #http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_Bill.GetBillList?num=10000&page=1&sort=ticktime&asc=0&volume=100000&type=0
    #http://vip.stock.finance.sina.com.cn/quotes_service/view/cn_bill_all.php?num=100&page=1&sort=ticktime&asc=0&volume=100000&type=0
    """
        一次性获取最近一个日交易日所有股票的交易数据
    return
    -------
      DataFrame
           属性：代码，名称，涨跌幅，现价，开盘价，最高价，最低价，最日收盘价，成交量，换手率
    """
    # return ''
    h5_fname = 'get_sina_all_dd'
    h5_table = 'all'+'_'+ct.DD_VOL_List[str(vol)]+'_'+str(num)
    limit_time = cct.sina_dd_limit_time
    h5 = h5a.load_hdf_db(h5_fname, table=h5_table,limit_time=limit_time)
    if h5 is not None and not h5.empty and len(h5) > 100 and 'timel' in h5.columns:
       o_time = h5[h5.timel != 0].timel
       if len(o_time) > 0:
           o_time = o_time[0]
           l_time = time.time() - o_time
           log.info(f'limit_time : {limit_time} l_time : {l_time}')
           return_hdf_status = not cct.get_work_time() or (cct.get_work_time() and l_time < limit_time)
           if return_hdf_status:
               log.info("load hdf data:%s %s %s"%(h5_fname,h5_table,len(h5)))
               return h5
    log.info(f'limit_time:{limit_time}')
    url_list = _get_sina_json_dd_url(vol, type, num)
    df = pd.DataFrame()
    if len(url_list)>0:
        log.info("json_dd_url:%s"%url_list[0])
        for url in url_list:
            dd_l = _parsing_sina_dd_price_json(url)
            if len(dd_l) > 2:
                df = pd.concat([df,dd_l])
            else:
                log.error("_parsing_sina_dd_price_json is Null :%s"%(dd_l))
        if df is not None and not df.empty and len(df) > 50:
            time_drop=time.time()
            df['couts']=df.groupby(['code'])['code'].transform('count')
            df=df.sort_values(by='couts',ascending=0)
            df=df.drop_duplicates('code')
            print("djdf:%0.1f"%(time.time()-time_drop), end=' ')
            log.info("sina-DD:%s" % df[:1])
            df = df.loc[:, ['code','name', 'couts', 'kind', 'prev_price','ticktime']]
            df.code=df.code.apply(lambda x:str(x).replace('sh','') if str(x).startswith('sh') else str(x).replace('sz',''))
            if len(df) > 0:
                df = df.set_index('code')
                h5 = h5a.write_hdf_db(h5_fname, df, table=h5_table,append=False)
                log.info("get_sina_all_json_dd:%s"%(len(df)))
            print((" dd-df:%0.2f" % ((time.time() - start_t))), end=' ')
            return df
        else:
            print()
            print(("url:%s no data  json-df:%0.2f"%(url_list[0],(time.time() - start_t))), end=' ')
            return ''
    else:
        print(("Url None json-df:%0.2f "%((time.time() - start_t))), end=' ')
        return ''


def _get_index_url(index, code, qt):
    if index:
        url = ct.HIST_INDEX_URL % (ct.P_TYPE['http'], ct.DOMAINS['vsf'],
                                   code, qt[0], qt[1])
    else:
        url = ct.HIST_FQ_URL % (ct.P_TYPE['http'], ct.DOMAINS['vsf'],
                                code, qt[0], qt[1])
    return url


def _get_hists(symbols, start=None, end=None,
               ktype='D', retry_count=3,
               pause=0.001):
    """
    批量获取历史行情数据，具体参数和返回数据类型请参考get_hist_data接口
    """
    df = pd.DataFrame()
    if isinstance(symbols, list) or isinstance(symbols, set) or isinstance(symbols, tuple) or isinstance(symbols,
                                                                                                         pd.Series):
        for symbol in symbols:
            data = get_hist_data(symbol, start=start, end=end,
                                 ktype=ktype, retry_count=retry_count,
                                 pause=pause)
            data['code'] = symbol
            df = pd.concat(data, ignore_index=True)
        return df
    else:
        return None

def get_sina_dd_count_price_realTime(df='',table='all',vol='0',type='0'):
    '''
    input df count and merge price to df
    '''
#    if table <> 'all':
#        log.error("check market is not all")

    if len(df)==0:
        # df = get_sina_all_json_dd('0')
        df = get_sina_all_json_dd(vol,type)

    if len(df)>0:
        if 'couts' not in df.columns:
            df['couts']=df.groupby(['code'])['code'].transform('count')
        # df=df[(df['kind'] == 'U')]
        df=df.sort_values(by='couts',ascending=0)
        time_drop=time.time()
        df=df.drop_duplicates('code')
        print("ddf:%0.1f"%(time.time()-time_drop), end=' ')
        # df=df[df.price >df.prev_price]
        df = df.loc[:, ['code', 'name', 'couts', 'prev_price']]
        log.info("df.market:%s" % df[:1])

        # dz.loc['sh600110','couts']=dz.loc['sh600110'].values[1]+3
        df=df.set_index('code')
        # df=df.iloc[0:,0:2]
        df['dff']=0

        dp=get_sina_Market_json(table)
        log.info("dp.market:%s" % dp[:1])
        if len(dp)>10:
            dp=dp.dropna()
            time_drop=time.time()
            dp=dp.drop_duplicates('code')
            print("ddp:%0.1f"%(time.time()-time_drop), end=' ')
            log.info("dp to dm.market:%s" % dp[:1])
            dm=pd.merge(df,dp,on='name',how='left')
            # dm=dm.drop_duplicates('code')
            dm=dm.set_index('code')
            dm=dm.dropna('index')
            log.info("dm.market2:%s" % dm[:1])
            # dm.loc[dm.percent>9.9,'percent']=10
            # print dm[-1:]
            dm=dm.loc[:,ct.SINA_DD_Clean_Count_Columns]
            dm.prev_price=dm.prev_price.fillna(0.0)
            dm.rename(columns={'prev_price': 'prev_p'}, inplace=True)

            # print dm[-1:]
        else:
            dm=df
    else:
        dm=''
    return dm
def get_sina_tick_js_LastPrice(symbols):
    symbols_list=''
    if len(symbols) == 0:
        return ''
    if isinstance(symbols, list) or isinstance(symbols, set) or isinstance(symbols, tuple) or isinstance(symbols, pd.Series):
        for code in symbols:
            symbols_list += cct.code_to_symbol(code) + ','
    else:
        symbols_list = cct.code_to_symbol(symbols)
    # print symbol_str
    url="http://hq.sinajs.cn/list=%s"%(symbols_list)
    # print url
    data = cct.get_url_data(url)
    # vollist=re.findall('{data:(\d+)',code)
    # print data
    ulist=data.split(";")
    price_dict={}
    for var in range(0,len(ulist)-1):
        # print var
        if len(ulist)==2:
            code=symbols
        else:
            code=symbols[var]
        tempData = re.search('''(")(.+)(")''', ulist[var]).group(2)
        stockInfo = tempData.split(",")
        # stockName   = stockInfo[0]  #名称
        # stockStart  = stockInfo[1]  #开盘
        stockLastEnd= stockInfo[2]  #昨收盘
        # stockCur    = stockInfo[3]  #当前
        # stockMax    = stockInfo[4]  #最高
        # stockMin    = stockInfo[5]  #最低
        # price_dict[code]=stockLastEnd
        price_dict[code]=float(stockLastEnd)

        # stockUp     = round(float(stockCur) - float(stockLastEnd), 2)
        # stockRange  = round(float(stockUp) / float(stockLastEnd), 4) * 100
        # stockVolume = round(float(stockInfo[8]) / (100 * 10000), 2)
        # stockMoney  = round(float(stockInfo[9]) / (100000000), 2)
        # stockTime   = stockInfo[31]
        # dd={}
    return price_dict


def get_market_LastPrice_sina_js(codeList):
    # time_s=time.time()
    if isinstance(codeList, list) or isinstance(codeList, set) or isinstance(codeList, tuple) or isinstance(codeList, pd.Series):
        if len(codeList)>200:
            # num=int(len(codeList)/cpu_count())
            div_list = cct.get_div_list(codeList, 100)
            # print "ti:",time.time()-time_s
            results = cct.to_mp_run(get_sina_tick_js_LastPrice, div_list)
            # print results
        else:
            results=get_sina_tick_js_LastPrice(codeList)
        # print "time:",time.time()-time_s
        return results
    else:
        print("codeL not list")
        # return get_sina_tick_js_LastPrice(codeList)


def get_market_price_sina_dd_realTime(dp='',vol='0',type='0'):
    '''
    input df count and merge price to df
    '''
    if len(dp)==0:
        dp=get_sina_Market_json()
    if len(dp)>0:
        log.info("Market_realTime:%s"%len(dp))
        dp=dp.fillna(0)
        dp=dp.dropna()
        log.debug("DP:%s" % dp[:1].open)
        dp['dff']=0
        df=get_sina_all_json_dd(vol,type)

        if len(df)>0:
            dm = cct.combine_dataFrame(dp,df.loc[:, ['name', 'couts', 'kind', 'prev_price']])
            log.info("top_now:main:%s subobject:%s dm:%s "%(len(dp),len(df),len(dm)))
            log.debug("dmMerge:%s"%dm.columns[:5])
            dm.couts=dm.couts.fillna(0)
            dm.prev_price=dm.prev_price.fillna(0.0)
            dm.couts=dm.couts.astype(int)
            dm.rename(columns={'prev_price': 'prev_p'}, inplace=True)
        else:
            if len(dp) > 0:
                if 'code' in dp.columns:dp=dp.set_index('code')
                dp['couts'] = 0
                dp['prev_p'] = 0
                dm = dp
            else:
                log.error('dp is None')
                dm = ''

    else:
        dm=''
    # print type(dm)

    return dm


# =========================
# Sina Header
# =========================
sinaheader = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
    'Host': 'vip.stock.finance.sina.com.cn',
    'Referer': 'https://finance.sina.com.cn/',
    'Accept': 'application/json, text/javascript, */*; q=0.01',
    'Connection': 'keep-alive',
}

# =========================
# 全局封禁状态（增强）
# =========================
g_sina_blocked = {
    'last_block_time': 0,
    'last_url': '',
    'blocked_until': 0,   # 封禁结束时间
    'reason': '',         # 封禁原因
    'count': 0,           # 连续封禁次数
    'cooling': False      # 是否在冷却模式
}


def set_blocked(seconds, reason='', url=''):
    now = time.time()
    g_sina_blocked['count'] += 1
    g_sina_blocked['last_block_time'] = now
    g_sina_blocked['reason'] = reason
    g_sina_blocked['last_url'] = url

    # 🚀 连续失败 2 次以上说明确被限制/断网，自动升级为 30~60 分钟延迟避让
    if g_sina_blocked['count'] >= 2:
        penalty = min(1800 * (g_sina_blocked['count'] - 1), 3600)
        g_sina_blocked['cooling'] = True
    else:
        penalty = min(seconds * (1 + g_sina_blocked['count'] * 0.5), 600)

    g_sina_blocked['blocked_until'] = now + penalty

    log.warning(
        f"[SINA-BLOCK] count={g_sina_blocked['count']} "
        f"penalty={penalty:.1f}s ({penalty/60.0:.1f}min) reason={reason} url={url}"
    )

def set_blocked_cooling(reason='', factor=1.23, cooling_sec=1800):
    """
    触发冷却模式：
    - limit_time 按 factor 放大
    - 当天禁止递减
    - 冷却时间默认 1800 秒 (30 分钟) 到 3600 秒 (60 分钟)
    """
    now = time.time()
    cnt = g_sina_blocked.get('count', 0) + 1
    actual_cooling = min(cooling_sec * cnt, 3600)

    g_sina_blocked['blocked_until'] = now + actual_cooling
    g_sina_blocked['reason'] = reason
    g_sina_blocked['count'] = cnt
    g_sina_blocked['cooling'] = True

    # 调整 limit_time
    if hasattr(cct, "sina_dd_limit_time"):
        new_limit = int(cct.sina_dd_limit_time * factor)
        cct.sina_dd_limit_time = new_limit
        log.warning(f"[SINA-COOLING] Triggered due to {reason}, "
                    f"limit_time increased: {new_limit}s, cooling for {actual_cooling/60.0:.1f}min")


def _record_sina_refresh_failure(reason, url=''):
    retry_count = g_sina_blocked.get('retry_count', 0) + 1
    failed_at = time.time()
    backoff_sec = min(60 * (2 ** min(retry_count - 1, 4)), 600)
    g_sina_blocked.update({
        'retry_count': retry_count,
        'count': retry_count,
        'last_failed_ts': failed_at,
        'last_block_time': failed_at,
        'blocked_until': failed_at + backoff_sec,
        'last_url': url,
        'reason': reason,
        'cooling': backoff_sec >= 600,
    })
    return retry_count, backoff_sec


# =========================
# 动态参数计算（功能 3 + 4）
# =========================
def _get_dynamic_fetch_params_increase(base_batch, base_pause, base_limit):
    #尽量使用limit,直到封禁
    is_trade = cct.get_work_time()
    block_cnt = g_sina_blocked['count']

    # batch_size
    if is_trade:
        batch_size = max(5, int(base_batch * 0.4))
    else:
        batch_size = base_batch

    if block_cnt > 0:
        batch_size = max(3, int(batch_size / (1 + block_cnt * 0.7)))

    # pause
    slow = 1 + block_cnt * 0.5
    pause_range = (
        round(base_pause[0] * slow, 2),
        round(base_pause[1] * slow + 0.3, 2)
    )

    # limit_time 联动
    force_cache = False
    limit_time = base_limit
    if block_cnt >= 2:
        limit_time = base_limit * (1 + block_cnt)
        force_cache = True

    return batch_size, pause_range, force_cache, limit_time

def _get_dynamic_fetch_params_noCoolTime(base_batch, base_pause, base_limit):
    """
    反向优化版：
    - base_limit 是当前“已验证安全”的缓存时间
    - 动态逻辑只允许【缩短】limit_time
    - 一旦异常，立即回退到 base_limit
    """

    is_trade = cct.get_work_time()
    block_cnt = g_sina_blocked['count']

    # =========================
    # batch_size（严格防风控限制）
    # =========================
    if is_trade:
        batch_size = min(8, max(3, int(base_batch * 0.4)))
    else:
        batch_size = min(12, max(4, base_batch))

    if block_cnt > 0:
        batch_size = max(3, int(batch_size / (1 + block_cnt * 0.7)))

    # =========================
    # pause（随封禁递增）
    # =========================
    slow = 1 + block_cnt * 0.5
    pause_range = (
        round(base_pause[0] * slow, 2),
        round(base_pause[1] * slow + 0.3, 2)
    )

    # =========================
    # limit_time：倒序缩减
    # =========================
    force_cache = False
    limit_time = base_limit

    if block_cnt >= 2:
        # 失败后的短期冻结由 blocked_until 管理；到期后必须允许一次探测重试。
        limit_time = base_limit

    elif block_cnt == 1:
        # ⚠️ 出现一次异常：不尝试缩减
        limit_time = base_limit

    else:
        # ✅ 完全正常，允许尝试缩减
        if is_trade:
            # 交易时间极保守
            shrink_factor = 0.85
        else:
            # 非交易时间可激进一些
            shrink_factor = 0.65

        limit_time = max(
            int(base_limit * shrink_factor),
            int(base_limit * 0.3)   # 下限保护，防止过快
        )

    return batch_size, pause_range, force_cache, limit_time

def _get_dynamic_fetch_params(base_batch, base_pause, base_limit):
    """
    反向优化版 + 冷却模式：
    - base_limit 是当前“已验证安全”的缓存时间
    - 异常触发冷却 -> limit_time 按系数增长
    - 正常 -> 倒序缩减
    """

    is_trade = cct.get_work_time()
    block_cnt = g_sina_blocked.get('count', 0)

    # =========================
    # 冷却模式优先
    # =========================
    if g_sina_blocked.get('cooling', False) and time.time() < g_sina_blocked.get('blocked_until', 0):
        batch_size = max(3, int(base_batch * 0.3))
        pause_range = (0.8, 1.2)
        force_cache = True
        limit_time = cct.sina_dd_limit_time  # 放大后的冷却值
        return batch_size, pause_range, force_cache, limit_time

    # =========================
    # batch_size（仍然保守）
    # =========================
    if is_trade:
        batch_size = min(8, max(5, int(base_batch * 0.4)))
    else:
        batch_size = min(8, base_batch)

    if block_cnt > 0:
        batch_size = max(3, int(batch_size / (1 + block_cnt * 0.7)))

    # =========================
    # pause（随封禁递增）
    # =========================
    slow = 1 + block_cnt * 0.5
    pause_min = min(0.8, round(base_pause[0] * slow, 2))
    pause_max = min(1.2, max(pause_min, round(base_pause[1] * slow + 0.3, 2)))
    pause_range = (pause_min, pause_max)

    # =========================
    # limit_time：倒序缩减
    # =========================
    force_cache = False
    limit_time = base_limit

    if block_cnt >= 2:
        # blocked_until 到期后允许一次低频探测，不永久锁死在缓存模式。
        limit_time = base_limit

    elif block_cnt == 1:
        # ⚠️ 出现一次异常：不尝试缩减
        limit_time = base_limit

    else:
        # ✅ 完全正常，允许尝试缩减
        shrink_factor = 0.9 if is_trade else 0.65
        limit_time = max(int(base_limit * shrink_factor), int(base_limit * 0.3))
    if not cct.get_work_time():
        force_cache = True
    return batch_size, pause_range, force_cache, limit_time

# =========================
# URL 构建
# =========================
_MARKET_DEFAULT_COUNTS = {
    'sh_a': 2350,
    'sz_a': 2980,
    'hs_bjs': 280,
}
_MARKET_COUNT_CACHE = {}
_MARKET_COUNT_CACHE_EXPIRES = {}
_SINA_REFRESH_LOCK = threading.Lock()
_SINA_CACHE_UNSET = object()


def _get_sina_Market_url(market='sh_a', num='200', deadline=None):
    url_list = []
    now_ts = time.time()
    total_stocks = _MARKET_COUNT_CACHE.get(market)
    if total_stocks is not None and now_ts >= _MARKET_COUNT_CACHE_EXPIRES.get(market, 0):
        total_stocks = None

    has_recent_fail = now_ts < g_sina_blocked.get('blocked_until', 0)
    is_cooling = g_sina_blocked.get('cooling', False) and now_ts < g_sina_blocked.get('blocked_until', 0)

    # 仅在无缓存、无近期失败且未处于冷却期时，才尝试拉取一次
    if total_stocks is None and not has_recent_fail and not is_cooling:
        url = ct.JSON_Market_Center_CountURL % market
        try:
            remaining = (deadline - time.monotonic()) if deadline is not None else 1.0
            if remaining > 0:
                data = _read_sina_market_text(url, timeout=min(1.0, remaining)).strip()
                # Sina returns a JSON string (e.g. '"348"'), not a bare integer.
                data = data.strip('"')
                if re.fullmatch(r'\d{2,5}', data):
                    count = int(data)
                    if 100 <= count <= 20000:
                        total_stocks = count
                        _MARKET_COUNT_CACHE[market] = total_stocks
                        _MARKET_COUNT_CACHE_EXPIRES[market] = now_ts + 3600
        except Exception as e:
            log.warning(f"[SINA-URL-COUNT-ERR] {market} count fetch error: {e}")

    if total_stocks is None:
        total_stocks = _MARKET_DEFAULT_COUNTS.get(market, 2500)
        log.warning(f"[SINA-COUNT-FALLBACK] market={market} 数量查询不可用，暂用估计数量 {total_stocks}；分页可能不完整。")
        _MARKET_COUNT_CACHE[market] = total_stocks
        _MARKET_COUNT_CACHE_EXPIRES[market] = now_ts + 30

    page_size = max(1, int(num))
    page_cnt = max(1, -(-total_stocks // page_size))
    for p in range(1, page_cnt + 1):
        url_list.append(ct.JSON_Market_Center_RealURL % (p, page_size, market))
    return url_list


# =========================
# 数据解析（强风控识别）
# =========================
def _parsing_Market_price_json(url):
    text = _read_sina_market_text(url)
    if not text:
        raise ValueError("empty response")
    if text in ('null', 'None') or text.lstrip().lower().startswith(('<html', '<!doctype')):
        raise ValueError("blocked html/null")

    try:
        text = text.replace('changepercent', 'percent').replace('turnoverratio', 'ratio')
        js = json.loads(text)
    except Exception as exc:
        raise ValueError("json decode failed") from exc

    if not isinstance(js, list) or not js:
        raise ValueError("empty JSON rows")
    df = pd.DataFrame(js, columns=ct.SINA_Market_COLUMNS)
    df = df.loc[df.volume >= 0]
    if df.empty:
        raise ValueError("empty dataframe")

    return df


# =========================
# 异步抓取（自适应节流）
# =========================
async def _fetch_with_delay(url, pause_range, stagger_sec=0.0):
    now = time.time()
    # 🚨 杜绝在网络协程中执行数分钟的超长 sleep 导致主流程卡死！
    if now < g_sina_blocked.get('blocked_until', 0):
        log.warning(f"[SINA-COOLING-SKIP] 当前处于封禁/冷却期 (剩余 {g_sina_blocked['blocked_until'] - now:.1f}s), 快速跳过网络请求并使用缓存！")
        return None

    if stagger_sec > 0:
        await asyncio.sleep(stagger_sec)

    loop = asyncio.get_running_loop()
    df = None
    request_start = time.monotonic()
    try:
        df = await loop.run_in_executor(None, _parsing_Market_price_json, url)
    except Exception as e:
        # 一个批次可能同时有多个 502；失败状态在批次汇总处只记录一次。
        log.error(f"[SINA-REQUEST-FAIL] elapsed={time.monotonic() - request_start:.2f}s {type(e).__name__}: {e} - URL {url}")
        return None

    if df is not None and not df.empty:
        sleep_t = random.uniform(*pause_range)
        await asyncio.sleep(sleep_t)
    return df

def _can_update_limit_time_base(base_limit, limit_time):
    """
    判断是否满足写回 global.ini 的条件
    """
    # 时间条件
    now = time.localtime()
    if not (now.tm_hour == 14 and now.tm_min >= 50 or now.tm_hour > 14):
        return False

    # 必须真的缩小了
    if limit_time >= base_limit:
        return False

    # 当天必须没有被封
    if g_sina_blocked['count'] > 0:
        return False

    # 防止极端缩减
    if limit_time < int(base_limit * 0.3):
        return False

    return True


def _can_update_limit_time(
    base_limit,
    limit_time,
    min_sample_sec=10800,    # 至少 15 分钟安全样本
):
    """
    判断是否允许将 limit_time 写回 global.ini
    条件：
    1. 每天只允许写一次
    2. 当天必须无封禁
    3. 必须有足够安全运行样本
    4. 只允许 14:50 ~ 15:00 窗口
    5. limit_time 必须真实缩小
    """

    now = time.localtime()

    # ========= 时间窗口限制 =========
    # 14:50 <= time < 15:00
    if not (
        (now.tm_hour == 14 and now.tm_min >= 50) or
        (now.tm_hour == 15 and now.tm_min == 0)
    ):
        return False

    # 15:00 之后禁止
    if now.tm_hour >= 15 and now.tm_min > 0:
        return False

    # ========= 必须真实缩小 =========
    if limit_time >= base_limit:
        return False

    # ========= 当天不能被封 =========
    if g_sina_blocked.get('count', 0) > 0:
        return False

    # ========= 最小安全样本 =========
    # 使用首次成功获取时间作为样本起点
    first_ok_ts = getattr(cct, '_sina_first_ok_ts', None)
    if not first_ok_ts:
        return False

    if time.time() - first_ok_ts < min_sample_sec:
        return False

    # ========= 每天只写一次 =========
    today = time.strftime("%Y%m%d", now)

    # last_write_day = cct.CFG.get("general","sina_dd_limit_day",fallback="")
    last_write_day = cct.CFG.get_with_writeback(
        section="general",
        option="sina_dd_limit_day",
        fallback="0",       # 默认是 0，表示未写
        value_type="str"
        )

    if last_write_day == today:
        return False

    return True

def _format_and_slice_df(df_in, target_market):
    if df_in is None or len(df_in) == 0:
        return df_in
    if target_market == 'all':
        co_inx = [inx for inx in df_in.index if str(inx).startswith(cct.code_startswith)]
    elif target_market == 'sh':
        co_inx = [inx for inx in df_in.index if str(inx).startswith(('6'))]
    elif target_market == 'sz':
        co_inx = [inx for inx in df_in.index if str(inx).startswith(('00'))]
    elif target_market == 'cyb':
        co_inx = [inx for inx in df_in.index if str(inx).startswith(('30'))]
    elif target_market == 'kcb':
        co_inx = [inx for inx in df_in.index if str(inx).startswith(('688'))]
    elif target_market == 'bj':
        co_inx = [inx for inx in df_in.index if str(inx).startswith(('43','83','87','92'))]
    else:
        codel = cct.read_to_blocknew(target_market)
        co_inx = [inx for inx in codel if inx in df_in.index]
    dd = df_in.loc[co_inx].copy()
    if len(dd) > 0 and 'ticktime' in dd.columns:
        dd['ticktime'] = dd['ticktime'].astype(str)
        today_str = time.strftime('%Y-%m-%d')
        mask_short = dd['ticktime'].str.len() == 8
        if mask_short.any():
            dd.loc[mask_short, 'ticktime'] = today_str + ' ' + dd.loc[mask_short, 'ticktime']
        dd['ticktime'] = pd.to_datetime(dd['ticktime'], errors='coerce')
        now = pd.Timestamp.now()
        future_mask = dd['ticktime'] > (now + pd.Timedelta(minutes=3))
        if future_mask.any():
            last_date = cct.get_last_trade_date()
            dd.loc[future_mask, 'ticktime'] = pd.to_datetime(
                last_date + ' ' + dd.loc[future_mask, 'ticktime'].dt.strftime('%H:%M:%S'),
                errors='coerce'
            )
    return dd


def _sina_cache_needs_close_refresh(df):
    """收盘后仅在缓存明显停留于盘中时允许补一次收盘快照。"""
    if df is None or len(df) == 0 or 'ticktime' not in df.columns:
        return False
    try:
        is_trade_day = cct.get_trade_date_status()
        now_int = cct.get_now_time_int()
        if not is_trade_day or now_int < 1502 or cct.get_work_time():
            return False
        str_ticks = df['ticktime'].astype(str).str.extract(r'(\d{2}:\d{2}:\d{2})')[0].dropna()
        return not str_ticks.empty and (str_ticks >= '15:00:00').mean() < 0.1
    except Exception as exc:
        log.debug(f"[SINA-CLOSE-CACHE-CHECK] {exc}")
        return False

def _update_sina_limit_time(limit_time):
    """
    写入 global.ini，并同步更新 cct.sina_dd_limit_time（内存态）
    """
    try:
        limit_time = int(limit_time)
        cct.CFG.set_and_save(
            section="general",
            key="sina_dd_limit_time",
            value=limit_time
        )

        # 🔑 同步模块级缓存值（关键）
        cct.sina_dd_limit_time = limit_time
        today = time.strftime("%Y%m%d")
        cct.CFG.set_and_save(
            section="general",
            key="sina_dd_limit_day",
            value=today
        )
        log.warning(
            f"[SINA-LIMIT-UPDATE] sina_dd_limit_time={limit_time}"
        )
        return True

    except Exception as e:
        log.error(f"[SINA-LIMIT-UPDATE-FAIL] {e}")
        return False

# =========================
# 主入口（完整优化版）
# =========================
def _refresh_sina_Market_json(market='all', showtime=True, num='100', retry_count=3, pause=0.001, batch_size=8, pause_range=(0.2, 0.6), _cached_h5=_SINA_CACHE_UNSET, _fetch_params=None):
    start = time.time()
    h5_fname = 'get_sina_all_ratio'
    h5_table = f'all_{num}'
    base_limit = cct.sina_dd_limit_time

    if _fetch_params is None:
        _fetch_params = _get_dynamic_fetch_params(batch_size, pause_range, base_limit)
    batch_size, pause_range, force_cache, limit_time = _fetch_params

    log.debug(f'batch_size:{batch_size} pause_range:{pause_range} force_cache:{force_cache} limit_time:{limit_time} base_limit:{base_limit}')
    # --------- HDF 缓存（永不误判为 None，保持磁盘完备快照） ---------
    h5 = h5a.load_hdf_db(h5_fname, table=h5_table, timelimit=False) if _cached_h5 is _SINA_CACHE_UNSET else _cached_h5
    has_cached_data = (h5 is not None and len(h5) > 0 and 'timel' in h5.columns)

    if has_cached_data:
        # [DYNAMIC INTEGRITY CHECK] 相比系统已知股票库(stock_codes.conf)，动态检测 HDF 是否缺失过多股票
        try:
            from JSONData import sina_data as sd
            conf_codes_len = len(sd.get_global_stock_code().get_stock_codes(False))
        except Exception:
            conf_codes_len = 0

        now_ts = time.time()
        is_cooling = g_sina_blocked.get('cooling', False) and now_ts < g_sina_blocked.get('blocked_until', 0)
        has_recent_fail = now_ts < g_sina_blocked.get('blocked_until', 0)

        o_time = h5[h5.timel != 0].timel if 'timel' in h5.columns else []
        l_time = (now_ts - o_time.iloc[0]) if len(o_time) > 0 else 999999
        is_fresh = (l_time < limit_time)

        # 退避期内复用完整缓存；到期后允许重试，避免额外锁住 10 分钟。
        if now_ts < g_sina_blocked.get('blocked_until', 0) and len(h5) >= 1000:
            remaining_min = max(0.0, (g_sina_blocked.get('blocked_until', 0) - now_ts) / 60.0)
            log.debug(f"[HDF-FAST-HIT] 系统处于API冷却或网络异常期 (剩余 {remaining_min:.1f}min), 直接复用磁盘 HDF 缓存 ({len(h5)} 只股票), 绝不卡死主流程！")
            dd = _format_and_slice_df(h5, market)
            if len(dd) > 100:
                return dd

        # 🚀 极速拦截 2: 非交易日（周末/节假日），开市无新行情，磁盘 HDF 缓存直接作为安全基准，0 毫秒穿透！
        now_int = cct.get_now_time_int() if (cct and hasattr(cct, 'get_now_time_int')) else 1530
        is_trade_day = cct.get_trade_date_status() if (cct and hasattr(cct, 'get_trade_date_status')) else False
        if not is_trade_day and len(h5) >= 1000:
            log.debug(f"[HDF-WEEKEND-HIT] 非交易日/周末，直接使用磁盘 HDF 缓存 ({len(h5)} 只股票)，0毫秒穿透！")
            dd = _format_and_slice_df(h5, market)
            if len(dd) > 100:
                return dd

        # 🛡️ [DATA-INTEGRITY] 交易日盘后完整性校验：
        # 仅在交易日收盘且出清完成 (is_trade_day and now_int >= 1502)，才检查磁盘缓存是否为收盘结算数据
        is_stale_intraday_cache = (
            not is_cooling and not has_recent_fail and _sina_cache_needs_close_refresh(h5)
        )
        if is_stale_intraday_cache:
            log.info("[HDF-STALE-INTRADAY] 收盘后缓存仍为盘中快照，后台补齐收盘行情。")

        # 🚀 极速拦截 3: 非交易时间或缓存依然新鲜，直接使用缓存
        if not cct.get_work_time() and len(h5) >= max(1000, conf_codes_len - 50) and not is_stale_intraday_cache:
            force_cache = True

        if (force_cache or is_fresh) and not is_stale_intraday_cache and len(h5) >= 1000:
            log.debug(f"[HDF-FAST-HIT] 命中安全可用缓存 rows={len(h5)} l_time={l_time:.1f}s force={force_cache} fresh={is_fresh}")
            dd = _format_and_slice_df(h5, market)
            if len(dd) > 100:
                return dd

    # 备选：如果需要获取指数，由于 'all' 默认只含个股，建议调用此专用方法
    def get_major_indices(self, **kwargs) -> pd.DataFrame:
        """获取主要指数 (上证, 深证, 创业板, 科创板)"""
        import JSONData.sina_data as sina_data
        return sina_data.Sina(readonly=True).get_major_indices()

    # --------- URL 构建 ---------
    log.info(f"[SINA-COUNT-START] market={market} num={num}")
    url_list = []
    # SINA_Market_KEY = {'sh': 'sh_a', 'sz': 'sz_a', 'cyb': 'cyb','kcb':'kcb','bj':'hs_bjs'}
    if market == 'all':
        for m in ('sh_a', 'sz_a' , 'hs_bjs'):
            url_list.extend(_get_sina_Market_url(m, num))
    else:
        url_list = _get_sina_Market_url(ct.SINA_Market_KEY.get(market, market), num)

    if not url_list:
        log.error("no url list")
        return []

    log.debug(
        f"[SINA-FETCH] urls={len(url_list)} batch={batch_size} "
        f"pause={pause_range} block={g_sina_blocked['count']}"
    )
    log.info(f"[SINA-REFRESH-START] market={market} pages={len(url_list)} batch={batch_size}")
    df_list = []
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("event loop is closed")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    total_batches = (len(url_list) + batch_size - 1) // batch_size
    # Count discovery must not consume the quote budget. With connection reuse,
    # the normal full-market refresh should fit within 30 seconds.
    max_wall_time = 30.0
    fetch_start_time = time.monotonic()
    fetch_success = True

    failure_reason = 'incomplete response'
    failure_url = ''

    for i in range(0, len(url_list), batch_size):
        elapsed = time.monotonic() - fetch_start_time
        if elapsed >= max_wall_time:
            failure_reason = f"refresh deadline exceeded ({max_wall_time:.0f}s)"
            log.warning(f"[SINA-TIMEOUT-ABORT] 在线刷新达到 {max_wall_time:.0f}s 总时限，使用 HDF 缓存降级。")
            fetch_success = False
            break

        batch_num = i // batch_size + 1
        log.debug(f"[SINA-进度] 批次 {batch_num}/{total_batches} 开始 (已获取 {len(df_list)} 个结果)")
        tasks = [_fetch_with_delay(u, pause_range, stagger_sec=idx * 0.08) for idx, u in enumerate(url_list[i:i + batch_size])]
        try:
            # 每个请求自身有 3.5s 网络超时；不再 wait_for 取消线程池任务，
            # 避免协程已超时、底层 socket 仍运行而新一轮又启动。
            rs = loop.run_until_complete(asyncio.gather(*tasks))
            failed_indices = [idx for idx, result in enumerate(rs) if result is None or result.empty]
            # [FIX] 原来仅在 retry_count > 1 时才补抓失败页，导致首轮刷新出现
            # 45/58 这类缺页时直接判定失败并回退缓存（生产日志中 SINA-FATAL 25 次）。
            # 失败页就地补抓一次成本极低，可显著提升首轮完整率。
            if failed_indices:
                log.warning(f"[SINA-PAGE-RETRY] batch={batch_num}/{total_batches} retry_pages={len(failed_indices)}")
                retry_tasks = [_fetch_with_delay(url_list[i + idx], pause_range, stagger_sec=pos * 0.08)
                               for pos, idx in enumerate(failed_indices)]
                retried = loop.run_until_complete(asyncio.gather(*retry_tasks))
                for idx, result in zip(failed_indices, retried):
                    rs[idx] = result
            failed_urls = []
            for r_idx, r in enumerate(rs):
                if r is None or r.empty:
                    failed_urls.append(url_list[i + r_idx])
            if failed_urls:
                failure_reason = f"batch {batch_num} failed ({len(failed_urls)}/{len(rs)} pages)"
                failure_url = failed_urls[0]
                has_valid_h5 = (h5 is not None and len(h5) >= 1000)
                if has_valid_h5 and len(failed_urls) >= len(rs):
                    # 有完备缓存且全批次失败时，快速回退缓存
                    log.warning(f"[SINA-FAST-FAIL] 第 {batch_num}/{total_batches} 批全部 {len(failed_urls)} 页失败，停止刷新并使用缓存。")
                    fetch_success = False
                    break
                else:
                    log.warning(f"[SINA-BATCH-WARN] 第 {batch_num}/{total_batches} 批有 {len(failed_urls)} 页失败，继续抓取其余批次以最大化收集数据。")
        except Exception as e:
            failure_reason = f"batch error: {e}"
            failure_url = url_list[i] if i < len(url_list) else ''
            has_valid_h5 = (h5 is not None and len(h5) >= 1000)
            if has_valid_h5:
                fetch_success = False
                break
            else:
                log.warning(f"[SINA-BATCH-EXC] 批次异常 ({e})，冷启动继续后续批次。")

        for r in rs:
            if r is not None and not r.empty:
                df_list.append(r)

    # 判定拉取完整性：如果失败或结果集不全
    has_valid_h5 = (h5 is not None and len(h5) >= 1000)
    # 冷启动容错基线：若本地无健康缓存，只要抓到 >=70% 页面，允许作为冷启动初始基线落盘
    is_cold_start_usable = (not has_valid_h5 and len(df_list) >= max(3, int(len(url_list) * 0.70)))

    if (not fetch_success and not is_cold_start_usable) or (len(df_list) < len(url_list) and not is_cold_start_usable):
        retry_count, backoff_sec = _record_sina_refresh_failure(failure_reason, failure_url)
        log.error(
            f"[SINA-FATAL] 刷新不完整，expected_pages={len(url_list)} "
            f"received_pages={len(df_list)} retry={retry_count}; "
            f"{failure_reason}; url={failure_url or 'n/a'}. HDF 写入已取消，{backoff_sec}s 后再试。"
        )

        if h5 is not None and len(h5) > 0:
            log.warning(f"[HDF-FALLBACK] 网络刷新失败，复用已读取的 HDF 快照 ({len(h5)} 行)。")
            return _format_and_slice_df(h5, market)
        else:
            log.error("[HDF-FALLBACK] 无法读取到已有磁盘 HDF5 缓存！")
            return []
    else:
        # 抓取成功或冷启动满足基线，自动重置重试计数与冷却标志
        g_sina_blocked['retry_count'] = 0
        g_sina_blocked['count'] = 0
        g_sina_blocked['last_failed_ts'] = 0
        g_sina_blocked['blocked_until'] = 0
        g_sina_blocked['cooling'] = False
        if len(df_list) < len(url_list):
            log.warning(f"[SINA-COLD-PARTIAL-ACCEPT] 冷启动接受部分页面 pages={len(df_list)}/{len(url_list)} 作为基线写入 HDF5")
        else:
            log.info(f"[SINA-REFRESH-COMPLETE] pages={len(df_list)}/{len(url_list)} elapsed={time.monotonic() - fetch_start_time:.1f}s")
        df = pd.concat(df_list, ignore_index=True)
        if 'ratio' in df.columns:
            df['ratio'] = df['ratio'].astype(float).round(2)
        if 'percent' in df.columns:
            df['percent'] = df['percent'].astype(float).round(2)
        if 'amount' in df.columns:
            df['amount'] = pd.to_numeric(df['amount'], errors='coerce').fillna(0.0)
        df = df.drop_duplicates('code').set_index('code')
        df['timel'] = int(time.time())  # 🚀 [FIX] 刷新更新 timel 时间戳为当前最新时刻，确保写入 HDF 后后续读取时 l_time < limit_time 精准命中 cache

        if df is not None and len(df) > 0:
            if market=='all':
                # [DYNAMIC PROTECTION] 动态检查已有的 HDF5 缓存规模，防止网络中断/部分批次请求失败的残缺 df 物理覆盖掉硬盘好的全量缓存
                existing_h5 = h5
                old_len = len(existing_h5) if existing_h5 is not None else 0
                if old_len > 1000 and len(df) < old_len * 0.95:
                    retry_count, backoff_sec = _record_sina_refresh_failure(
                        f"full market row count shrank ({len(df)}/{old_len})"
                    )
                    log.warning(
                        f"[HDF-WRITE-REJECT] 在线结果 {len(df)} 行，低于历史缓存 {old_len} 行；"
                        f"拒绝覆盖并退避 {backoff_sec}s。"
                    )
                    df = existing_h5
                else:
                    with _SINA_HDF_LOCK:
                        h5 = h5a.write_hdf_db(h5_fname, df, table=h5_table, append=False, rewrite=True)
                        if h5_table != 'all':
                            try:
                                h5a.write_hdf_db(h5_fname, df, table='all', append=False, rewrite=True)
                            except Exception:
                                pass
            else:
                with _SINA_HDF_LOCK:
                    h5 = h5a.write_hdf_db(h5_fname, df, table=h5_table, append=True)
                    if h5_table != 'all':
                        try:
                            h5a.write_hdf_db(h5_fname, df, table='all', append=True)
                        except Exception:
                            pass

    if df is not None and len(df) > 0:
        if market == 'all':
            co_inx = [inx for inx in df.index if str(inx).startswith(('6','30','00','688','43','83','87','92'))]
            df = df.loc[co_inx]            
        elif market == 'sh':
            co_inx = [inx for inx in df.index if str(inx).startswith(('6'))]
            df = df.loc[co_inx]            
        elif market == 'sz':
            co_inx = [inx for inx in df.index if str(inx).startswith(('00'))]
            df = df.loc[co_inx]            
        elif market == 'cyb':
            co_inx = [inx for inx in df.index if str(inx).startswith(('30'))]
            df = df.loc[co_inx]            
        elif market == 'kcb':
            co_inx = [inx for inx in df.index if str(inx).startswith(('688'))]
            df = df.loc[co_inx]  
        elif market == 'bj':  
            co_inx = [inx for inx in df.index if str(inx).startswith(('43','83','87','92'))]
            df = df.loc[co_inx]
        else:
            log.error('market is not Find:%s'%(market))
            codel = cct.read_to_blocknew(market)
            co_inx = [inx for inx in codel if inx in df.index]
            df = df.loc[co_inx]
        log.info(f"return sina_ratio market:{market} count:{len(df)}")
    else:
        if showtime:
            print(("no data Market-df:%s" % (format((time.time() - start), '.2f'))))
        log.error("no data Market-df:%s"%(url_list[0]))
        return []

    if showtime:
        print(f"Market-df:{time.time() - start:.1f}s {len(df)}", end=' ')

    # =========================
    # 14:50 后自动收敛 limit_time
    # =========================
    if not hasattr(cct, "_sina_first_ok_ts"):
        cct._sina_first_ok_ts = time.time()
    if _can_update_limit_time(base_limit, limit_time):
        log.warning(
            f"[SINA-LIMIT-CANDIDATE] base={base_limit} new={limit_time}"
        )
        _update_sina_limit_time(limit_time)
        
    df['ticktime'] = df['ticktime'].astype(str)
    # 补齐日期前缀，增加未来检测纠偏
    today_str = time.strftime('%Y-%m-%d')
    mask_short = df['ticktime'].str.len() == 8
    if mask_short.any():
        df.loc[mask_short, 'ticktime'] = today_str + ' ' + df.loc[mask_short, 'ticktime']
    
    # 统一转为 datetime 对象
    df['ticktime'] = pd.to_datetime(df['ticktime'], errors='coerce')

    # 检测未来 Tick 并纠偏至上一个交易日 (主要针对非开盘时段获取到了昨日数据)
    now = pd.Timestamp.now()
    future_mask = df['ticktime'] > (now + pd.Timedelta(minutes=3))
    if future_mask.any():
        last_date = cct.get_last_trade_date()
        log.warning(f"[TICK-纠偏] 检测到未来时间(SINA), 纠偏至 {last_date}: {df.loc[future_mask, 'ticktime'].iloc[0]}")
        # 重新按上个交易日解析
        df.loc[future_mask, 'ticktime'] = pd.to_datetime(
            last_date + ' ' + df.loc[future_mask, 'ticktime'].dt.strftime('%H:%M:%S'), 
            errors='coerce'
        )

    return df


def _run_sina_refresh_in_background(args, cached_h5, fetch_params):
    loop = None
    try:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        _refresh_sina_Market_json(
            *args, _cached_h5=cached_h5, _fetch_params=fetch_params
        )
    except Exception:
        _record_sina_refresh_failure("unexpected background refresh error")
        log.exception("[SINA-REFRESH-WORKER] 后台刷新异常，保留当前 HDF 缓存。")
    finally:
        if loop is not None:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
                shutdown_executor = getattr(loop, 'shutdown_default_executor', None)
                if shutdown_executor is not None:
                    loop.run_until_complete(shutdown_executor())
            except Exception as exc:
                log.debug(f"[SINA-REFRESH-WORKER] executor cleanup: {exc}")
            try:
                loop.close()
            except Exception as exc:
                log.debug(f"[SINA-REFRESH-WORKER] loop close: {exc}")
            try:
                asyncio.set_event_loop(None)
            except Exception as exc:
                log.debug(f"[SINA-REFRESH-WORKER] clear event loop: {exc}")
        _SINA_REFRESH_LOCK.release()


def get_sina_Market_json(market='all', showtime=True, num='100', retry_count=3, pause=0.001, batch_size=8, pause_range=(0.2, 0.6)):
    """优先返回 HDF 快照；过期缓存由进程内单个后台任务刷新。"""
    h5_fname = 'get_sina_all_ratio'
    h5_table = f'all_{num}'
    base_limit = cct.sina_dd_limit_time
    now_ts = time.time()
    if g_sina_blocked.get('cooling', False) and now_ts >= g_sina_blocked.get('blocked_until', 0):
        g_sina_blocked['cooling'] = False
        g_sina_blocked['blocked_until'] = 0
    fetch_params = _get_dynamic_fetch_params(batch_size, pause_range, base_limit)
    try:
        with _SINA_HDF_LOCK:
            h5 = h5a.load_hdf_db(h5_fname, table=h5_table, timelimit=False)
    except Exception as exc:
        log.warning(f"[HDF-LOAD-FAIL] 无法读取新浪行情缓存: {exc}")
        h5 = None

    has_h5 = h5 is not None and len(h5) > 0
    try:
        cached_df = _format_and_slice_df(h5, market) if has_h5 else None
    except Exception:
        log.exception("[HDF-CACHE-FORMAT] 缓存格式异常，继续尝试在线刷新。")
        cached_df = None
    has_cache_result = cached_df is not None and len(cached_df) > 0
    cached_result = cached_df if has_cache_result else []
    batch_size, pause_range, force_cache, limit_time = fetch_params
    now_ts = time.time()
    try:
        is_trade_day = bool(cct.get_trade_date_status())
    except Exception as exc:
        log.warning(f"[SINA-TRADE-DAY] 无法确认交易日状态，按非交易日保护: {exc}")
        is_trade_day = False
    if not is_trade_day and has_cache_result and len(h5) >= 1000:
        # 休市复用完整快照；无缓存或残缺缓存仍允许后台补建。
        return cached_result
    if not is_trade_day:
        log.warning("[SINA-HOLIDAY-COLD-START] 非交易日但缺少完整缓存，继续获取最近交易日行情以补建 HDF")

    has_recent_fail = now_ts < g_sina_blocked.get('blocked_until', 0)
    is_cooling = g_sina_blocked.get('cooling', False) and now_ts < g_sina_blocked.get('blocked_until', 0)
    stale_close = has_h5 and not (has_recent_fail or is_cooling) and _sina_cache_needs_close_refresh(h5)

    if now_ts < g_sina_blocked.get('blocked_until', 0) and not stale_close:
        return cached_result

    if has_h5:
        cache_age = float('inf')
        if 'timel' in h5.columns:
            times = pd.to_numeric(h5['timel'], errors='coerce').dropna()
            times = times[times > 0]
            if not times.empty:
                cache_age = max(0.0, now_ts - float(times.iloc[0]))
        if has_cache_result and not stale_close and (
            force_cache or is_cooling or
            (cache_age < limit_time) or not cct.get_work_time()
        ):
            return cached_result

    # 有充足可用基线时允许后台异步刷新以避免调用方卡顿；冷启动（无缓存或残缺）强制同步首刷以建立基线
    if has_h5 and len(h5) >= 1000 and has_cache_result:
        if not _SINA_REFRESH_LOCK.acquire(blocking=False):
            return cached_result
        args = (market, False, num, retry_count, pause, batch_size, pause_range)
        try:
            worker = threading.Thread(
                target=_run_sina_refresh_in_background,
                args=(args, h5, fetch_params),
                name='SinaMarketRefresh',
                daemon=True,
            )
            worker.start()
            return cached_result
        except Exception:
            _SINA_REFRESH_LOCK.release()
            log.exception("[SINA-REFRESH-WORKER] 无法启动后台刷新，返回已有缓存。")
            return cached_result

    # 冷启动或缓存不完整时仅保留一个同步首刷，确保首次调用仍能拿到新数据。
    if not _SINA_REFRESH_LOCK.acquire(blocking=False):
        return cached_result
    try:
        try:
            return _refresh_sina_Market_json(
                market, showtime, num, retry_count, pause, batch_size, pause_range,
                _cached_h5=h5, _fetch_params=fetch_params,
            )
        except Exception:
            _record_sina_refresh_failure("unexpected synchronous refresh error")
            log.exception("[SINA-REFRESH] 同步首刷失败，返回已有缓存。")
            return cached_result
    finally:
        _SINA_REFRESH_LOCK.release()



if __name__ == '__main__':
    import sys
    # log.setLevel(LoggerFactory.DEBUG)
    # print ct.json_countType,ct.json_countVol
    # df = get_sina_all_json_dd(ct.json_countType, ct.json_countVol)
    # df = get_sina_all_json_dd('0', '1')
    # print df.couts.sum()

    # print df
    # urltemp ='http://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData?page=1&num=100&sort=changepercent&asc=0&node=sh_a&symbol='

    # _parsing_Market_price_json(urltemp)
    # import ipdb;ipdb.set_trace()

    # df = get_sina_all_json_dd(1,0,num=10000)
    # print(len(df))


    print("getconfigBigCount:",getconfigBigCount(count=None, write=False))
    log.setLevel(LoggerFactory.INFO)
    df = get_market_price_sina_dd_realTime(dp='', vol='1', type='0')
    print(df.loc['301717'])
    print(df.loc['688797'])
    import ipdb;ipdb.set_trace()

    # df = get_sina_Market_json(market='all', showtime=True, num='100', retry_count=3, pause=0.001)
    df = get_sina_Market_json()
    print(df)
    print(df.loc['920274'])
    import ipdb;ipdb.set_trace()

    print(f'300502 ratio:{df.loc["300502"].ratio}')
    for mk in ['sh','sz','cyb']:
        df=get_sina_Market_json(mk,num=100)
        # print df.loc['600581']
        print("mk:\t",len(df))
    import tushare as ts
    s_t=time.time()
    # df = ts.get_today_all()
    # print "len:%s,time:%0.2f"%(len(df),time.time()-s_t)
    # print df[:1]
    # _get_sina_json_dd_url()
    print("Big_Count:",sina_json_Big_Count())

    # print getconfigBigCount(write=True)
    # sys.exit(0)
    # post_login()
    # get_wencai_Market_url(filter='热门股')
    # df = get_sina_Market_json('all')
    # print df[df.code == '600581']
    # print(df[:1],df.shape)
    # sys.exit()
    top_now = get_market_price_sina_dd_realTime(df, '2', type)
    print(top_now[:1])
    # sys.exit(0)
    # dd = get_sina_all_json_dd('0', '4')
    dd = get_sina_all_json_dd('2')
    print("")
    print(dd[:2])
    df = get_sina_dd_count_price_realTime(dd)
    # df = get_sina_all_json_dd('0', '1')
    print(len(df))
    print(df[:2])
    # df=get_market_price_sina_dd_realTime(df,'0','1')
    # df=get_sina_dd_count_price_realTime()
    # df=df.drop_duplicates('code')
    # df=df.set_index('code')
    # _write_to_csv(df,'readdata3')
    # print ""
    # print format_for_print(df[:10])
    # print df[df.index=='601919']
    # print len(df)
    # print "\033[1;37;4%dm%s\033[0m" % (1 > 0 and 1 or 2, get_sina_tick_jscct.code('002399'))
    # print get_sina_tick_js_LastPrice('002399')
    # print "ra:",sl.get_work_time_ratio()
    # dd = get_sina_tick_js_LastPrice(['002399','002399','601919','601198'])
    # print(type(dd))


    sys.exit(0)
    # up= df[df['trade']>df['settlement']]
    # print up[:2]
    # df=get_sina_all_json_dd(type='3')
    # print df[:10]
    # df=get_sina_Market_url()
    # for x in df:print ":",x
    df = pd.DataFrame()
    # dz=get_sina_Market_json('sz_a')
    # ds=get_sina_Market_json('sh_a')
    dc = get_sina_Market_json('all')
    # df=df.concat(dz,ignore_index=True)
    # df=df.append(ds,ignore_index=True)
    df = pd.concat([df,dc], ignore_index=True)
    # df=df[df['changepercent']<5]
    # df = df[df['changepercent'] > 0.2]

    # dd=df[(df['open'] <= df['low']) ]
    # dd=df[(df['open'] <= df['low']) ]
    print(df[:2], len(df.index))
    # da[da['changepercent']<9.9].
    # dd=df[(df['open'] <= df['low']) ]
    # dd=df[(df['open'] <= df['low']) ]
    # dd[dd['trade'] >= dd['high']*0.99]
    # sys.exit(0)
