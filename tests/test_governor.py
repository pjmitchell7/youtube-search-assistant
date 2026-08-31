from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))

from youtube_search_assistant.governor import (
    ResourceGovernor,
    SystemState,
    TelemetrySensor,
)


class TelemetrySensorTests(unittest.TestCase):
    def test_sample_metrics_validity(self) -> None:
        sensor = TelemetrySensor()
        metrics = sensor.sample()
        self.assertGreaterEqual(metrics.cpu_percent, 0.0)
        self.assertLessEqual(metrics.cpu_percent, 100.0)
        self.assertGreater(metrics.ram_total_mb, 512.0)
        self.assertGreater(metrics.ram_avail_mb, 0.0)
        self.assertLessEqual(metrics.ram_avail_mb, metrics.ram_total_mb)

    def test_sample_execution_latency_under_5ms(self) -> None:
        sensor = TelemetrySensor()
        sensor.sample()
        start = time.perf_counter()
        for _ in range(100):
            sensor.sample()
        elapsed_total = time.perf_counter() - start
        avg_latency_ms = (elapsed_total / 100) * 1000.0
        self.assertLess(avg_latency_ms, 5.0)


class ResourceGovernorHysteresisTests(unittest.TestCase):
    def test_initial_budget_state(self) -> None:
        gov = ResourceGovernor(min_workers=1, max_workers=6)
        budget = gov.update()
        self.assertIn(budget.state, [SystemState.NORMAL, SystemState.THROTTLED, SystemState.CRITICAL])
        self.assertGreaterEqual(budget.max_worker_concurrency, 1)
        self.assertLessEqual(budget.max_network_downloads, 2)

    def test_network_download_cap_invariant(self) -> None:
        gov = ResourceGovernor(max_workers=12)
        budget = gov.update()
        self.assertLessEqual(budget.max_network_downloads, 2)


if __name__ == "__main__":
    unittest.main()
