# -*- coding: utf-8 -*-
"""
NextDayWatch与TDX连接池假死自愈、真行情节点保障与工厂模式测试
"""
import pytest
import time
from unittest.mock import MagicMock, patch
from ats.tdx_realtime_fetcher import (
    TDXRealtimeFetcher,
    TDXConnectionPoolFactory,
    FALLBACK_TDX_HOSTS,
    get_all_tdx_hosts,
)


def test_fallback_tdx_hosts_validity():
    """测试 1: 兜底黄金主站池仅保留实测可用真主站，坚决剔除假活无盘口节点"""
    assert len(FALLBACK_TDX_HOSTS) >= 5
    # 验证北京联通优质主站置顶且端口正确
    assert FALLBACK_TDX_HOSTS[0][0] == "北京联通主站"
    assert FALLBACK_TDX_HOSTS[0][1] == "1.202.143.37"
    assert FALLBACK_TDX_HOSTS[0][2] == 7709

    # 验证假活节点（江苏主站与西安集群）坚决不在兜底池中
    for name, ip, port in FALLBACK_TDX_HOSTS:
        assert ip != "223.112.100.140", f"Found fake-alive host in fallback: {name} ({ip})"
        assert not ip.startswith("117.34.114."), f"Found dormant xi'an host: {name} ({ip})"


def test_probe_host_alive_trading_vs_off_hours():
    """测试 2: 盘中严禁将无盘口假活节点判定为存活，双核心标的盘口验证"""
    fetcher = TDXRealtimeFetcher.get_instance()
    mock_api = MagicMock()
    # 模拟返回空盘口，但证券总数返回 24612 (典型假死节点行为)
    mock_api.get_security_quotes.return_value = []
    mock_api.get_security_count.return_value = 24612

    # 1. 盘中交易时段：必须严格判定为假死 (False)
    with patch("ats.tdx_realtime_fetcher.is_tdx_trading_allowed", return_value=(True, "交易中", {})):
        assert fetcher._probe_host_alive(mock_api) is False

    # 2. 非交易时段/夜间清算：允许降级兼容 (True)
    with patch("ats.tdx_realtime_fetcher.is_tdx_trading_allowed", return_value=(False, "休市中", {})):
        assert fetcher._probe_host_alive(mock_api) is True

    # 3. 盘中返回有效盘口价格：判定正常 (True)
    mock_api.get_security_quotes.return_value = [{"code": "000001", "price": 10.5, "last_close": 10.3}]
    with patch("ats.tdx_realtime_fetcher.is_tdx_trading_allowed", return_value=(True, "交易中", {})):
        assert fetcher._probe_host_alive(mock_api) is True


def test_ping_single_host_rejects_fake_alive_in_trading():
    """测试 3: 盘中测速坚决拒绝无盘口节点"""
    fetcher = TDXRealtimeFetcher.get_instance()
    with patch("ats.tdx_realtime_fetcher.TdxHq_API") as MockAPI:
        api_inst = MagicMock()
        api_inst.connect.return_value = True
        api_inst.get_security_quotes.return_value = []
        api_inst.get_security_count.return_value = 24612
        MockAPI.return_value = api_inst

        # 盘中测速应该直接返回 None，杜绝将假死节点纳入活跃池
        with patch("ats.tdx_realtime_fetcher.is_tdx_trading_allowed", return_value=(True, "交易中", {})):
            res = fetcher._ping_single_host(("假死主站", "1.2.3.4", 7709))
            assert res is None


def test_dead_host_does_not_binary_partition_kill_codes():
    """测试 4: 主站假死时直接终止，严禁启动二分拆包误杀全部 185 正常股票"""
    fetcher = TDXRealtimeFetcher.get_instance()
    fetcher._is_connected = True
    fetcher.api = MagicMock()
    fetcher.api.get_security_quotes.return_value = []
    fetcher._unlisted_or_dormant_codes.clear()

    # 模拟探针判定假死且 failover 未果
    with patch("ats.tdx_realtime_fetcher.is_tdx_trading_allowed", return_value=(True, "交易中", {})):
        with patch.object(fetcher, "_probe_host_alive", return_value=False):
            with patch.object(fetcher, "auto_failover", return_value=False):
                fetcher._consecutive_empty_batches = 2
                res = fetcher.get_security_quotes_safe(["000001", "600519", "002307"])
                assert res == []
                # 关键断言：绝对没有启动二分隔离把这 3 只正常代码加入 dormant 黑名单！
                assert "000001" not in fetcher._unlisted_or_dormant_codes
                assert "600519" not in fetcher._unlisted_or_dormant_codes
                assert "002307" not in fetcher._unlisted_or_dormant_codes


