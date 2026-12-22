"""OTel-compatible metrics for Jig framework.

Lightweight metrics collection without requiring OpenTelemetry SDK.
Exposes /metrics endpoint for Prometheus scraping.
"""

from __future__ import annotations
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from threading import Lock
from typing import Callable, Dict, List


@dataclass
class MetricSummary:
    """聚合指标。"""
    count: int = 0
    total_ms: float = 0.0
    errors: int = 0
    min_ms: float = float("inf")
    max_ms: float = 0.0

    @property
    def avg_ms(self) -> float:
        return round(self.total_ms / max(self.count, 1), 2)

    @property
    def error_rate(self) -> float:
        return round(self.errors / max(self.count, 1), 4)


class MetricsCollector:
    """线程安全的 metrics 采集器。"""

    def __init__(self):
        self._metrics: Dict[str, MetricSummary] = defaultdict(MetricSummary)
        self._lock = Lock()

    def record(self, name: str, duration_ms: float, error: bool = False) -> None:
        # Keep a bounded summary per operation instead of retaining every request.
        with self._lock:
            item = self._metrics[name]
            item.count += 1
            item.total_ms += duration_ms
            item.errors += int(error)
            item.min_ms = min(item.min_ms, duration_ms)
            item.max_ms = max(item.max_ms, duration_ms)

    def summary(self, name: str) -> MetricSummary:
        with self._lock:
            return replace(self._metrics[name]) if name in self._metrics else MetricSummary()

    def all_summaries(self) -> Dict[str, MetricSummary]:
        with self._lock:
            return {name: replace(item) for name, item in self._metrics.items()}

    def metrics_text(self) -> str:
        """Prometheus text format output."""
        lines: List[str] = []
        for name, summary in sorted(self.all_summaries().items()):
            safe = name.replace("-", "_").replace(" ", "_")
            lines.append(f"# HELP jig_{safe} Jig metric")
            lines.append(f"# TYPE jig_{safe} gauge")
            lines.append(f'jig_{safe}_count{{name="{name}"}} {summary.count}')
            lines.append(f'jig_{safe}_total_ms{{name="{name}"}} {summary.total_ms}')
            lines.append(f'jig_{safe}_avg_ms{{name="{name}"}} {summary.avg_ms}')
            lines.append(f'jig_{safe}_errors{{name="{name}"}} {summary.errors}')
        return "\n".join(lines)


# Global collector
_collector = MetricsCollector()


def get_collector() -> MetricsCollector:
    return _collector


def timed(name: str) -> Callable:
    """Decorator: record duration to metrics collector."""
    def decorator(fn: Callable) -> Callable:
        def wrapper(*args, **kwargs):
            start = time.perf_counter()
            try:
                result = fn(*args, **kwargs)
                duration = (time.perf_counter() - start) * 1000
                _collector.record(name, duration)
                return result
            except Exception:
                duration = (time.perf_counter() - start) * 1000
                _collector.record(name, duration, error=True)
                raise
        return wrapper
    return decorator
