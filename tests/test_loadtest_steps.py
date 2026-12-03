"""Tests for the Modal load test's step planning and reporting helpers."""

import pytest

from loadtest import steps


def _summary(success=100, dropped=0, http_error=0, passed=True, completion_tokens=1000):
    return {
        "counts": {
            "scheduled": success + dropped + http_error,
            "success": success,
            "dropped": dropped,
            "canceled": 0,
            "timeout": 0,
            "stream_error": 0,
            "http_error": http_error,
            "error_rate": http_error / max(success + http_error, 1),
            "dropped_rate": dropped / max(success + dropped, 1),
        },
        "metrics": {
            "ttft": {"p50": 100.0, "p99": 200.0},
            "chunk_itl": {"p99": 40.0},
            "request_duration": {"p50": 2900.0},
        },
        "usage": {"completion_tokens": completion_tokens},
        "slo_outcomes": [{"metric": "p99_ttft_ms", "pass": passed}],
    }


def test_parse_rates_sorts_and_rejects_non_positive():
    assert steps.parse_rates("40, 10,20") == [10.0, 20.0, 40.0]
    with pytest.raises(ValueError):
        steps.parse_rates("10,0")
    with pytest.raises(ValueError):
        steps.parse_rates("")


def test_step_name():
    step = steps.Step(rate=12.5, target="gateway", ramp_s=10, hold_s=60)
    assert step.name == "gateway-12p5rps"


def test_bench_config_holds_rate_and_covers_safety_limits():
    step = steps.Step(rate=100, target="direct", ramp_s=10, hold_s=60)
    config = steps.bench_config(
        step, profile="vllm", api_key_env="VLLM_API_KEY", max_in_flight=4000, p99_ttft_ms=2000
    )
    assert config["load"]["stages"] == [
        {"duration": "10s", "target_rps": 100},
        {"duration": "60s", "target_rps": 100},
    ]
    assert config["target"]["model"] == "qwen3-8b"
    assert config["target"]["api_key_env"] == "VLLM_API_KEY"
    # max_duration must cover every stage and max_requests every possible arrival.
    assert config["safety"]["max_duration"] == "70s"
    assert config["safety"]["max_requests"] >= 100 * 70
    assert config["slo"] == {"p99_ttft_ms": 2000, "max_error_rate": 0.01, "max_dropped_rate": 0.01}


def test_summarize_passing_step():
    step = steps.Step(rate=100, target="gateway", ramp_s=10, hold_s=60)
    result = {
        "exit_code": 0,
        "summary": _summary(success=6500, completion_tokens=65000),
        "wall_s": 70.0,
        "bench_cpu_s": 35.0,
        "target_cpu_s": {"gateway": 140.0, "vllm": None},
    }
    row = steps.summarize(step, result)
    assert row["verdict"] == "pass"
    # Completed work per second of the 70 s run (see the run-duration test below).
    assert row["goodput_rps"] == pytest.approx(6500 / 70)
    assert row["completion_tokens_per_s"] == pytest.approx(65000 / 70)
    assert row["gateway_cores"] == pytest.approx(2.0)
    assert row["bench_cores"] == pytest.approx(0.5)
    assert "vllm_cores" not in row
    assert "vllm_running_peak" not in row  # No samples on the mock lane.


def test_throughput_divides_by_run_duration_not_send_window():
    # Overload, from the 2026-11-29 L40S run at 150 req/s: requests are sent for
    # 70 s, but the queue keeps draining until 130 s. Dividing by the send window
    # reported ~108 req/s, more than the server ever completed per second.
    step = steps.Step(rate=150, target="direct", ramp_s=10, hold_s=60)
    result = {
        "exit_code": 1,
        "summary": _summary(success=7033, completion_tokens=506376, passed=False),
        "wall_s": 130.0,
        "bench_cpu_s": 1.0,
    }
    row = steps.summarize(step, result)
    assert row["goodput_rps"] == pytest.approx(7033 / 130)
    assert row["completion_tokens_per_s"] == pytest.approx(506376 / 130)


def test_summarize_failing_and_invalid_steps():
    step = steps.Step(rate=100, target="gateway", ramp_s=10, hold_s=60)
    failing = steps.summarize(
        step,
        {"exit_code": 1, "summary": _summary(http_error=50, passed=False), "wall_s": 70.0, "bench_cpu_s": 1.0},
    )
    assert failing["verdict"] == "fail"
    assert failing["failed"] == 50

    # Exit 3 is a broken run, not a verdict, even if a summary was written.
    invalid = steps.summarize(step, {"exit_code": 3, "summary": _summary(), "wall_s": 70.0, "bench_cpu_s": 1.0})
    assert invalid["verdict"] == "invalid"
    missing = steps.summarize(step, {"exit_code": 1, "summary": None, "wall_s": 70.0, "bench_cpu_s": 1.0})
    assert missing["verdict"] == "invalid"


def test_early_stop_slo_mode_after_two_consecutive_misses_per_target():
    stopper = steps.EarlyStop(["direct", "gateway"])
    stopper.record("gateway", {"verdict": "fail"})
    stopper.record("gateway", {"verdict": "pass"})  # A pass resets the count.
    stopper.record("gateway", {"verdict": "fail"})
    assert stopper.active("gateway")
    stopper.record("gateway", {"verdict": "invalid"})
    assert not stopper.active("gateway")
    assert not stopper.done()
    stopper.record("direct", {"verdict": "fail"})
    stopper.record("direct", {"verdict": "fail"})
    assert stopper.done()


