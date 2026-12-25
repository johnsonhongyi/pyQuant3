# -*- coding: utf-8 -*-
"""
ats/execution_follow/strategy_base.py
-------------------------------------
可插拔跟单策略抽象基类与版本化策略注册中心（支持盘中参数热加载与按股绑定）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, List, Optional

from ats.execution_follow.contracts import (
    FollowPositionState,
    MultiDayVWAPFeatures,
    StrategySignal,
    norm_code6,
)

logger = logging.getLogger("ats.execution_follow.registry")


def _default_profiles_path() -> Path:
    try:
        from sys_utils import get_app_root, get_conf_path
        return Path(get_conf_path("follow_strategy_profiles.json", get_app_root()))
    except Exception:
        import tempfile
        return Path(tempfile.gettempdir()) / "follow_strategy_profiles.json"


class BaseFollowStrategy(ABC):
    """所有跟单策略插件的统一契约。"""

    strategy_id: str = "base"
    display_name: str = "基础策略"
    version: str = "1.0.0"
    description: str = ""

    def __init__(self, params: Optional[Dict[str, Any]] = None):
        self.params: Dict[str, Any] = dict(self.default_params())
        if params:
            self.update_params(params)

    @abstractmethod
    def default_params(self) -> Dict[str, Any]:
        """返回默认参数字典。"""

    @abstractmethod
    def param_metadata(self) -> List[Dict[str, Any]]:
        """
        返回 UI 自动生成热调表单的参数元数据列表：
        [{"key": str, "label": str, "type": "float"|"int"|"choice"|"bool",
          "min": ..., "max": ..., "step": ..., "choices": [...], "help": str}]
        """

    def update_params(self, updates: Dict[str, Any]) -> None:
        defaults = self.default_params()
        for k, v in updates.items():
            if k in defaults:
                self.params[k] = v

    @abstractmethod
    def evaluate_entry(
        self, feat: MultiDayVWAPFeatures, now_ts: float
    ) -> StrategySignal:
        """评估观察池标的的买入/拦截信号。"""

    @abstractmethod
    def evaluate_position(
        self, pos: FollowPositionState, feat: MultiDayVWAPFeatures, now_ts: float
    ) -> StrategySignal:
        """评估已持仓标的的持有/减仓/清仓信号（必须遵守 T+1）。"""


class StrategyRegistry:
    """线程安全的策略注册表与版本化配置热加载中心。"""

    SCHEMA_VERSION = 1
    _instance: Optional["StrategyRegistry"] = None
    _instance_lock = threading.RLock()

    def __init__(self, profiles_path: Optional[str | Path] = None):
        self._lock = threading.RLock()
        self._path = Path(profiles_path) if profiles_path else _default_profiles_path()
        self._strategies: Dict[str, BaseFollowStrategy] = {}
        self._bindings: Dict[str, str] = {}
        self._meta: Dict[str, Dict[str, Any]] = {}
        self._default_strategy_id: str = "vwap_multiday_structure"
        self._load_profiles()

    @classmethod
    def get_instance(cls) -> "StrategyRegistry":
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    reg = cls()
                    reg._register_builtins()
                    cls._instance = reg
        return cls._instance

    def _register_builtins(self) -> None:
        from ats.execution_follow.strategies.vwap_structure_strategy import (
            VWAPMultiDayStructureStrategy,
        )
        self.register(VWAPMultiDayStructureStrategy())

    def register(self, strategy: BaseFollowStrategy) -> None:
        with self._lock:
            sid = strategy.strategy_id
            saved = self._meta.get(sid, {})
            saved_params = saved.get("params")
            if isinstance(saved_params, dict):
                strategy.update_params(saved_params)
            self._strategies[sid] = strategy
            if sid not in self._meta:
                self._meta[sid] = {
                    "version": strategy.version,
                    "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "params": dict(strategy.params),
                    "baseline_metrics": {},
                    "changelog": [],
                }
            else:
                self._meta[sid].setdefault("version", strategy.version)
                self._meta[sid]["params"] = dict(strategy.params)

    def list_strategies(self) -> List[BaseFollowStrategy]:
        with self._lock:
            return list(self._strategies.values())

    def get(self, strategy_id: Optional[str] = None) -> BaseFollowStrategy:
        with self._lock:
            sid = strategy_id or self._default_strategy_id
            if sid in self._strategies:
                return self._strategies[sid]
            if self._strategies:
                return next(iter(self._strategies.values()))
            raise KeyError(f"No strategy registered (requested={sid})")

    def get_for_code(self, code: str) -> BaseFollowStrategy:
        c6 = norm_code6(code)
        with self._lock:
            sid = self._bindings.get(c6) or self._default_strategy_id
            return self.get(sid)

    def bind_code(self, code: str, strategy_id: str, persist: bool = True) -> None:
        c6 = norm_code6(code)
        with self._lock:
            if strategy_id not in self._strategies:
                raise KeyError(f"Unknown strategy_id: {strategy_id}")
            self._bindings[c6] = strategy_id
            if persist:
                self._save_profiles_locked()

    def update_strategy_params(
        self,
        strategy_id: str,
        new_params: Dict[str, Any],
        *,
        note: str = "",
        baseline_metrics: Optional[Dict[str, Any]] = None,
        persist: bool = True,
    ) -> BaseFollowStrategy:
        with self._lock:
            strat = self.get(strategy_id)
            old_params = dict(strat.params)
            strat.update_params(new_params)
            diffs = {
                k: [old_params.get(k), strat.params.get(k)]
                for k in strat.params
                if old_params.get(k) != strat.params.get(k)
            }
            meta = self._meta.setdefault(
                strategy_id,
                {
                    "version": strat.version,
                    "updated_at": "",
                    "params": {},
                    "baseline_metrics": {},
                    "changelog": [],
                },
            )
            now_s = time.strftime("%Y-%m-%d %H:%M:%S")
            meta["version"] = strat.version
            meta["updated_at"] = now_s
            meta["params"] = dict(strat.params)
            if baseline_metrics is not None:
                meta["baseline_metrics"] = dict(baseline_metrics)
            if diffs or note:
                log_list = meta.setdefault("changelog", [])
                log_list.append({
                    "ts": now_s,
                    "note": note or "参数热更新",
                    "diffs": diffs,
                })
                if len(log_list) > 50:
                    meta["changelog"] = log_list[-50:]
            if persist:
                self._save_profiles_locked()
            return strat

    def get_strategy_meta(self, strategy_id: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._meta.get(strategy_id, {}))

    def _load_profiles(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            bindings = raw.get("active_bindings")
            if isinstance(bindings, dict):
                self._bindings = {norm_code6(k): str(v) for k, v in bindings.items() if norm_code6(k)}
            strategies = raw.get("strategies")
            if isinstance(strategies, dict):
                self._meta = strategies
            default_id = raw.get("default_strategy_id")
            if isinstance(default_id, str) and default_id.strip():
                self._default_strategy_id = default_id.strip()
        except Exception as exc:
            logger.warning("[StrategyRegistry] 读取配置文件失败 (%s): %s", self._path, exc)

    def _save_profiles_locked(self) -> None:
        payload = {
            "schema_version": self.SCHEMA_VERSION,
            "default_strategy_id": self._default_strategy_id,
            "active_bindings": dict(self._bindings),
            "strategies": self._meta,
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._path.with_suffix(".json.tmp")
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(str(tmp_path), str(self._path))
        except Exception as exc:
            logger.warning("[StrategyRegistry] 原子保存配置失败 (%s): %s", self._path, exc)


def get_strategy_registry() -> StrategyRegistry:
    return StrategyRegistry.get_instance()
