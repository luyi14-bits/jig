"""缓存诊断面板 — 可视化缓存性能指标。

IDEA-047: 将 cache-guard 从测试工具升级为框架级缓存诊断面板。
"""

from __future__ import annotations
from dataclasses import asdict, dataclass, replace
from threading import Lock
from typing import Dict, List, Optional
import time

from .cache_engine import CacheEngine, CacheStats


@dataclass
class CacheDiagnosticResult:
    """单次缓存诊断结果。"""
    session_id: str
    prefix_hash: str
    prefix_length: int
    immutable_frozen: Optional[bool]
    total_requests: int
    cached_requests: int
    hit_rate: float
    cold_start: bool
    estimated_savings_usd: Optional[float]
    timestamp: float = 0.0


class CacheDiagnosticPanel:
    """缓存诊断面板。

    聚合 CacheEngine 的统计数据，提供可读的诊断报告。
    """

    def __init__(self):
        self._lock = Lock()
        self._sessions: Dict[str, CacheDiagnosticResult] = {}
        self._latest: Optional[CacheDiagnosticResult] = None
        self._snapshot_count = 0

    def record_engine(self, engine: CacheEngine, session_id: str = "", *,
                      immutable_frozen: bool | None = None) -> CacheDiagnosticResult:
        """Capture counters and prefix metadata without retaining the prompt."""
        diagnostic = engine.diagnostic
        stats = {
            "total_requests": diagnostic.total_requests,
            "cached_requests": diagnostic.cached_requests,
            "immutable_frozen": immutable_frozen,
        }
        prefix = diagnostic.prefix_snapshot
        if prefix is not None:
            stats.update(prefix_hash=prefix.hash, prefix_length=len(prefix.assembled))
        return self.record_snapshot(stats, session_id=session_id)

    def record_snapshot(self, engine_stats: Dict | CacheStats,
                        session_id: str = "") -> CacheDiagnosticResult:
        """Record cumulative counters. An unnamed stream is a single session."""
        if isinstance(engine_stats, CacheStats):
            engine_stats = asdict(engine_stats)
        total = engine_stats.get("total_requests", 0)
        cached = engine_stats.get("cached_requests", 0)
        result = CacheDiagnosticResult(
            session_id=session_id or engine_stats.get("session_id", ""),
            prefix_hash=engine_stats.get("prefix_hash", ""),
            prefix_length=engine_stats.get("prefix_length", 0),
            immutable_frozen=engine_stats.get("immutable_frozen"),
            total_requests=total,
            cached_requests=cached,
            hit_rate=cached / total if total else engine_stats.get("hit_rate", 0.0),
            cold_start=engine_stats.get("cold_start", total <= 1 and cached == 0),
            estimated_savings_usd=engine_stats.get("estimated_savings_usd"),
            timestamp=time.time(),
        )
        with self._lock:
            self._sessions[result.session_id] = self._latest = result
            self._snapshot_count += 1
        return replace(result)

    def get_report(self) -> Dict:
        """生成诊断报告。"""
        with self._lock:
            latest = self._latest
            sessions = tuple(self._sessions.values())
            count = self._snapshot_count
        if latest is None:
            return {"status": "no_data", "message": "无缓存数据"}

        savings = [r.estimated_savings_usd for r in sessions]
        total = sum(r.total_requests for r in sessions)
        cached = sum(r.cached_requests for r in sessions)

        return {
            "status": {True: "active", False: "warming", None: "unknown"}[latest.immutable_frozen],
            "cache_scope": "response_cache",
            "current": {
                "hit_rate": round(latest.hit_rate * 100, 1),
                "prefix_hash": latest.prefix_hash[:16],
                "prefix_length": latest.prefix_length,
                "cold_start": latest.cold_start,
            },
            "aggregate": {
                "total_requests": total,
                "cached_requests": cached,
                "avg_hit_rate": round(100 * cached / total, 1) if total else 0.0,
                "estimated_savings_usd": None if None in savings else round(sum(savings), 4),
                "snapshots": count,
            },
            "recommendations": self._generate_recommendations(latest),
        }

    def _generate_recommendations(self, r: CacheDiagnosticResult) -> List[str]:
        recs = []
        if r.immutable_frozen is False:
            recs.append("不可变前缀未冻结，请核对前缀内容是否在请求间变化")
        if r.total_requests and r.hit_rate < 0.5:
            recs.append("本地响应缓存命中率偏低，请检查完整请求和模型参数是否相同")
        if r.cold_start:
            recs.append("冷启动 — 首轮请求缓存未命中，属正常现象")
        if r.estimated_savings_usd is not None and r.estimated_savings_usd > 0.1:
            recs.append(f"缓存预计节省 ${r.estimated_savings_usd:.4f}，实际费用以服务商账单为准")
        return recs

    def clear_history(self) -> None:
        with self._lock:
            self._sessions.clear()
            self._latest = None
            self._snapshot_count = 0