def test_mark_host_dead_cooldown():
    """测试 5: 假死节点被记录进黑名单并在冷静期内自动过滤"""
    fetcher = TDXRealtimeFetcher.get_instance()
    bad_ip, bad_port = "1.2.3.4", 7709
    fetcher.mark_host_dead(bad_ip, bad_port, duration=300.0)

    # 验证在冷静期内 get_all_tdx_hosts(exclude_cooldown=True) 自动过滤该节点
    hosts = get_all_tdx_hosts(exclude_cooldown=True)
    assert not any(h[1] == bad_ip and h[2] == bad_port for h in hosts)

    # 恢复该节点
    fetcher._dead_hosts_cooldown.pop((bad_ip, bad_port), None)


def test_deep_scan_auto_recovery_when_fallback_fails():
    """测试 6: 当黄金主力主站全部异常时，系统自动激活全网扩围深搜并成功捕获有效主站"""
    fetcher = TDXRealtimeFetcher.get_instance()
    fetcher.active_hosts_pool.clear()

    # 模拟 _ping_single_host: 对黄金主站返回 None (假死/异常)，对扩围池中的新节点返回有效结果
    def mock_ping(h):
        name, ip, port = h
        if ip == "1.202.143.37":
            return None  # 模拟首选主站挂了
        if ip == "123.45.67.89":
            return (66.0, "备用新主站", ip, port)  # 模拟深搜池命中
        return None

    with patch.object(fetcher, "_ping_single_host", side_effect=mock_ping):
        with patch("ats.tdx_realtime_fetcher.get_all_tdx_hosts") as mock_get_all:
            def dynamic_get_all(include_full=False, exclude_cooldown=True):
                if not include_full:
                    return [("北京联通主站", "1.202.143.37", 7709)]
                else:
                    return [
                        ("北京联通主站", "1.202.143.37", 7709),
                        ("备用新主站", "123.45.67.89", 7709),
                    ]
            mock_get_all.side_effect = dynamic_get_all

            # 执行重选 (force=True)
            fetcher._init_best_server(force=True)

            # 关键断言：系统成功通过全网深搜自愈捕获了新主站 123.45.67.89！
            assert fetcher.current_host == ("备用新主站", "123.45.67.89", 7709)
            assert len(fetcher.active_hosts_pool) >= 1
            assert fetcher.active_hosts_pool[0][2] == "123.45.67.89"


def test_connection_pool_factory_singleton():
    """测试 7: 工厂模式确保全局单例，全 ATS 统一共用，严禁重复构造"""
    fetcher_from_factory = TDXConnectionPoolFactory.get_fetcher()
    fetcher_from_class = TDXRealtimeFetcher.get_instance()
    fetcher_again = TDXConnectionPoolFactory.get_fetcher()

    assert fetcher_from_factory is fetcher_from_class
    assert fetcher_again is fetcher_from_class
    assert id(fetcher_from_factory) == id(fetcher_from_class)


def test_diagnose_health():
    """测试 8: 自我诊断接口结构完备与实时探针"""
    fetcher = TDXRealtimeFetcher.get_instance()
    diag = fetcher.diagnose_health()

    assert isinstance(diag, dict)
    assert "is_connected" in diag
    assert "current_host" in diag
    assert "host_display" in diag
    assert "latency_ms" in diag
    assert "probe_health" in diag
    assert "probe_cost_ms" in diag
    assert "cooldown_hosts_count" in diag
    assert "active_pool_size" in diag
    assert "timestamp" in diag

    # 通过工厂接口诊断
    diag_factory = TDXConnectionPoolFactory.diagnose()
    assert diag_factory["host_display"] == diag["host_display"]


def test_deadlock_self_heal_when_all_cooldown():
    """测试 9: 死锁自愈机制——当所有节点误入冷静期时，自动解除熔断并恢复真黄金兜底"""
    fetcher = TDXRealtimeFetcher.get_instance()
    # 模拟把所有 fallback 主站全部加入冷静期
    now_t = time.time()
    for _, ip, port in FALLBACK_TDX_HOSTS:
        fetcher._dead_hosts_cooldown[(ip, port)] = now_t + 900.0

    # 此时调用 _init_best_server 触发兜底
    with patch.object(fetcher, "_ping_single_host", return_value=None):
        fetcher._init_best_server(force=True)

    # 验证死锁自愈成功清空冷却期，并且 current_host 绝不为 None
    assert fetcher.current_host is not None
    assert fetcher.current_host[1] == FALLBACK_TDX_HOSTS[0][1]
    assert len(fetcher._dead_hosts_cooldown) == 0
