"""A very small in-process metrics registry that renders Prometheus text.

It is deliberately dependency-free: counters, gauges and latency histograms
with fixed buckets, rendered at ``GET /metrics``.
"""

from __future__ import annotations

import threading
from collections import defaultdict

BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)


def _labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{str(v).replace(chr(34), chr(92) + chr(34))}"' for k, v in sorted(labels.items()))
    return "{" + inner + "}"


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._hist: dict[tuple[str, tuple[tuple[str, str], ...]], list[float]] = defaultdict(list)

    def inc(self, name: str, value: float = 1.0, **labels: str) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._counters[key] += value

    def gauge(self, name: str, value: float, **labels: str) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._gauges[key] = value

    def observe(self, name: str, value: float, **labels: str) -> None:
        key = (name, tuple(sorted((k, str(v)) for k, v in labels.items())))
        with self._lock:
            self._hist[key].append(value)

    @staticmethod
    def quantile(values: list[float], q: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        idx = min(len(ordered) - 1, max(0, int(round(q * (len(ordered) - 1)))))
        return ordered[idx]

    def summary(self) -> dict:
        """A JSON-friendly snapshot used by the CLI and tests."""
        with self._lock:
            out: dict = {"counters": {}, "gauges": {}, "histograms": {}}
            for (name, labels), value in self._counters.items():
                out["counters"][f"{name}{_labels(dict(labels))}"] = value
            for (name, labels), value in self._gauges.items():
                out["gauges"][f"{name}{_labels(dict(labels))}"] = value
            for (name, labels), values in self._hist.items():
                out["histograms"][f"{name}{_labels(dict(labels))}"] = {
                    "count": len(values),
                    "p50": round(self.quantile(values, 0.5), 4),
                    "p90": round(self.quantile(values, 0.9), 4),
                    "max": round(max(values), 4),
                }
            return out

    def render(self) -> str:
        lines: list[str] = []
        with self._lock:
            for (name, labels), value in self._counters.items():
                lines.append(f"{name}{_labels(dict(labels))} {value:g}")
            for (name, labels), value in self._gauges.items():
                lines.append(f"{name}{_labels(dict(labels))} {value:g}")
            for (name, labels), values in self._hist.items():
                lab = dict(labels)
                for bound in BUCKETS:
                    count = sum(1 for v in values if v <= bound)
                    lines.append(
                        f"{name}_bucket{_labels({**lab, 'le': str(bound)})} {count}"
                    )
                lines.append(f"{name}_bucket{_labels({**lab, 'le': '+Inf'})} {len(values)}")
                lines.append(f"{name}_count{_labels(lab)} {len(values)}")
                lines.append(f"{name}_sum{_labels(lab)} {sum(values):.6f}")
        return "\n".join(lines) + "\n"