def test_early_stop_saturation_mode_ignores_slo_and_stops_on_flat_goodput():
    stopper = steps.EarlyStop(["direct"], mode="saturation")

    def step(goodput, verdict="fail", error_rate=0.0):
        stopper.record("direct", {"verdict": verdict, "goodput_rps": goodput, "error_rate": error_rate})

    step(100)  # SLO failures keep going while goodput grows.
    step(200)
    step(205)  # Less than 5% better: a miss.
    assert stopper.active("direct")
    step(300)  # Growth resets the count.
    step(301)
    step(150, verdict="fail", error_rate=0.2)
    assert stopper.done()
    with pytest.raises(ValueError):
        steps.EarlyStop(["direct"], mode="nope")


def test_parse_vllm_metrics_sums_label_sets_and_accepts_old_kv_name():
    text = "\n".join(
        [
            "# HELP vllm:num_requests_running Number of requests running.",
            'vllm:num_requests_running{engine="0",model_name="qwen3-8b"} 412.0',
            'vllm:num_requests_running{engine="1",model_name="qwen3-8b"} 8.0',
            'vllm:num_requests_waiting{model_name="qwen3-8b"} 37.0',
            'vllm:gpu_cache_usage_perc{model_name="qwen3-8b"} 0.61',
            'vllm:generation_tokens_total{model_name="qwen3-8b"} 123456.0',
            'vllm:num_requests_running_other{model_name="x"} 99.0',
        ]
    )
    assert steps.parse_vllm_metrics(text) == {
        "running": 420.0,
        "waiting": 37.0,
        "kv_cache_usage": 0.61,
        "generation_tokens_total": 123456.0,
    }


def test_vllm_step_stats_peaks_and_server_throughput():
    samples = [
        {"running": 10.0, "waiting": 0.0, "kv_cache_usage": 0.1, "generation_tokens_total": 1000.0},
        {"running": 400.0, "waiting": 50.0},  # A sample can miss a metric.
        {"running": 300.0, "waiting": 5.0, "kv_cache_usage": 0.7, "generation_tokens_total": 71000.0},
    ]
    stats = steps.vllm_step_stats(samples, wall_s=70.0)
    assert stats["vllm_running_peak"] == 400.0
    assert stats["vllm_waiting_peak"] == 50.0
    assert stats["vllm_kv_cache_usage_peak"] == 0.7
    assert stats["vllm_running_mean"] == pytest.approx(710 / 3)
    assert stats["vllm_generation_tokens_per_s"] == pytest.approx(1000.0)
    assert steps.vllm_step_stats([], wall_s=70.0) == {}


def test_compare_rows_use_the_same_definitions_for_both_tools():
    samples = [{"running": 50.0, "generation_tokens_total": 0.0}, {"running": 80.0, "generation_tokens_total": 6000.0}]
    ours = steps.compare_row_ours(
        100,
        {
            "exit_code": 0,
            "summary": {
                "counts": {"success": 6000, "timeout": 1, "stream_error": 0, "http_error": 0, "canceled": 0},
                "metrics": {"ttft": {"p50": 90.0, "p99": 120.0}, "chunk_itl": {"p50": 30.0, "p99": 40.0}},
                "usage": {"completion_tokens": 432000},
            },
            "vllm_samples": samples,
            "wall_s": 60.0,
        },
    )
    theirs = steps.compare_row_vllm_bench(
        100,
        {
            "exit_code": 0,
            "result": {
                "completed": 6000, "failed": 0, "request_throughput": 100.0, "output_throughput": 7200.0,
                "median_ttft_ms": 80.0, "p99_ttft_ms": 110.0, "median_itl_ms": 29.0, "p99_itl_ms": 39.0,
            },
            "vllm_samples": samples,
            "wall_s": 60.0,
        },
    )
    for row in (ours, theirs):
        assert row["achieved_rps"] == pytest.approx(100.0)
        assert row["out_tok_s"] == pytest.approx(7200.0)
        assert row["vllm_running_peak"] == 80.0
        assert row["vllm_generation_tokens_per_s"] == pytest.approx(100.0)
    assert ours["failed"] == 1 and theirs["failed"] == 0
    assert (ours["ttft_p99_ms"], theirs["ttft_p99_ms"]) == (120.0, 110.0)
    table = steps.render_compare_table([ours, theirs, {"tool": "vllm bench serve", "rate": 150.0}]).splitlines()
    assert len(table) == 5
    assert "| 100 | llm-slo-bench | 6000 | 1 | 100.0 |" in table[2]
    assert table[-1].count("| - ") >= 8  # A broken run renders as dashes, not a crash.


def test_peak_goodput_row_skips_invalid_steps():
    rows = [
        {"target": "direct", "rate": 100.0, "verdict": "pass", "goodput_rps": 99.0},
        {"target": "direct", "rate": 200.0, "verdict": "fail", "goodput_rps": 180.0},
        {"target": "direct", "rate": 400.0, "verdict": "invalid"},
    ]
    assert steps.peak_goodput_row(rows, "direct")["rate"] == 200.0
    assert steps.peak_goodput_row(rows, "gateway") is None


def test_max_passing_rate_and_table():
    rows = [
        {"target": "gateway", "rate": 10.0, "verdict": "pass", "goodput_rps": 10.0},
        {"target": "gateway", "rate": 20.0, "verdict": "pass"},
        {"target": "gateway", "rate": 40.0, "verdict": "fail"},
        {"target": "direct", "rate": 10.0, "verdict": "invalid"},
    ]
    assert steps.max_passing_rate(rows, "gateway") == 20.0
    assert steps.max_passing_rate(rows, "direct") is None
    table = steps.render_table(rows).splitlines()
    assert len(table) == 2 + len(rows)
    assert "| gateway | 10 | pass | 10.0 |" in table[2]
    assert table[-1].count("| - ") > 5
