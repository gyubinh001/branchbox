"""Tests for the small Prometheus text registry."""

from __future__ import annotations

from branchbox.metrics import Metrics


def test_counters_gauges_and_histogram_buckets_render_prometheus_text():
    m = Metrics()
    m.inc("branchbox_runs_total", result="ok")
    m.inc("branchbox_runs_total", result="ok")
    m.inc("branchbox_runs_total", result="rolled_back")
    m.gauge("branchbox_boxes", 2)
    for value in (0.01, 0.2, 0.2, 3.0):
        m.observe("branchbox_run_seconds", value)

    text = m.render()
    assert 'branchbox_runs_total{result="ok"} 2' in text
    assert 'branchbox_runs_total{result="rolled_back"} 1' in text
    assert "branchbox_boxes 2" in text
    assert 'branchbox_run_seconds_bucket{le="0.005"} 0' in text
    assert 'branchbox_run_seconds_bucket{le="0.01"} 1' in text
    assert 'branchbox_run_seconds_bucket{le="0.25"} 3' in text
    assert 'branchbox_run_seconds_bucket{le="+Inf"} 4' in text
    assert "branchbox_run_seconds_count 4" in text
    assert "branchbox_run_seconds_sum 3.410000" in text
    assert text.endswith("\n")


def test_summary_reports_p50_p90_and_max():
    m = Metrics()
    for value in (0.01, 0.2, 0.2, 3.0):
        m.observe("branchbox_run_seconds", value)
    hist = m.summary()["histograms"]["branchbox_run_seconds"]
    assert hist == {"count": 4, "p50": 0.2, "p90": 3.0, "max": 3.0}
